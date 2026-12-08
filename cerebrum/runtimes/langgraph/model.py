"""The one model configuration and the client every LangGraph locus
builds from it (AIOS docs/SECOND_RUNTIME.md, decision 3; FC11).

``ModelConfig`` records the model, the Ollama server it is served from,
the model's digest and the decoding (``num_ctx``, temperature, seed).
``OllamaRoute`` calls it through LangChain's ``ChatOllama`` with those
options set explicitly on every call (``ChatOllama`` sends no
``num_ctx`` unless asked, and Ollama then truncates long prompts), and
answers in the kernel's reply shape (``response.response_message``,
``token_usage``, ``llm_timing``, ``decoding``), so the agents' code
reads a reply as it reads the kernel's.

A request's ``llms`` entry may carry ``temperature`` and ``seed`` (a
writer's retry raises the temperature and moves the seed:
``shared_memory_utils.attempt_llms``); they replace the configured
values for that call, as the kernel applies an entry's decoding.
"""
import dataclasses
import json
import threading
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

DEFAULT_NUM_CTX = 16384


@dataclass(frozen=True)
class ModelConfig:
    """One recorded model configuration (FC11)."""

    model: str
    base_url: str = "http://localhost:11434"
    num_ctx: int = DEFAULT_NUM_CTX
    temperature: float = 0.0
    seed: int = 20261105
    digest: Optional[str] = None
    client: Optional[str] = None

    def as_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ModelConfig":
        return cls(**data)

    def options(self, llms: Optional[list] = None) -> Dict[str, Any]:
        """The Ollama options of one call: the configuration's, with an
        ``llms`` entry's temperature and seed in their place."""
        entry = (llms or [{}])[0] or {}
        options = {"num_ctx": self.num_ctx, "temperature": self.temperature,
                   "seed": self.seed}
        if entry.get("temperature") is not None:
            options["temperature"] = float(entry["temperature"])
        if entry.get("seed") is not None:
            options["seed"] = int(entry["seed"])
        return options


def client_version() -> str:
    """The LangChain Ollama client's package and version."""
    from importlib.metadata import version

    return f"langchain-ollama {version('langchain-ollama')}"


def to_langchain(messages: List[Dict[str, Any]]) -> list:
    """Message dicts (``role``, ``content``) as LangChain messages, in
    order: a system message wherever it stands (the kernel's prompt has
    two, the block before the agent's own)."""
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

    kinds = {"system": SystemMessage, "user": HumanMessage,
             "assistant": AIMessage}
    out = []
    for message in messages:
        role = message.get("role")
        if role not in kinds:
            raise ValueError(f"unknown message role {role!r}")
        out.append(kinds[role](content=message.get("content") or ""))
    return out


class OllamaRoute:
    """Calls the configured model through ``ChatOllama``; counts calls."""

    def __init__(self, config: ModelConfig, chat_model: Any = None):
        """``chat_model`` replaces the client (tests)."""
        self.config = config
        if chat_model is None:
            from langchain_ollama import ChatOllama

            chat_model = ChatOllama(model=config.model,
                                    base_url=config.base_url)
        self.chat_model = chat_model
        self._lock = threading.Lock()
        self.calls = 0
        # The exact request of the last call (messages and options):
        # FC11 compares the consumer's prompts between loci.
        self.last_request: Optional[Dict[str, Any]] = None

    def chat(self, messages: List[Dict[str, Any]],
             llms: Optional[list] = None,
             response_format: Optional[Dict[str, Any]] = None) -> dict:
        """The model's reply to ``messages`` in the kernel's shape."""
        options = self.config.options(llms)
        kwargs: Dict[str, Any] = {"options": dict(options)}
        if response_format is not None:
            kwargs["response_format"] = response_format
        request = {"messages": [dict(m) for m in messages],
                   "options": options,
                   "response_format": response_format}
        started = time.perf_counter()
        reply = self.chat_model.invoke(to_langchain(messages), **kwargs)
        llm_ms = (time.perf_counter() - started) * 1000
        with self._lock:
            self.calls += 1
            self.last_request = request
        usage = getattr(reply, "usage_metadata", None) or {}
        token_usage = None
        if usage:
            token_usage = {
                "prompt_tokens": usage.get("input_tokens"),
                "completion_tokens": usage.get("output_tokens"),
                "total_tokens": usage.get("total_tokens"),
            }
        content = reply.content
        if not isinstance(content, str):
            content = json.dumps(content)
        return {
            "response": {"response_message": content},
            "token_usage": token_usage,
            "llm_timing": {"llm_ms": llm_ms, "schedule_wait_ms": None},
            "decoding": dict(options),
            "request": request,
        }
