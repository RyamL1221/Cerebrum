"""The local model server a run used (AIOS NeurIPS Subtask 20d): the
Ollama server's version and the digest of each Ollama model of the run,
recorded in the results file (``experiment_metadata.local_models``).

A cell on a local model is comparable with another only against the
same server and the same weights. Until this subtask both were noted by
hand (AIOS docs/MODELS.md), and no results file said which server it
ran on: the server went from 0.40.11 to 0.40.16 on 2026-11-14 and only
its own log shows it.

``snapshot`` asks the server twice, ``GET /api/version`` and
``GET /api/tags``, when the results file is written. It never fails a
run and returns JSON types only: a server that cannot be asked, a reply
of another shape, or a model the server does not list is recorded, not
raised (the file is written after the last trial; an exception there
would lose a finished cell).

The digest is the registry manifest's digest, as ``GET /api/tags``
gives it and ``ollama list`` shows its first twelve characters. It is
not always the hash of the manifest file under ``~/.ollama/models/
manifests`` (a pull rewrites that file and keeps the digest), and not
the weights file's hash. A name without a tag is the server's ``:latest``
(the pinned embedding model is configured as ``nomic-embed-text``); the
tag that matched is recorded beside the digest.

One server is asked: the one the kernel reports for its embedding model
(``/memory/config`` ``embedding.ollama_base_url``), which is also where
the agent-managed loci embed. The kernel calls the assistant on its
model entry's ``hostname``, which ``GET /core/llms/list`` returns and
this module does not read; every shipped configuration names the same
server for both. ``base_url`` records what was asked. An assistant on
another server would show as a model the server does not list.

What is named is what the run can name: the ``--assistant-model``
entries, the judge when the run was judged, and the embedding model and
backend LLM the kernel reports in ``/memory/config``. A run without
``--assistant-model`` (the kernel's default model) or whose kernel did
not answer at the end lists fewer models, with no error. ``rejudge.py``
keeps its source file's block and records nothing of its own judge.
"""
from typing import Any, Dict, List, Optional

import requests

DEFAULT_BASE_URL = "http://localhost:11434"
# LiteLLM's prefixes for a model served by Ollama.
PREFIXES = ("ollama/", "ollama_chat/")
TIMEOUT_SECONDS = 5.0
MAX_ERROR = 300


def _get_json(url: str, timeout: float) -> Any:
    """The one network call; the test suite replaces it."""
    response = requests.get(url, timeout=timeout)
    response.raise_for_status()
    return response.json()


def is_local(name: Any) -> bool:
    return isinstance(name, str) and name.startswith(PREFIXES)


def tag_of(name: str) -> str:
    """The server's tag for a LiteLLM-style name: the prefix dropped,
    ``:latest`` for a name without a tag."""
    for prefix in PREFIXES:
        if name.startswith(prefix):
            name = name[len(prefix):]
            break
    return name if ":" in name.rsplit("/", 1)[-1] else f"{name}:latest"


def base_url(config_snapshot: Any) -> str:
    """The Ollama server the kernel reports for its embedding model,
    else the default local one."""
    embedding = (config_snapshot.get("embedding")
                 if isinstance(config_snapshot, dict) else None)
    url = embedding.get("ollama_base_url") if isinstance(embedding, dict) \
        else None
    return url.rstrip("/") if isinstance(url, str) and url else \
        DEFAULT_BASE_URL


