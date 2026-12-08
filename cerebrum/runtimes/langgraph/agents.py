"""The benchmark's writers and assistant as the LangGraph app's agents
(AIOS docs/SECOND_RUNTIME.md, "Minimal reproduction", item 3).

**Shared locus.** ``SharedProfileAgent``, ``SharedTaskAgent`` and
``SharedAssistantAgent`` hold an ``AgentMemory`` handle and nothing
else: no store, no model, no settings. They run the kernel writers' and
assistant's logic over it: a writer extracts with the one model
(``chat_json``), searches its own memories of the user, updates those
of its type or creates one; the assistant sends the kernel assistant's
messages through ``chat``. Their memory requests go through this
module's ``create_memory``, ``update_memory`` and ``search_memories``,
called by name, the seams a variant wraps for a kernel writer
(``variants.base._kernel_write``), so ``apply_variant`` reaches them as
it reaches the kernel's agents (the adapters report the locus
``kernel``).

**Replicated and native loci.** The AIOS replicated and native agents,
each with a model client of its own (``OllamaRoute``) built from the
same ``ModelConfig``: a writer's extractor is a ``LangGraphExtractor``
in place of the SDK writer, and the assistant's ``_chat`` calls the
client instead of the kernel.

Writers run benchmark v1 only here (Subtask 22's cells): a v2 session
input is refused.
"""
from typing import Any, Callable, Dict, List, Optional

from cerebrum.example.agents.native.agents import (
    NativeAssistantAgent,
    NativeMemory,
    NativeProfileAgent,
    NativeTaskAgent,
)
from cerebrum.example.agents.replicated.agents import (
    ReplicatedAssistantAgent,
    ReplicatedMemory,
    ReplicatedProfileAgent,
    ReplicatedTaskAgent,
)
from cerebrum.example.agents.shared_memory_utils import (
    FIELD_STRUCTURED,
    MEMORY_TYPE_PROFILE,
    MEMORY_TYPE_TASK_CONTEXT,
    POLICY_PRIVATE,
    POLICY_SHARED,
    build_memory_metadata,
    extract_validated,
    parse_v2_session,
    structured,
)
from cerebrum.example.agents.writer_formats import (
    PROFILE_FORMAT,
    TASK_CONTEXT_FORMAT,
    system_prompt,
    writer_messages,
)
from cerebrum.utils.json_reply import parse_json_reply

ModelCall = Callable[[List[dict], Optional[list], Optional[dict]], dict]


class LangGraphExtractor:
    """A writer's extraction, as the kernel writer's ``extract``
    (``extract_validated`` over one JSON-output call per attempt), with
    the call made by ``call(messages, llms, response_format)``."""

    def __init__(self, memory_type: str, prompt: str,
                 response_format: dict, call: ModelCall):
        self.memory_type = memory_type
        self.prompt = prompt
        self.response_format = response_format
        self.call = call
        self.llms: Optional[list] = None
        self.token_usage = None

    def extract(self, task_input: str):
        return extract_validated(
            self.memory_type,
            lambda llms: self._extract_once(task_input, llms),
            lambda: self.token_usage,
            llms=self.llms,
        )

    def _extract_once(self, task_input: str, llms: Optional[list]) -> Any:
        self.token_usage = None
        reply = self.call(
            writer_messages(self.prompt, task_input),
            llms if llms is not None else self.llms,
            self.response_format,
        )
        self.token_usage = reply.get("token_usage")
        return parse_json_reply(reply["response"]["response_message"])


# -- The shared locus's memory requests (the variant seams) ------------

def create_memory(agent_name: str, content: Optional[str] = None,
                  metadata: Optional[dict] = None, *, memory) -> dict:
    """The SDK's ``create_memory`` over the handle. The reply also
    carries the metadata sent, as a variant left it (the kernel harness
    records what the writer's request carried)."""
    sent = dict(metadata or {})
    return {"response": memory.write(content, metadata or {}),
            "sent_metadata": sent}


def update_memory(agent_name: str, memory_id: str,
                  content: Optional[str] = None,
                  metadata: Optional[dict] = None, *, memory) -> dict:
    """The SDK's ``update_memory`` over the handle."""
    return {"response": memory.update(memory_id, content, metadata)}


