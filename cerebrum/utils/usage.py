"""Token usage of the LLM and embedding calls a memory backend makes.

A backend such as Mem0 calls its own LLM and embedder, so neither the
kernel's LLM adapter nor the agent sees those calls. The code that calls
the backend sets a trial tag (``tagged``); Mem0's LLM is routed through
LiteLLM, whose success callback (``LiteLLMUsageLogger``) records each
call under the tag current when it was made, and ``count_embeddings``
does the same for the Ollama embedding client. ``ACCUMULATOR`` holds the
records per tag until ``take`` returns them.

The same code runs in the kernel (kernel conditions, read through
``GET /memory/cost``) and in the harness process (native conditions,
where the agents hold the backend client). The tag is the trial's
user_id, which is unique per trial.
"""
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Dict, Iterator, List, Optional

BACKEND_EXTRACTION = "backend_extraction"
EMBEDDING = "embedding"
# A-MEM's own records (``UsageAccumulator.note``; AIOS Subtask 20c):
# each note stored and each analysis or evolution call. They carry no
# tokens, so no usage total counts them.
AMEM_NOTE = "amem_note"
AMEM_CALL = "amem_call"

_tag: ContextVar[Optional[str]] = ContextVar("backend_usage_tag", default=None)


@contextmanager
def tagged(trial_tag: Optional[str]) -> Iterator[None]:
    """Attribute the backend calls made inside the block to ``trial_tag``.
    A falsy tag leaves the current one in place."""
    if not trial_tag:
        yield
        return
    token = _tag.set(trial_tag)
    try:
        yield
    finally:
        _tag.reset(token)


def current_tag() -> Optional[str]:
    return _tag.get()


class UsageAccumulator:
    """Per-tag usage records, safe across threads.

    LiteLLM runs success callbacks on a background thread, so a call can
    have returned before its record exists. ``begin`` marks a call in
    flight and ``take`` waits for a tag's calls to finish.
    """

    def __init__(self) -> None:
        self._records: Dict[str, List[dict]] = {}
        self._pending: Dict[str, set] = {}
        self._changed = threading.Condition()

    def begin(self, tag: str, call_id: str) -> None:
        with self._changed:
            self._pending.setdefault(tag, set()).add(call_id)

    def end(self, tag: str, call_id: str) -> None:
        with self._changed:
            self._pending.get(tag, set()).discard(call_id)
            self._changed.notify_all()

    def record(
        self, tag: str, purpose: str, model: str,
        prompt_tokens: Optional[int], completion_tokens: Optional[int],
        call_id: Optional[str] = None,
        served_model: Optional[str] = None,
    ) -> None:
        """One call's usage. ``model`` is the name it was asked of (the
        key of the price table), ``served_model`` the one the reply
        names: on Azure the snapshot behind the deployment."""
        with self._changed:
            self._records.setdefault(tag, []).append({
                "trial_tag": tag,
                "purpose": purpose,
                "model": model,
                "served_model": served_model,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
            })
            if call_id is not None:
                self._pending.get(tag, set()).discard(call_id)
            self._changed.notify_all()

    def note(self, tag: str, purpose: str, **fields: Any) -> None:
        """Record something a backend did that is no call with tokens
        (``AMEM_NOTE``, ``AMEM_CALL``), beside the tag's usage."""
        with self._changed:
            self._records.setdefault(tag, []).append(
                {"trial_tag": tag, "purpose": purpose, **fields})

    def take(self, tag: str, wait: float = 5.0) -> List[dict]:
        """Remove and return a tag's records, after waiting up to
        ``wait`` seconds for its calls in flight."""
        deadline = time.monotonic() + wait
        with self._changed:
            while self._pending.get(tag):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._changed.wait(remaining)
            self._pending.pop(tag, None)
            return self._records.pop(tag, [])


ACCUMULATOR = UsageAccumulator()


def _litellm_model(kwargs: Dict[str, Any]) -> str:
    model = kwargs.get("model") or ""
    provider = kwargs.get("custom_llm_provider")
    if provider and not model.startswith(f"{provider}/"):
        return f"{provider}/{model}"
    return model