def declared(assistant_llms: Any = None, judge_model: Any = None,
             config_snapshot: Any = None) -> Dict[str, List[str]]:
    """The run's Ollama models as ``{LiteLLM-style name: [roles]}``: the
    assistant (``assistant_llms`` entries with backend ``ollama``; the
    writers call the same entries), the judge when its model is local,
    and the kernel's embedding model and backend LLM when their provider
    is ``ollama``. Any other model is left out."""
    found: Dict[str, List[str]] = {}

    def add(name: Any, role: str) -> None:
        if is_local(name) and role not in found.setdefault(name, []):
            found[name].append(role)

    for entry in assistant_llms if isinstance(assistant_llms, list) else ():
        if isinstance(entry, dict) and entry.get("backend") == "ollama" \
                and isinstance(entry.get("name"), str):
            add(f"ollama/{entry['name']}", "assistant")
    add(judge_model, "judge")
    snapshot_ = config_snapshot if isinstance(config_snapshot, dict) else {}
    for key, role in (("embedding", "embedding"),
                      ("backend_llm", "backend_llm")):
        block = snapshot_.get(key)
        if isinstance(block, dict) and block.get("provider") == "ollama" \
                and isinstance(block.get("model"), str):
            add(f"ollama/{block['model']}", role)
    return found


def _error(where: str, error: BaseException) -> str:
    return f"{where}: {type(error).__name__}: {error}"[:MAX_ERROR]


def _tags(reply: Any) -> Dict[str, str]:
    """``{tag: digest}`` of a ``GET /api/tags`` reply; raises
    ``ValueError`` for a reply of another shape."""
    models = reply.get("models") if isinstance(reply, dict) else None
    if not isinstance(models, list):
        raise ValueError("no models list in the reply")
    tags: Dict[str, str] = {}
    for model in models:
        if not isinstance(model, dict):
            continue
        digest = model.get("digest")
        if not isinstance(digest, str) or not digest:
            continue
        for key in ("name", "model"):
            if isinstance(model.get(key), str):
                tags.setdefault(model[key], digest)
    return tags


def snapshot(models: Dict[str, List[str]],
             url: Optional[str] = None,
             timeout: float = TIMEOUT_SECONDS) -> Dict[str, Any]:
    """The block a results file records::

        {"server": "ollama", "base_url": ..., "ollama_version": ...,
         "models": {"ollama/qwen2.5:7b": {"roles": ["assistant"],
                    "tag": "qwen2.5:7b", "digest": "845dbda0..."}},
         "error": None}

    ``ollama_version`` is None and ``error`` says why when the server
    could not be asked; a model's ``tag`` and ``digest`` are None, with
    an ``error`` of its own, when the server does not list it."""
    url = (url or DEFAULT_BASE_URL).rstrip("/")
    block: Dict[str, Any] = {
        "server": "ollama", "base_url": url, "ollama_version": None,
        "models": {name: {"roles": [str(r) for r in roles],
                          "tag": None, "digest": None}
                   for name, roles in models.items()},
        "error": None,
    }
    errors = []
    try:
        reply = _get_json(f"{url}/api/version", timeout)
        version = reply.get("version") if isinstance(reply, dict) else None
        if isinstance(version, str) and version:
            block["ollama_version"] = version
        else:
            errors.append("/api/version: no version in the reply")
    except Exception as e:  # recorded, never raised
        errors.append(_error("/api/version", e))
    if block["models"]:
        try:
            tags = _tags(_get_json(f"{url}/api/tags", timeout))
        except Exception as e:  # recorded, never raised
            errors.append(_error("/api/tags", e))
        else:
            for name, entry in block["models"].items():
                tag = tag_of(name)
                if tag in tags:
                    entry["tag"], entry["digest"] = tag, tags[tag]
                else:
                    entry["error"] = f"{tag} is not in /api/tags"
                    errors.append(f"{name}: {entry['error']}")
    block["error"] = "; ".join(errors) or None
    return block


def summary(block: Any) -> str:
    """One line for the cell's log."""
    if not isinstance(block, dict):
        return "local models: not recorded"
    models = block.get("models") or {}
    parts = [f"{name} {str(entry.get('digest') or 'no digest')[:12]}"
             for name, entry in models.items()]
    text = (f"local models: Ollama {block.get('ollama_version')} at "
            f"{block.get('base_url')}; " + (", ".join(parts) or "none"))
    return text + (f" ({block['error']})" if block.get("error") else "")
