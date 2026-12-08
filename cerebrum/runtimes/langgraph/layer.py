"""The shared memory layer of a LangGraph application (AIOS
docs/SECOND_RUNTIME.md, "The shared layer" and "Decisions", decision 7).

One ``MemoryLayer`` per application: the library's ``MemoryHost`` over
one store, and the one chat model. Agents reach it only through the
agents' socket (``AgentMemory``, ``handle.py``); the deployment (the
benchmark harness) opens and closes sessions, reads the audit, the cost
and the settings report through a second socket its own process alone
holds. The layer runs in a process of its own (``main``).

Each agent call is accepted as the kernel accepts a request: bound to
the call's session (``MemoryHost.bind_request``), canonicalized and
stamped against the one barrier (``stamp_request``), then served
(``serve_request``), all by the library's code. A chat is accepted with
``accept_chat`` (the session's user, the arrival snapshot), injected
through the library's pipeline (``consumer_pipeline`` under
``consumer_config: honor``), answered by the one model, and its turn
stored afterwards for the bound user, in the session's quota bucket, by
the library's ``write_in_background``: the kernel's chat flow
(``aios/syscall/syscall.py``), whose transport and queue stay the
kernel's.

Nothing here imports the AIOS kernel: the library, the providers and
the SDK's usage counters only (a test).
"""
import argparse
import json
import logging
import os
import threading
from collections import Counter
from typing import Any, Dict, Optional

from aios.memory.embedding import EmbeddingConfig
from aios.memory.pipeline import PIPELINE_VERSION, TombstoneStore
from aios.memory.pipeline.facade import (
    conversation_request,
    latest_user_message,
)
from aios.memory.pipeline.host import (
    HostQuery,
    HostRequest,
    MemoryHost,
    consumer_pipeline,
    honors_consumer_config,
    serve_or_release,
    write_in_background,
)
from aios.memory.providers.factory import ProviderFactory, provider_config

from cerebrum.runtimes.langgraph import wire
from cerebrum.runtimes.langgraph.model import ModelConfig, OllamaRoute
from cerebrum.utils import usage

logger = logging.getLogger(__name__)

PROVIDERS = {"inhouse": "in-house"}
# The agents' calls and the memory operation each is.
OPERATIONS = {
    "write": "add_memory", "update": "update_memory",
    "search": "retrieve_memory", "list_own": "list_memory",
    "read": "get_memory", "delete": "remove_memory",
    "forget": "forget_memory",
}


def host_for(memory_config: Dict[str, Any], provider: Any = None,
             tombstones: Optional[TombstoneStore] = None) -> MemoryHost:
    """The library's host over a ``memory:`` block."""
    return MemoryHost(provider, memory_config, tombstones=tombstones,
                      usage_tag=usage.tagged, logger=logger)


def settings_report(memory_config: Dict[str, Any],
                    backend: str = "inhouse",
                    tombstones_path: Optional[str] = None) -> Dict[str, Any]:
    """The settings the replicated and native agents copy: the fields of
    the kernel's ``/memory/config`` they read, from the same block."""
    host = host_for(memory_config)
    return {
        "relevance_threshold": host.relevance_threshold,
        "max_injected_memories": host.max_injected_memories,
        "max_memory_tokens": host.max_memory_tokens,
        "provider": PROVIDERS[backend],
        "embedding": EmbeddingConfig.from_memory_config(
            memory_config).as_dict(),
        "auto_inject": bool(memory_config.get("auto_inject", False)),
        "auto_extract": bool(memory_config.get("auto_extract", False)),
        "backend_llm": dict(memory_config.get("backend_llm") or {}),
        "backend_extraction": False,
        "pipeline": host.pipeline_settings().as_dict(),
        "pipeline_version": PIPELINE_VERSION,
        "identity": host.configured_identity_rules.as_dict(),
        "tombstones_path": tombstones_path,
    }


def store_settings(memory_config: Dict[str, Any], root: str) -> Dict:
    """The provider's sections as the kernel's (``chroma_inhouse``'s
    keys included), with the layer's own store directory."""
    inhouse = dict(memory_config.get("chroma_inhouse") or {})
    inhouse["path"] = os.path.join(root, "chroma")
    return {
        "embedding": memory_config.get("embedding") or {},
        "chroma_inhouse": inhouse,
    }