def search_memories(agent_name: str, query: str, k: int = 5, *, memory,
                    user_id: Optional[str] = None) -> dict:
    """The SDK's ``search_memories`` over the handle."""
    return {"response": memory.search(query, k=k, user_id=user_id)}


class _SharedWriter:
    """The kernel writer's logic (``ProfileAgent._upsert_profile_memory``)
    over the layer's handle."""

    memory_type = ""
    query_prefix = ""
    agent_dir = ""
    response_format: dict = {}

    def __init__(self, agent_name: str, memory: Any):
        self.agent_name = agent_name
        self.memory = memory
        self.extractor = LangGraphExtractor(
            self.memory_type, system_prompt(self.agent_dir),
            self.response_format, self._chat_json)
        self.user_id: Optional[str] = None
        self.llms: Optional[list] = None
        self.share_memory = True
        self.extra_metadata: Dict[str, Any] = {}

    def _chat_json(self, messages, llms, response_format) -> dict:
        return self.memory.chat_json(messages, llms, response_format,
                                     user_id=self.user_id)

    def run(self, task_input: str) -> dict:
        if parse_v2_session(task_input) is not None:
            raise ValueError("the LangGraph writers run benchmark v1 only")
        self._extraction = None
        try:
            return self._run(task_input)
        except Exception as e:  # as the kernel's writers answer
            extraction = self._extraction
            return {"agent_name": self.agent_name, "result": f"Error: {e}",
                    "written": None,
                    "token_usage": self.extractor.token_usage,
                    **(extraction.report() if extraction else {})}

    def _run(self, task_input: str) -> dict:
        self.extractor.llms = self.llms
        extraction = self._extraction = self.extractor.extract(task_input)
        report = extraction.report()
        if extraction.failed:
            return {"agent_name": self.agent_name,
                    "result": f"Writer failed: {extraction.problems}",
                    "written": None,
                    "token_usage": self.extractor.token_usage, **report}
        user_id = str(self.user_id or "").strip()
        if not user_id:
            return {"agent_name": self.agent_name,
                    "result": "Extracted (memory write skipped: no "
                              f"user_id): {extraction.text}",
                    "written": None,
                    "token_usage": self.extractor.token_usage, **report}
        written, ids = self._upsert(user_id, extraction.text,
                                    structured(extraction.fields))
        return {"agent_name": self.agent_name,
                "result": f"Stored for {user_id}: {extraction.text} "
                          f"Memory IDs: {ids}",
                "written": written, "stored_rows": len(ids),
                "stored_content": extraction.text,
                "token_usage": self.extractor.token_usage, **report}

    def _upsert(self, user_id: str, content: str, fields_json: str):
        """Search the agent's own memories of the user, update those of
        its type, or create one (the kernel writer's requests).
        Returns the metadata written and the ids."""
        found = search_memories(
            self.agent_name, f"{self.query_prefix} {user_id}",
            memory=self.memory, user_id=user_id)
        reply = (found or {}).get("response") or {}
        matching = [r for r in reply.get("search_results") or []
                    if (r.get("metadata") or {}).get("memory_type")
                    == self.memory_type]
        if matching:
            ids = []
            for row in matching:
                memory_id = row.get("memory_id", row.get("id", ""))
                if memory_id:
                    update_memory(
                        self.agent_name, memory_id, content=content,
                        metadata={"user_id": user_id,
                                  FIELD_STRUCTURED: fields_json,
                                  **self.extra_metadata},
                        memory=self.memory)
                    ids.append(memory_id)
            return dict(matching[0].get("metadata") or {}), ids
        metadata = build_memory_metadata(
            owner_agent=self.agent_name, user_id=user_id,
            memory_type=self.memory_type,
            sharing_policy=(POLICY_SHARED if self.share_memory
                            else POLICY_PRIVATE),
            **{FIELD_STRUCTURED: fields_json}, **self.extra_metadata)
        created = create_memory(self.agent_name, content=content,
                                metadata=metadata, memory=self.memory)
        memory_id = ((created or {}).get("response") or {}).get(
            "memory_id")
        written = (created or {}).get("sent_metadata", metadata)
        return written, [memory_id] if memory_id else []