def _logger_class():
    from litellm.integrations.custom_logger import CustomLogger

    class LiteLLMUsageLogger(CustomLogger):
        """Records every LiteLLM call made under a trial tag. Calls made
        with no tag (the kernel's own assistant calls) are ignored."""

        def __init__(self, accumulator: UsageAccumulator):
            super().__init__()
            self.accumulator = accumulator

        def log_pre_api_call(self, model, messages, kwargs):
            tag = current_tag()
            call_id = kwargs.get("litellm_call_id")
            if tag and call_id:
                self.accumulator.begin(tag, call_id)

        def log_success_event(self, kwargs, response_obj, start_time,
                              end_time):
            tag = current_tag()
            if not tag:
                return
            usage = getattr(response_obj, "usage", None)
            self.accumulator.record(
                tag, BACKEND_EXTRACTION, _litellm_model(kwargs),
                getattr(usage, "prompt_tokens", None),
                getattr(usage, "completion_tokens", None),
                call_id=kwargs.get("litellm_call_id"),
                served_model=getattr(response_obj, "model", None),
            )

        def log_failure_event(self, kwargs, response_obj, start_time,
                              end_time):
            tag = current_tag()
            call_id = kwargs.get("litellm_call_id")
            if tag and call_id:
                self.accumulator.end(tag, call_id)

    return LiteLLMUsageLogger


_install_lock = threading.Lock()


def install_litellm_logger(accumulator: UsageAccumulator = ACCUMULATOR):
    """Register the usage logger with LiteLLM once per process."""
    import litellm

    with _install_lock:
        for callback in litellm.callbacks:
            if getattr(callback, "accumulator", None) is accumulator:
                return callback
        callback = _logger_class()(accumulator)
        litellm.callbacks.append(callback)
        return callback


def litellm_model_name(provider: str, model: str) -> str:
    """LiteLLM's ``<provider>/<model>`` for a ``memory.backend_llm``
    provider name."""
    prefixes = {"azure_openai": "azure", "azure": "azure",
                "ollama": "ollama", "openai": "openai"}
    if provider not in prefixes:
        raise ValueError(f"no LiteLLM route for provider {provider!r}")
    return f"{prefixes[provider]}/{model}"


# ``memory.backend_llm.api_version`` by LiteLLM model name, set when a
# backend's client is built (``pin_api_version``).
_API_VERSIONS: Dict[str, str] = {}


def pin_api_version(backend_llm: dict) -> None:
    """Send the pinned LLM's calls with ``memory.backend_llm``'s own
    ``api_version``, when it has one; without one LiteLLM reads
    ``AZURE_API_VERSION``, as for every other Azure call (AIOS Subtask
    20c). Graphiti and A-MEM ask for a JSON schema. At this project's
    Azure version, 2024-02-15-preview, LiteLLM turns that into a forced
    tool call for gpt-4o; for a gpt-5 model it sends ``json_schema`` as
    it is, which Azure takes only from 2024-08-01-preview on. Each
    client builder calls this; each call adds ``request_options``."""
    model = litellm_model_name(backend_llm["provider"], backend_llm["model"])
    version = backend_llm.get("api_version")
    if not version:
        _API_VERSIONS.pop(model, None)
        return
    if not model.startswith("azure/"):
        raise ValueError("memory.backend_llm.api_version is Azure's only")
    _API_VERSIONS[model] = str(version)


def request_options(model: str) -> Dict[str, str]:
    """What a backend's LiteLLM call to ``model`` adds: its pinned
    ``api_version``, or nothing."""
    version = _API_VERSIONS.get(model)
    return {"api_version": version} if version else {}


def mem0_llm_config(backend_llm: dict) -> dict:
    """Mem0's ``llm`` config for the pinned internal LLM
    (``memory.backend_llm``): Mem0's ``litellm`` provider, so each call
    reaches LiteLLM's callbacks and is counted per trial. LiteLLM reads
    the credentials from the environment (``AZURE_API_*``). The kernel's
    Mem0 provider (with ``infer``), the replicated and the native agents
    all configure Mem0 with this."""
    provider = backend_llm.get("provider")
    model = backend_llm.get("model")
    if not provider or not model:
        raise ValueError("memory.backend_llm needs a provider and a model")
    if provider not in ("azure_openai", "ollama"):
        raise ValueError(f"unsupported backend_llm provider {provider!r}")
    if backend_llm.get("api_version") and backend_llm.get("seed") is None:
        # Only the seeded client adds request_options.
        raise ValueError("memory.backend_llm.api_version needs a seed")
    pin_api_version(backend_llm)
    return {"provider": "litellm", "config": {
        "model": litellm_model_name(provider, model),
        "temperature": backend_llm.get("temperature", 0.1),
    }}