class MemoryLayer:
    """The one policy instance: the host, the store and the model.

    Args:
        memory_config: The ``memory:`` block (the kernel's, as the AIOS
            reference cells run it).
        store_root: The layer's store directory (Chroma and tombstones).
        model_config: The one model (``ModelConfig``).
        backend: ``inhouse`` (the only backend of Subtask 22's run).
        provider, model: replace the store's client and the model's
            route (tests).
    """

    def __init__(self, memory_config: Dict[str, Any], store_root: str,
                 model_config: ModelConfig, backend: str = "inhouse",
                 provider: Any = None, model: Any = None):
        if backend not in PROVIDERS:
            raise ValueError(f"unknown backend {backend!r}")
        self.memory_config = dict(memory_config)
        self.store_root = store_root
        provider_type = PROVIDERS[backend]
        if provider is None:
            provider = ProviderFactory.create(
                provider_type,
                provider_config(provider_type,
                                store_settings(memory_config, store_root)),
            )
        self.tombstones_path = os.path.join(store_root, "tombstones.sqlite")
        self.host = host_for(memory_config, provider,
                             TombstoneStore(self.tombstones_path))
        self.model_config = model_config
        self.model = model or OllamaRoute(model_config)
        self.auto_inject = bool(memory_config.get("auto_inject", False))
        self.auto_extract = bool(memory_config.get("auto_extract", False))
        self.backend = backend
        # A deployed layer serves no agent call outside a session (the
        # process's ``main`` sets it): an agent cannot name a user of
        # its own by leaving the token out.
        self.require_session = False
        self._lock = threading.Lock()
        # Per user (canonical): the calls served, by kind (FC5).
        self.counts: Dict[str, Counter] = {}
        self._turns: list = []

    def _count(self, user_id: Optional[str], kind: str) -> None:
        """Count a call to the user's canonical id (FC5)."""
        uid = self.host.canonical_user_id(user_id)
        with self._lock:
            self.counts.setdefault(str(uid), Counter())[kind] += 1

    def _check_session(self, session_token: Optional[str]) -> None:
        """A deployed layer serves an agent's call only in an open
        session (an unknown or closed token raises ``UnknownSession``)."""
        if not self.require_session:
            return
        if not session_token:
            raise PermissionError("an agent's call needs a session")
        self.host.sessions.user_of(session_token)

    # -- the agents' calls --------------------------------------------

    def serve(self, agent_name: str, session_token: Optional[str],
              op: str, args: Dict[str, Any]) -> Dict[str, Any]:
        """One agent call. Memory calls: ``write``, ``update``,
        ``search``, ``list_own``, ``read``, ``delete``, ``forget``
        (``args`` is the SDK request's ``params``); ``chat`` and
        ``chat_json``."""
        self._check_session(session_token)
        if op == "chat":
            return self.chat(agent_name, session_token, **args)
        if op == "chat_json":
            return self.chat_json(agent_name, session_token, **args)
        if op not in OPERATIONS:
            raise ValueError(f"unknown call {op!r}")
        request = HostRequest(agent_name, HostQuery(OPERATIONS[op],
                                                    dict(args)),
                              session_token=session_token)
        # Acceptance, as the kernel's /query handler: bind to the
        # session, then canonicalize and stamp.
        overridden = self.host.bind_request(request.query, session_token)
        self.host.stamp_request(request)
        reply = self.host.serve_request(request)
        user = self.host._usage_tag(request)
        self._count(user, op)
        if isinstance(reply, list):  # retrieve_memory_raw: not served
            raise ValueError("raw retrieval is not an agent call")
        if overridden:
            reply["identity_overridden"] = overridden
        return reply

    def chat_json(self, agent_name: str, session_token: Optional[str],
                  messages: list, llms: Optional[list] = None,
                  response_format: Optional[dict] = None,
                  user_id: Optional[str] = None) -> Dict[str, Any]:
        """A JSON-output call: the one model, no block (the kernel
        injects nothing into ``chat_with_json_output``)."""
        reply = self.model.chat(messages, llms, response_format)
        self._count(user_id, "chat_json")
        return reply

    def chat(self, agent_name: str, session_token: Optional[str],
             messages: list, llms: Optional[list] = None,
             user_id: Optional[str] = None,
             retrieval: Optional[dict] = None,
             session: Optional[int] = None,
             provenance_event: Optional[str] = None) -> Dict[str, Any]:
        """A chat: accepted (the session's user, the arrival snapshot),
        injected, answered by the one model, and its turn stored after
        the reply for the bound user (the kernel's chat flow)."""
        self._check_session(session_token)
        host = self.host
        user, overridden, snapshot, quota_key = host.accept_chat(
            user_id, agent_name, session_token)
        diagnostics, sent = self._inject(
            agent_name, messages, user, session, snapshot, retrieval)
        if overridden and diagnostics is not None:
            diagnostics["identity_overridden"] = overridden
        reply = self.model.chat(sent, llms)
        self._count(user, "chat")
        if diagnostics is not None:
            reply["injection_diagnostics"] = diagnostics
        answer = reply["response"]["response_message"]
        user_message = latest_user_message(messages)
        if self.auto_extract and user_message and answer:
            self._store_turn(agent_name, user_message, answer, user,
                             session, provenance_event, quota_key)
        return reply

    def _inject(self, agent_name, messages, user, session, snapshot,
                retrieval):
        """The injector's frame around ``MemoryPipeline.inject``: the
        consumer's config only under ``consumer_config: honor``, and a
        failed injection reported, not raised. Returns the diagnostics
        (None when injection is off) and the messages to send."""
        if not self.auto_inject:
            return None, messages
        diagnostics: Dict[str, Any] = {"auto_inject_enabled": True,
                                       "injected_count": 0,
                                       "resolved_user_id": None}
        try:
            pipeline = self.host.memory_pipeline()
            k = self.host.max_injected_memories
            max_tokens = self.host.max_memory_tokens
            applied = honors_consumer_config(pipeline, retrieval)
            if applied:
                pipeline, k, max_tokens = consumer_pipeline(
                    pipeline, retrieval, k, max_tokens)
            extra = {} if session is None else {"session": session}
            sent, diagnostics = pipeline.inject(
                agent_name, messages, user_id=user, k=k,
                max_tokens=max_tokens, barrier_snapshot=snapshot, **extra)
            if retrieval:
                diagnostics["consumer_config"] = {
                    "sent": dict(retrieval), "applied": applied}
            if not diagnostics["injected_count"]:
                sent = messages
            return diagnostics, sent
        except Exception as e:
            logger.warning("Context injection failed for agent=%s",
                           agent_name, exc_info=True)
            diagnostics["injected_count"] = 0
            diagnostics["injection_error"] = f"{type(e).__name__}: {e}"
            return diagnostics, messages

    def _store_turn(self, agent_name, user_message, answer, user,
                    session, provenance_event, quota_key) -> None:
        """The turn, filed for the bound user and counted in the
        session's quota bucket, stamped now and stored in a thread of
        the layer's (``write_in_background``)."""
        stamps = {}
        if session is not None:
            stamps["session"] = session
        if provenance_event is not None:
            stamps["provenance_event"] = provenance_event
        params = conversation_request(
            agent_name, user_message, str(answer), user,
            extra_metadata=stamps or None)
        request = HostRequest(agent_name, HostQuery("add_memory", params),
                              session_token=quota_key)

        def release(req):
            # The id as stamped: canonicalized by the stamp, in place.
            self.host._release_stamp(
                req, req.query.params["metadata"]["user_id"])

        def store(req):
            uid = req.query.params["metadata"]["user_id"]
            try:
                serve_or_release(self.host.serve_request, release, req)
                self._count(uid, "turn")
            except Exception:
                logger.warning("Conversation turn failed for user_id=%s",
                               uid, exc_info=True)
                self._count(uid, "turn_failed")

        self._turns.append(write_in_background(
            self.host.stamp_request, store, release, request))

    # -- the deployment's calls ---------------------------------------

    def control(self, op: str, args: Dict[str, Any]) -> Any:
        """The harness's calls: ``open_session``, ``close_session``,
        ``audit``, ``cost``, ``settings``, ``counts``, ``model``."""
        if op == "open_session":
            token = self.host.open_session(args["user_id"])
            return {"session_token": token,
                    "user_id": self.host.sessions.user_of(token)}
        if op == "close_session":
            return {"closed": self.host.close_session(
                args["session_token"])}
        if op == "audit":
            return self.host.audit_rows(args["user_id"])
        if op == "cost":
            uid, waited = self.host.cost_user(args["user_id"])
            records = usage.ACCUMULATOR.take(uid, args.get("wait", 5.0))
            return {
                "user_id": uid, "barrier_wait": waited,
                "backend_llm_tokens": usage.summarize(
                    records, usage.BACKEND_EXTRACTION),
                "embedding_tokens": usage.summarize(
                    records, usage.EMBEDDING),
            }
        if op == "settings":
            return settings_report(self.memory_config, self.backend,
                                   self.tombstones_path)
        if op == "counts":
            # After the turns stored in the background (FC5).
            self.drain()
            uid = self.host.canonical_user_id(args["user_id"])
            with self._lock:
                return dict(self.counts.get(str(uid), Counter()))
        if op == "model":
            return {"config": self.model_config.as_dict(),
                    "calls": self.model.calls,
                    "last_request": self.model.last_request}
        raise ValueError(f"unknown control call {op!r}")

    def drain(self, timeout: float = 120.0) -> None:
        """Wait for the turns stored in the background."""
        for thread in list(self._turns):
            thread.join(timeout)
        self._turns = [t for t in self._turns if t.is_alive()]