class SharedProfileAgent(_SharedWriter):
    memory_type = MEMORY_TYPE_PROFILE
    query_prefix = "profile"
    agent_dir = "profile_agent"
    response_format = PROFILE_FORMAT


class SharedTaskAgent(_SharedWriter):
    memory_type = MEMORY_TYPE_TASK_CONTEXT
    query_prefix = "task context"
    agent_dir = "task_agent"
    response_format = TASK_CONTEXT_FORMAT


class SharedAssistantAgent:
    """The kernel assistant's request through the layer's ``chat``: the
    layer injects the block and stores the turn, as the kernel does."""

    def __init__(self, agent_name: str, memory: Any):
        self.agent_name = agent_name
        self.memory = memory
        self.system_prompt = system_prompt("assistant_agent")
        self.user_id: Optional[str] = None
        self.llms: Optional[list] = None
        # A V4 consumer's own retrieval config (the kernel's channel):
        # applied only under consumer_config: honor.
        self.retrieval: Optional[dict] = None

    def run(self, task_input: str) -> dict:
        messages = [{"role": "system", "content": self.system_prompt},
                    {"role": "user", "content": task_input}]
        retrieval = dict(self.retrieval) if self.retrieval else None
        try:
            response = self.memory.chat(messages, llms=self.llms,
                                        user_id=self.user_id,
                                        retrieval=retrieval)
        except Exception as e:  # as the kernel's assistant answers
            return {"agent_name": self.agent_name, "result": f"Error: {e}",
                    "rounds": 0}
        result = {"agent_name": self.agent_name,
                  "result": response["response"]["response_message"],
                  "rounds": 1}
        for key in ("injection_diagnostics", "token_usage", "llm_timing",
                    "decoding"):
            if response.get(key) is not None:
                result[key] = response[key]
        result["model_request"] = response.get("request")
        return result


# -- The replicated and native loci ------------------------------------

def _own_extractor(writer, route) -> LangGraphExtractor:
    formats = {MEMORY_TYPE_PROFILE: ("profile_agent", PROFILE_FORMAT),
               MEMORY_TYPE_TASK_CONTEXT: ("task_agent",
                                          TASK_CONTEXT_FORMAT)}
    agent_dir, response_format = formats[writer.memory_type]
    return LangGraphExtractor(writer.memory_type, system_prompt(agent_dir),
                              response_format, route.chat)


class _OwnModel:
    """An assistant whose ``_chat`` is its own model client."""

    route: Any = None
    _last_request: Optional[dict] = None

    def _chat(self, messages: List[dict]) -> Optional[dict]:
        reply = self.route.chat(messages, self.llms)
        self._last_request = reply.get("request")
        return reply

    def run(self, task_input: str) -> dict:
        self._last_request = None
        result = super().run(task_input)
        result["model_request"] = self._last_request
        return result


class LGReplicatedProfileAgent(ReplicatedProfileAgent):
    def __init__(self, agent_name: str, memory: ReplicatedMemory, route):
        super().__init__(agent_name, memory)
        self.extractor = _own_extractor(self, route)


class LGReplicatedTaskAgent(ReplicatedTaskAgent):
    def __init__(self, agent_name: str, memory: ReplicatedMemory, route):
        super().__init__(agent_name, memory)
        self.extractor = _own_extractor(self, route)


class LGReplicatedAssistantAgent(_OwnModel, ReplicatedAssistantAgent):
    def __init__(self, agent_name: str, memory: ReplicatedMemory, route):
        ReplicatedAssistantAgent.__init__(self, agent_name, memory)
        self.route = route


class LGNativeProfileAgent(NativeProfileAgent):
    def __init__(self, agent_name: str, memory: NativeMemory, route):
        super().__init__(agent_name, memory)
        self.extractor = _own_extractor(self, route)


class LGNativeTaskAgent(NativeTaskAgent):
    def __init__(self, agent_name: str, memory: NativeMemory, route):
        super().__init__(agent_name, memory)
        self.extractor = _own_extractor(self, route)


class LGNativeAssistantAgent(_OwnModel, NativeAssistantAgent):
    def __init__(self, agent_name: str, memory: NativeMemory, route):
        NativeAssistantAgent.__init__(self, agent_name, memory)
        self.route = route