_SEEDED_CLASS = None


def _seeded_litellm_class():
    """``mem0.llms.litellm.LiteLLM`` with a seed: the same request as
    Mem0 2.0.2 builds (``generate_response``), plus ``seed``. Mem0's
    LLM config has no seed field, and its config check rejects new
    provider names, so the seed is set on the built client
    (``seed_mem0_llm``)."""
    global _SEEDED_CLASS
    if _SEEDED_CLASS is not None:
        return _SEEDED_CLASS
    import litellm
    from mem0.llms.litellm import LiteLLM

    class SeededLiteLLM(LiteLLM):
        seed: Optional[int] = None

        def generate_response(self, messages, response_format=None,
                              tools=None, tool_choice="auto"):
            if not litellm.supports_function_calling(self.config.model):
                raise ValueError(
                    f"Model '{self.config.model}' in litellm does not "
                    "support function calling."
                )
            params = {
                "model": self.config.model,
                "messages": messages,
                "temperature": self.config.temperature,
                "max_tokens": self.config.max_tokens,
                "top_p": self.config.top_p,
                **request_options(self.config.model),
            }
            if self.seed is not None:
                params["seed"] = self.seed
            if response_format:
                params["response_format"] = response_format
            if tools:
                params["tools"] = tools
                params["tool_choice"] = tool_choice
            response = litellm.completion(**params)
            return self._parse_response(response, tools)

    _SEEDED_CLASS = SeededLiteLLM
    return SeededLiteLLM


def seed_mem0_llm(client: Any, seed: Optional[int]) -> Any:
    """Give a ``mem0.Memory`` built from ``mem0_llm_config`` its seed
    (``memory.backend_llm.seed``, NeurIPS Subtask 10), so Mem0's own
    extraction runs at the fixed decoding in every locus. A client whose
    LLM is not Mem0's LiteLLM, or no seed, is left as it is. Idempotent;
    returns the client."""
    if seed is None:
        return client
    llm = getattr(client, "llm", None)
    try:
        from mem0.llms.litellm import LiteLLM
    except ImportError:
        return client
    if not isinstance(llm, LiteLLM):
        return client
    seeded_class = _seeded_litellm_class()
    if not isinstance(llm, seeded_class):
        seeded = seeded_class(llm.config)
        client.llm = seeded
        llm = seeded
    llm.seed = int(seed)
    return client


def count_embeddings(client: Any, model: str,
                     accumulator: UsageAccumulator = ACCUMULATOR) -> Any:
    """Wrap an Ollama ``Client``'s ``embed`` so each call made under a
    trial tag records its input tokens (Ollama's ``prompt_eval_count``).
    Idempotent; returns the client."""
    if getattr(client, "_usage_counted", False):
        return client
    embed = client.embed

    def counted_embed(*args, **kwargs):
        response = embed(*args, **kwargs)
        tag = current_tag()
        if tag:
            tokens = getattr(response, "prompt_eval_count", None)
            if tokens is None and isinstance(response, dict):
                tokens = response.get("prompt_eval_count")
            accumulator.record(tag, EMBEDDING, f"ollama/{model}", tokens, 0)
        return response

    client.embed = counted_embed
    client._usage_counted = True
    return client


def summarize(records: List[dict], purpose: str) -> Dict[str, Any]:
    """Totals of one purpose's records: calls, prompt / completion /
    total tokens, the models asked and the models the replies name."""
    rows = [r for r in records if r.get("purpose") == purpose]
    prompt = sum(r.get("prompt_tokens") or 0 for r in rows)
    completion = sum(r.get("completion_tokens") or 0 for r in rows)
    return {
        "calls": len(rows),
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
        "models": sorted({r.get("model") or "" for r in rows} - {""}),
        "served_models": sorted(
            {str(r.get("served_model") or "") for r in rows} - {""}),
    }