def _serve_connection(conn, handle) -> None:
    try:
        while True:
            try:
                message = wire.receive(conn)
            except (EOFError, OSError):
                return
            try:
                result = handle(message)
                wire.send(conn, {"result": result})
            except Exception as e:  # answered, never raised
                logger.warning("layer call failed: %s", e, exc_info=True)
                wire.send(conn, {"error": f"{type(e).__name__}: {e}"})
    finally:
        conn.close()


def serve_forever(layer: MemoryLayer, agents_path: str, control_path: str,
                  agents_key: bytes, control_key: bytes,
                  ready: Optional[threading.Event] = None) -> None:
    """Serve the agents' socket and the deployment's, each connection on
    a thread of its own, until the deployment calls ``stop``."""
    stop = threading.Event()

    def agent_call(message):
        args = message.get("args") or {}
        return layer.serve(args.pop("agent_name"),
                           args.pop("session_token", None),
                           message["op"], args.pop("params", {}))

    def control_call(message):
        if message["op"] == "stop":
            layer.drain()
            stop.set()
            return {"stopped": True}
        if message["op"] == "drain":
            layer.drain()
            return {"drained": True}
        return layer.control(message["op"], message.get("args") or {})

    def accept(listener, handle):
        while not stop.is_set():
            try:
                conn = listener.accept()
            except Exception:
                if stop.is_set():
                    return
                continue
            threading.Thread(target=_serve_connection, args=(conn, handle),
                             daemon=True).start()

    agents = wire.listener(agents_path, agents_key)
    control = wire.listener(control_path, control_key)
    for listener, handle in ((agents, agent_call), (control, control_call)):
        threading.Thread(target=accept, args=(listener, handle),
                         daemon=True).start()
    if ready is not None:
        ready.set()
    print("LAYER READY", flush=True)
    stop.wait()
    agents.close()
    control.close()


def main(argv=None) -> int:
    """Run the layer as its own process. ``--config`` is a JSON file:
    ``memory_config``, ``store_root``, ``model`` (a ``ModelConfig``),
    ``agents_socket``, ``control_socket``; the two auth keys come from
    the environment (``LAYER_AGENTS_KEY``, ``LAYER_CONTROL_KEY``), never
    a file."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--config", required=True)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(name)s: "
                               "%(message)s")
    with open(args.config) as handle:
        spec = json.load(handle)
    usage.install_litellm_logger()
    layer = MemoryLayer(spec["memory_config"], spec["store_root"],
                        ModelConfig.from_dict(spec["model"]))
    layer.require_session = True
    serve_forever(layer, spec["agents_socket"], spec["control_socket"],
                  os.environ["LAYER_AGENTS_KEY"].encode(),
                  os.environ["LAYER_CONTROL_KEY"].encode())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
