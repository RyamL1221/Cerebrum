"""Agent execution pipeline for the shared memory evaluation harness.

Handles loading agents locally and running them in sequence:
ProfileAgent → TaskAgent → AssistantAgent. The share_memory flag
controls whether agents store memories as shared or private,
corresponding to the Phase 2 and Phase 1 experimental conditions.

The pipeline captures injection diagnostics from the kernel response
(when auto_inject is enabled) and tracks written memory metadata
by intercepting create_memory calls from the harness side.
"""

import contextlib
import logging
import time
import json
from dataclasses import dataclass, field, replace
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import requests

logger = logging.getLogger(__name__)

from cerebrum.example.agents.profile_agent import agent as profile_agent_module
from cerebrum.example.agents.profile_agent.agent import ProfileAgent
from cerebrum.example.agents.task_agent import agent as task_agent_module
from cerebrum.example.agents.task_agent.agent import TaskAgent
from cerebrum.example.agents.assistant_agent.agent import AssistantAgent
from cerebrum.memory.apis import search_memories, create_memory

from benchmarks.shared_memory.conditions import (
    LANGGRAPH_CONDITIONS,
    canonical_condition,
)
from cerebrum.example.agents.native import backends as native_backends
from cerebrum.example.agents.native.agents import (
    NativeAssistantAgent,
    NativeMemory,
    NativeProfileAgent,
    NativeTaskAgent,
)
from cerebrum.example.agents import variants as variant_catalog
from cerebrum.example.agents.variants import apply_variant
from benchmarks.shared_memory import judge_free
from cerebrum.utils import usage
from benchmarks.shared_memory.models import (
    EMPTY_WRITE_IS_LOSS_V1,
    InjectedMemoryEntry,
    InjectionDiagnostics,
    JudgeFreeMeasures,
    LatencyBreakdown,
    RetrievalLog,
    RetrievalLogEntry,
    SyntheticTrialData,
    TokenUsage,
    V2UserData,
    WrittenMemoryRecord,
)

# Benchmark v2, Amendment 6 (AIOS docs/BENCHMARK_V2.md): a native
# consumer's k. The kernel's max_injected_memories (30 in v2) is the
# kernel and replicated loci's, whose 300-token budget limits a block;
# a native consumer has no budget and keeps the reference k, 10.
V2_NATIVE_K = 10


@dataclass
class PipelineResult:
    """Result from a single trial's agent pipeline execution."""

    profile_result: dict
    task_result: dict
    assistant_result: dict
    assistant_response: str
    latency_seconds: float
    retrieval_log: Optional[RetrievalLog] = None
    injection_diagnostics: Optional[InjectionDiagnostics] = None
    written_memories: List[WrittenMemoryRecord] = field(default_factory=list)
    method: str = ""
    retrieved_context_count: Optional[int] = None
    token_usage: TokenUsage = field(default_factory=TokenUsage)
    writer_tokens: TokenUsage = field(default_factory=TokenUsage)
    latency_breakdown: LatencyBreakdown = field(
        default_factory=LatencyBreakdown
    )
    # The memory backend's own calls. Native agents report them; for the
    # kernel conditions they are None here and read from the kernel's
    # /memory/cost under ``backend_usage_user_id`` once the trial's
    # background conversation write has run (run_evaluation).
    backend_llm_tokens: Optional[TokenUsage] = None
    embedding_tokens: Optional[TokenUsage] = None
    backend_usage_user_id: Optional[str] = None
    # The memory pipeline library's version that ran the trial's memory
    # logic (the kernel's, or the replicated agents'); None otherwise.
    pipeline_version: Optional[str] = None
    # Writers whose extraction never validated (they stored nothing; the
    # trial is not scored), and each writer's retries (Subtask 9).
    writer_failed: List[str] = field(default_factory=list)
    writer_retries: Dict[str, int] = field(default_factory=dict)
    # Each writer's extraction attempts: {attempt, temperature, seed}.
    writer_attempt_settings: Dict[str, List[dict]] = field(
        default_factory=dict
    )
    # Whether the memory backend ran its own extraction on the writes
    # (Mem0 with infer=True); None for conditions without a backend.
    backend_extraction: Optional[bool] = None
    # The rows each writer's write left in the store ({agent: n}); 0
    # when the backend's extraction kept nothing. Writers that do not
    # report it are absent.
    writer_stored_rows: Dict[str, int] = field(default_factory=dict)
    # The memory backend the writes went to (the kernel's
    # /memory/config ``provider``, or the agents' ``memory.backend``);
    # it decides whether an empty write is a failure (Amendment 5).
    memory_backend: Optional[str] = None
    # The temperature and seed the kernel applied to the assistant's
    # model call (its /query reply's ``decoding``; Subtask 9d).
    decoding: Optional[Dict[str, Any]] = None
    # Heterogeneity (Subtask 10): {agent: variant} applied, {agent:
    # reason} for aspects the locus had no channel for, and the
    # judge-free measures of what reached the consumer.
    variants_applied: Dict[str, str] = field(default_factory=dict)
    variants_not_applied: Dict[str, str] = field(default_factory=dict)
    judge_free: Optional[JudgeFreeMeasures] = None
    # A LangGraph cell's runtime record (Subtask 22): the runtime, the
    # model configuration, the layer's call counts, the consumer's
    # model request. None for the AIOS runtime.
    runtime: Optional[Dict[str, Any]] = None


def provenance(agent_name: str, user_id: str) -> Dict[str, str]:
    """The metadata the harness adds to every write an agent makes: who
    wrote it for which user (AIOS docs/HETEROGENEITY.md). No memory
    logic reads it, and no variant changes it."""
    return {"provenance_agent": agent_name, "provenance_user": user_id}


class VariantRunner:
    """Runs each agent of a trial under its scheduled variant and keeps
    what was applied and what the locus could not apply. ``faults`` is
    ``{agent: variant}``, a fault's variant for the faulty agent
    (Subtask 18, ``variants.faults``), applied instead of the schedule's
    for that agent and kept apart from ``codes``."""

    def __init__(self, variants: Optional[Dict[str, str]], locus: str,
                 faults: Optional[Dict[str, Any]] = None,
                 ablation: Optional[Dict[str, Any]] = None):
        self.codes = dict(variants or {})
        self.faults = dict(faults or {})
        # The kernel's ablation switches: whether its consumer channel
        # honors a V4 consumer's own config (Subtask 19).
        self.ablation = dict(ablation or {})
        for agent in list(self.codes) + list(self.faults):
            variant_catalog.role_of(agent)  # unknown agents fail early
        self.locus = locus
        self.not_applied: Dict[str, str] = {}
        # The user id each run tagged its requests with (a V2 variant
        # rewrites it), in run order.
        self.user_ids: List[str] = []

    def run(self, agent_name: str, agent: Any, task_input: str) -> dict:
        code = self.codes.get(agent_name)
        variant = variant_catalog.variant(code) if code else None
        if agent_name in self.faults:
            variant = self.faults[agent_name]
            code = variant.code
        with apply_variant(variant, agent, agent_name, self.locus,
                           ablation=self.ablation) as skipped:
            if skipped:
                self.not_applied[agent_name] = f"{code}: {skipped}"
            if getattr(agent, "user_id", None):
                self.user_ids.append(agent.user_id)
            return agent.run(task_input)


def trial_backend_usage(backend: dict, user_ids: List[str]) -> dict:
    """An agent-managed trial's backend usage: what the assistant's run
    took under its own user id, plus the calls tagged with the trial's
    other ids (``VariantRunner.user_ids``): a V2 writer's rewritten id,
    or the writers' base id when a V2 assistant's was rewritten. Without
    them those calls were never counted (as benchmark v2's Amendment 2,
    ``history.ManagedLocus.backend_usage``). A take removes what it
    returns, so no call is counted twice."""
    records = list(backend.get("records") or [])
    for user_id in dict.fromkeys(user_ids):  # each id once, in order
        records += usage.ACCUMULATOR.take(user_id)
    return {
        "backend_llm_tokens": usage.summarize(
            records, usage.BACKEND_EXTRACTION),
        "embedding_tokens": usage.summarize(records, usage.EMBEDDING),
        "records": records,
    }


def measures(
    trial_data: SyntheticTrialData, user_id: str,
    diagnostics: Optional[InjectionDiagnostics],
    written: List[WrittenMemoryRecord],
    answer: Optional[str] = None,
) -> JudgeFreeMeasures:
    """The trial's judge-free measures (``judge_free.measure``);
    ``answer`` is the assistant's."""
    return judge_free.measure(
        trial_data.profile, user_id, diagnostics, written, answer=answer
    )


def writer_report(*writer_results: dict) -> tuple:
    """``(writer_failed, writer_retries, writer_attempt_settings)`` from
    the writers' results."""
    failed, retries, settings = [], {}, {}
    for result in writer_results:
        name = result.get("agent_name", "")
        if "writer_retries" in result:
            retries[name] = result["writer_retries"]
        if "writer_attempt_settings" in result:
            settings[name] = result["writer_attempt_settings"]
        if result.get("writer_failed"):
            failed.append(name)
    return failed, retries, settings


def writer_stored(*writer_results: dict) -> Dict[str, int]:
    """``{agent: rows stored}`` from the writers that report it."""
    return {
        result.get("agent_name", ""): result["stored_rows"]
        for result in writer_results
        if isinstance(result.get("stored_rows"), int)
    }


def _empty_writers(backend_extraction: Optional[bool],
                   writer_stored_rows: Dict[str, int]) -> List[str]:
    if backend_extraction is not True:
        return []
    return sorted(a for a, n in writer_stored_rows.items() if n == 0)


def writes_without_fact(
    backend_extraction: Optional[bool],
    writer_stored_rows: Dict[str, int],
    memory_backend: Optional[str],
) -> List[str]:
    """The writers whose write stored no row on a backend whose empty
    write is a lost memory (``EMPTY_WRITE_IS_LOSS_V1``, Amendment 5), else
    []."""
    if memory_backend not in EMPTY_WRITE_IS_LOSS_V1:
        return []
    return _empty_writers(backend_extraction, writer_stored_rows)


def extraction_failure(
    backend_extraction: Optional[bool],
    writer_stored_rows: Dict[str, int],
    backend_llm_tokens: Optional[TokenUsage],
    memory_backend: Optional[str] = None,
) -> Optional[str]:
    """Why a trial whose backend extracts facts (Mem0, infer=True) is a
    failure although every writer succeeded, or None.

    Mem0 logs and swallows its extraction LLM's errors (an Azure
    firewall refusal, Subtask 10) and stores nothing, so the trial runs
    on with an empty store. Two signs give it away: a writer whose write
    stored no row, and a trial with no backend LLM call at all. Each
    trial's user is new, so every writer creates and Mem0 extracts. On a
    backend in ``EMPTY_WRITE_IS_LOSS_V1`` (Graphiti, Amendment 5;
    A-MEM) an empty write is a lost memory (``writes_without_fact``),
    not a failure; no backend LLM call still is. Mem0 keeps this rule in
    v1 (Amendment 9 is v2's): a v1 kernel writer reads a create the
    kernel refused as one that stored nothing.
    """
    if backend_extraction is not True:
        return None
    empty = _empty_writers(backend_extraction, writer_stored_rows)
    if empty and memory_backend not in EMPTY_WRITE_IS_LOSS_V1:
        return ("backend_extraction_failed: stored no rows: "
                + ", ".join(empty))
    if backend_llm_tokens is not None and backend_llm_tokens.calls == 0:
        return "backend_extraction_failed: no backend LLM calls recorded"
    return None


def model_name(llms: Optional[list]) -> Optional[str]:
    """The LiteLLM-style name (``<backend>/<model>``) of a run's model."""
    if not llms:
        return None
    entry = llms[0]
    name, backend = entry.get("name"), entry.get("backend")
    return f"{backend}/{name}" if backend else name


LATENCY_KEYS = tuple(LatencyBreakdown.model_fields)


def cost_fields(
    assistant_result: dict, writer_results: List[dict],
    llms: Optional[list],
) -> dict:
    """The assistant's and the writers' token usage and the latency
    breakdown, as PipelineResult fields.

    A call counts when the kernel replied (its result carries a
    ``token_usage`` key, None when the backend reports no usage).
    The latency keys come from the injection diagnostics, where the
    kernel or the native agent put them; without diagnostics only the
    kernel's model-call timing is known.
    """
    model = model_name(llms)

    def usage(results: List[dict]) -> TokenUsage:
        calls = []
        for r in results:
            if "token_usages" in r:  # a writer's extraction attempts
                calls += r["token_usages"]
            elif "token_usage" in r:
                calls.append(r["token_usage"])
        return TokenUsage.of_calls(calls, model)

    source = assistant_result.get("injection_diagnostics")
    if not isinstance(source, dict) or "llm_ms" not in source:
        source = assistant_result.get("llm_timing") or {}
    return {
        "decoding": assistant_result.get("decoding"),
        "token_usage": usage([assistant_result]),
        "writer_tokens": usage(writer_results),
        "latency_breakdown": LatencyBreakdown(**{
            key: source[key] for key in LATENCY_KEYS if key in source
        }),
    }


class AgentPipeline:
    """Runs the three-agent pipeline for a single trial.

    Instantiates ProfileAgent, TaskAgent, and AssistantAgent in sequence,
    configuring the share_memory attribute based on the experimental
    condition. Measures AssistantAgent latency for metric collection.

    Instead of patching search_memories on the agent side, the pipeline:
    - Patches create_memory to capture WrittenMemoryRecord entries
    - Extracts injection diagnostics from the kernel's llm_chat response
    - Falls back to a harness-side search_memories audit query when the
      kernel does not return diagnostics

    Args:
        share_memory: If True, agents use sharing_policy="shared" (Phase 2).
            If False, agents use sharing_policy="private" (Phase 1).
        assistant_llms: Optional model override for AssistantAgent LLM calls.
    """

    def __init__(self, share_memory: bool, assistant_llms: list | None = None):
        self.share_memory = share_memory
        self.assistant_llms = assistant_llms

    def run_trial(
        self, trial_data: SyntheticTrialData,
        variants: Optional[Dict[str, str]] = None,
    ) -> PipelineResult:
        """Execute the full agent pipeline for one trial.

        Args:
            trial_data: The synthetic data for this trial, containing
                profile, task_context, and follow_up_query.
            variants: ``{agent: variant}`` for a heterogeneity trial
                (Subtask 10); each agent runs under its variant.

        Returns:
            PipelineResult with all agent outputs, assistant latency,
            injection diagnostics, and written memory records.
        """
        written_records: List[WrittenMemoryRecord] = []
        runner = VariantRunner(variants, "kernel")

        # Capture reference to real create_memory before patching
        from cerebrum.memory.apis import create_memory as _real_create_memory

        def capturing_create_memory(agent_name, content, metadata=None, base_url=None):
            """Intercept create_memory to capture written metadata."""
            if metadata:
                written_records.append(WrittenMemoryRecord(
                    agent_name=metadata.get("owner_agent", agent_name),
                    memory_type=metadata.get("memory_type", ""),
                    sharing_policy=metadata.get("sharing_policy", "private"),
                    user_id=metadata.get("user_id", ""),
                ))
            # Call through to the real create_memory (captured before patch)
            return _real_create_memory(agent_name, content, metadata=metadata, base_url=base_url)

        # The agents import create_memory by name, so patch their modules'
        # references as well as the SDK's own.
        with patch("cerebrum.memory.apis.create_memory", side_effect=capturing_create_memory), \
                patch.object(profile_agent_module, "create_memory", side_effect=capturing_create_memory), \
                patch.object(task_agent_module, "create_memory", side_effect=capturing_create_memory):
            # Step 1: Run ProfileAgent with synthetic profile data
            profile_agent = ProfileAgent("profile_agent")
            profile_agent.share_memory = self.share_memory
            profile_agent.user_id = trial_data.user_id
            profile_agent.llms = self.assistant_llms
            profile_agent.extra_metadata = provenance(
                "profile_agent", trial_data.user_id
            )
            profile_result = runner.run(
                "profile_agent", profile_agent,
                json.dumps(trial_data.profile.model_dump()),
            )

            # Diagnostic: verify Mem0 actually stored profile memories
            if self.share_memory:
                diag_response = search_memories(
                    agent_name="profile_agent",
                    query=f"profile {trial_data.user_id}",
                )
                diag_results = []
                if diag_response and isinstance(diag_response, dict):
                    resp = diag_response.get("response", {})
                    if resp and isinstance(resp, dict):
                        diag_results = resp.get("search_results", []) or []
                if diag_results:
                    logger.info(
                        "Mem0 diagnostic: found %d results for user_id=%s after ProfileAgent write",
                        len(diag_results), trial_data.user_id
                    )
                else:
                    logger.warning(
                        "Mem0 diagnostic: 0 results for user_id=%s after ProfileAgent write. "
                        "Mem0 fact extraction may have failed silently.",
                        trial_data.user_id
                    )

            # Step 2: Run TaskAgent with synthetic task context data
            task_agent = TaskAgent("task_agent")
            task_agent.share_memory = self.share_memory
            task_agent.user_id = trial_data.user_id
            task_agent.llms = self.assistant_llms
            task_agent.extra_metadata = provenance(
                "task_agent", trial_data.user_id
            )
            task_result = runner.run(
                "task_agent", task_agent,
                json.dumps(trial_data.task_context.model_dump()),
            )
            failed, retries, attempts = writer_report(
            profile_result, task_result
        )
            if failed:
                result = self._writer_failure(
                    profile_result, task_result, written_records,
                    trial_data.user_id,
                )
                result.variants_applied = runner.codes
                result.variants_not_applied = runner.not_applied
                return result

            # Step 3: Run AssistantAgent with follow-up query, measuring latency
            assistant_agent = AssistantAgent("assistant_agent")
            assistant_agent.share_memory = self.share_memory
            assistant_agent.user_id = trial_data.user_id
            assistant_agent.llms = self.assistant_llms

            start_time = time.time()
            assistant_result = runner.run(
                "assistant_agent", assistant_agent,
                trial_data.follow_up_query,
            )
            latency_seconds = time.time() - start_time

        # Extract the response text from the assistant result
        assistant_response = assistant_result.get("result", "")

        # Try to extract injection diagnostics from the kernel response
        injection_diagnostics = self._extract_injection_diagnostics(assistant_result)

        # Build retrieval log: use kernel diagnostics or fall back to audit query
        if injection_diagnostics is not None:
            retrieval_log = self._retrieval_log_from_diagnostics(injection_diagnostics)
            retrieval_log.injection_status = "confirmed"
        else:
            retrieval_log = self._audit_shared_memories(
                trial_data.user_id, trial_data.follow_up_query
            )
            if retrieval_log.shared_memory_count > 0:
                retrieval_log.injection_status = "audit_inferred"
            elif self.share_memory:
                retrieval_log.injection_status = "unknown"
                logger.warning(
                    "Observability gap: kernel diagnostics absent and audit "
                    "query returned 0 results for Phase 2 trial. "
                    "Injection status unknown."
                )

        return PipelineResult(
            profile_result=profile_result,
            task_result=task_result,
            assistant_result=assistant_result,
            assistant_response=assistant_response,
            latency_seconds=latency_seconds,
            retrieval_log=retrieval_log,
            injection_diagnostics=injection_diagnostics,
            written_memories=written_records,
            backend_usage_user_id=trial_data.user_id,
            pipeline_version=self._kernel_pipeline_version(),
            writer_retries=retries,
            writer_attempt_settings=attempts,
            backend_extraction=self._kernel_backend_extraction(),
            writer_stored_rows=writer_stored(profile_result, task_result),
            memory_backend=self._kernel_memory_backend(),
            variants_applied=runner.codes,
            variants_not_applied=runner.not_applied,
            judge_free=measures(
                trial_data, trial_data.user_id, injection_diagnostics,
                written_records, answer=assistant_response,
            ),
            **cost_fields(
                assistant_result, [profile_result, task_result],
                self.assistant_llms,
            ),
        )

    def _writer_failure(
        self, profile_result: dict, task_result: dict,
        written: List[WrittenMemoryRecord], user_id: str,
    ) -> PipelineResult:
        """The trial ends after the writers: one stored nothing, so the
        assistant is not run and the trial is not scored."""
        failed, retries, attempts = writer_report(
            profile_result, task_result
        )
        return PipelineResult(
            profile_result=profile_result,
            task_result=task_result,
            assistant_result={},
            assistant_response="",
            latency_seconds=0.0,
            written_memories=written,
            backend_usage_user_id=user_id,
            pipeline_version=self._kernel_pipeline_version(),
            writer_failed=failed,
            writer_retries=retries,
            writer_attempt_settings=attempts,
            backend_extraction=self._kernel_backend_extraction(),
            **cost_fields({}, [profile_result, task_result],
                          self.assistant_llms),
        )

    @classmethod
    def _kernel_backend_extraction(cls) -> Optional[bool]:
        """Whether the kernel's memory backend extracts facts itself
        (``/memory/config`` ``backend_extraction``)."""
        return cls._kernel_memory_config().get("backend_extraction")

    @classmethod
    def _kernel_memory_backend(cls) -> Optional[str]:
        """The kernel's memory provider (``/memory/config``
        ``provider``), or None when it cannot be read."""
        try:
            return cls._kernel_memory_config().get("provider")
        except (requests.RequestException, OSError, ValueError) as e:
            logger.warning("Kernel memory provider unavailable: %s", e)
            return None

    def _extract_injection_diagnostics(
        self, assistant_result: dict
    ) -> Optional[InjectionDiagnostics]:
        """Extract injection diagnostics from the kernel's llm_chat response.

        The kernel may include an ``injection_diagnostics`` field in the
        response when ``auto_inject`` is enabled.

        Args:
            assistant_result: The raw result dict from AssistantAgent.run().

        Returns:
            InjectionDiagnostics if the kernel provided them, else None.
        """
        diag_data = assistant_result.get("injection_diagnostics")
        if not isinstance(diag_data, dict):
            return None

        entries = []
        for mem in diag_data.get("injected_memories", []):
            entries.append(InjectedMemoryEntry(
                owner_agent=mem.get("owner_agent", ""),
                memory_type=mem.get("memory_type", ""),
                match_score=mem.get("match_score"),
                memory_id=mem.get("memory_id"),
                user_id=mem.get("user_id"),
                sharing_policy=mem.get("sharing_policy"),
                provenance_agent=mem.get("provenance_agent"),
                provenance_user=mem.get("provenance_user"),
                # Benchmark v2's per-row fields (None in v1 replies).
                provenance_event=mem.get("provenance_event"),
                content=mem.get("content"),
                fact_key=mem.get("fact_key"),
                session=mem.get("session")
                if isinstance(mem.get("session"), int) else None,
            ))

        selection = {
            field: diag_data[field]
            for field in InjectionDiagnostics.model_fields
            if field in diag_data
            and field not in ("injected_count", "injected_memories")
        }
        return InjectionDiagnostics(
            injected_count=diag_data.get("injected_count", len(entries)),
            injected_memories=entries,
            **selection,
        )

    def _retrieval_log_from_diagnostics(
        self, diagnostics: InjectionDiagnostics
    ) -> RetrievalLog:
        """Build a RetrievalLog from kernel injection diagnostics.

        Args:
            diagnostics: The InjectionDiagnostics extracted from the response.

        Returns:
            RetrievalLog populated from the diagnostics data.
        """
        entries = []
        cross_agent = False
        for mem in diagnostics.injected_memories:
            entries.append(RetrievalLogEntry(
                owner_agent=mem.owner_agent,
                memory_type=mem.memory_type,
            ))
            if mem.owner_agent != "assistant_agent":
                cross_agent = True

        return RetrievalLog(
            shared_memory_count=diagnostics.injected_count,
            retrieved_memories=entries,
            cross_agent_found=cross_agent,
        )

    # Kernel over-fetches 4× to compensate for post-retrieval filtering
    AUDIT_FETCH_FACTOR = 4
    WRITER_AGENTS = ["profile_agent", "task_agent"]

    @staticmethod
    def _kernel_memory_config() -> dict:
        """Read the live kernel's memory selection settings."""
        from cerebrum.config.config_manager import config

        response = requests.get(
            f"{config.get_kernel_url()}/memory/config", timeout=10
        )
        response.raise_for_status()
        return response.json()

    @classmethod
    def _kernel_pipeline_version(cls) -> Optional[str]:
        """The kernel's memory pipeline library version, or None when the
        kernel does not report one (or cannot be read)."""
        try:
            return cls._kernel_memory_config().get("pipeline_version")
        except (requests.RequestException, OSError, ValueError) as e:
            logger.warning("Kernel pipeline_version unavailable: %s", e)
            return None

    def _audit_shared_memories(self, user_id: str, query_text: str) -> RetrievalLog:
        """Query the kernel from the harness side to audit shared memories.

        Issues one query per writer agent in WRITER_AGENTS, routing each
        through the writer's own agent_name so the kernel returns that
        agent's owned memories. Merges and deduplicates results before
        applying the existing relevance threshold filter.

        This works around the kernel's agent-scoping without modifying
        the kernel itself — each query routes through the correct owner
        so the syscall handler returns results for that agent's memories.

        Args:
            user_id: The user identifier to scope the audit query.
            query_text: The actual user message (follow-up query) — matches
                the kernel injector's ``content`` parameter.

        Returns:
            RetrievalLog built from the merged audit query results.
        """
        if not user_id:
            return RetrievalLog()

        from cerebrum.memory.apis import MemoryQuery
        from cerebrum.utils.communication import send_request
        from cerebrum.config.config_manager import config

        # Fan-out: one query per writer agent, routed through that
        # agent's name so the kernel returns its owned memories.
        # Each writer gets its own try/except for per-writer isolation.
        all_results = []
        memory_config = self._kernel_memory_config()
        audit_top_k = (
            memory_config["max_injected_memories"] * self.AUDIT_FETCH_FACTOR
        )
        for writer_agent in self.WRITER_AGENTS:
            try:
                query_obj = MemoryQuery(
                    operation_type="retrieve_memory",
                    params={
                        "content": query_text,
                        "k": audit_top_k,
                        "user_id": user_id,
                        "sharing_policy": "shared",
                        "agent_name": writer_agent,
                    },
                )
                result = send_request(writer_agent, query_obj, config.get_kernel_url())
                # Per-writer instrumentation: raw result count before filtering
                raw_count = 0
                if isinstance(result, dict):
                    resp = result.get("response", {})
                    if isinstance(resp, dict):
                        raw_count = len(resp.get("search_results", []) or [])
                logger.debug(
                    "Audit fan-out [%s]: raw_count=%d", writer_agent, raw_count
                )
                all_results.append(result)
            except Exception as e:
                logger.warning("Audit query for %s failed: %s", writer_agent, e)
                continue

        # If ALL writers failed, return empty RetrievalLog gracefully
        if not all_results:
            return RetrievalLog()

        # Merge search_results from all fan-out responses
        merged_search_results = []
        for result in all_results:
            if isinstance(result, dict):
                resp = result.get("response", {})
                if isinstance(resp, dict):
                    merged_search_results.extend(resp.get("search_results", []) or [])

        # Post-merge instrumentation: total merged count before dedup
        logger.info(
            "Audit post-merge: merged_count=%d (before dedup)", len(merged_search_results)
        )

        # Deduplicate by memory_id only (stable provider key).
        # Entries with null/empty memory_id skip dedup entirely — always included.
        seen_ids = set()
        unique_results = []
        dropped_ids = []
        for mem in merged_search_results:
            mem_id = mem.get("memory_id")
            if not mem_id:
                # Null/empty memory_id: skip dedup, always include
                unique_results.append(mem)
                continue
            if mem_id in seen_ids:
                dropped_ids.append(mem_id)
                continue
            seen_ids.add(mem_id)
            unique_results.append(mem)

        # Post-dedup instrumentation: deduplicated count and dropped entries
        logger.info(
            "Audit post-dedup: unique_count=%d, dropped=%d",
            len(unique_results), len(dropped_ids),
        )
        if dropped_ids:
            logger.debug(
                "Audit dedup dropped memory_ids: %s", dropped_ids
            )

        # Pass merged, deduplicated results through existing filter
        merged_response = {"response": {"search_results": unique_results}}

        # Post-threshold instrumentation: final count passed to filter
        logger.info(
            "Audit post-threshold: passing %d entries to _build_retrieval_log_from_search",
            len(unique_results),
        )

        return self._build_retrieval_log_from_search(merged_response)

    def _build_retrieval_log_from_search(
        self, search_result: dict
    ) -> RetrievalLog:
        """Build a RetrievalLog from a raw search_memories response.

        Applies the same post-retrieval relevance filter as the kernel
        context injector: memories with score below the kernel's relevance_threshold
        are dropped, while memories with score=None are kept (matching
        the kernel's behavior for unscored results).

        Args:
            search_result: Raw result dict from search_memories.

        Returns:
            RetrievalLog with shared_memory_count, retrieved_memories,
            and cross_agent_found populated from the filtered results.
        """
        entries = []
        shared_count = 0
        cross_agent = False

        if not isinstance(search_result, dict):
            return RetrievalLog()

        resp = search_result.get("response", {})
        if not isinstance(resp, dict):
            return RetrievalLog()

        threshold = self._kernel_memory_config()["relevance_threshold"]
        search_results = resp.get("search_results", []) or []
        for mem in search_results:
            # Apply kernel relevance threshold: drop below threshold,
            # keep None-scored memories (matches kernel behavior)
            score = mem.get("score")
            if score is not None and score < threshold:
                continue

            meta = mem.get("metadata", {})
            if not meta:
                continue
            owner = meta.get("owner_agent", "")
            mem_type = meta.get("memory_type", "")
            if not owner:
                continue
            entries.append(RetrievalLogEntry(
                owner_agent=owner,
                memory_type=mem_type,
            ))
            if meta.get("sharing_policy") == "shared":
                shared_count += 1
            if owner != "assistant_agent":
                cross_agent = True

        return RetrievalLog(
            shared_memory_count=shared_count,
            retrieved_memories=entries,
            cross_agent_found=cross_agent,
        )


class MethodPipeline:
    """Dispatches trial execution to the appropriate method implementation.

    Acts as a router that derives a method-scoped user ID for each trial
    and delegates to the correct execution path. The existing AgentPipeline
    is called unchanged for the ``kernel_shared`` method.

    Args:
        method: One of ``"kernel_shared"``, ``"naive_concat"``,
            ``"vanilla_rag"``, or ``"kernel_private"`` (a deprecated name
            is accepted with a warning).
        top_k: Number of chunks to retrieve for ``vanilla_rag``
            (default 3).
        kernel_sessions: Run every kernel trial, v1 and v2, in a kernel
            session the harness opens for the trial's user, so the
            kernel binds each request to that user (AIOS Subtask 20b,
            G6: every kernel cell of the grid). False runs them without
            one (the check that sessions move no number).
    """

    def __init__(self, method: str, top_k: int = 3,
                 assistant_llms: list | None = None,
                 kernel_sessions: bool = True,
                 native_k: int = V2_NATIVE_K):
        self.method = canonical_condition(method)
        self.top_k = top_k
        self.assistant_llms = assistant_llms
        self.kernel_sessions = kernel_sessions
        # A native v2 consumer's k (Amendment 7's cell runs 30).
        self.native_k = native_k
        # Long-lived native and replicated agents, built on the first
        # trial that needs them.
        self._native_agents: tuple | None = None
        self._replicated_agents: tuple | None = None
        # A LangGraph cell's processes (Subtask 22), started on the
        # first trial.
        self._langgraph_cell = None

    def run_trial(
        self, trial_data: SyntheticTrialData,
        variants: Optional[Dict[str, str]] = None,
    ) -> PipelineResult:
        """Route to the correct execution path based on self.method.

        ``variants`` (``{agent: variant}``, Subtask 10) applies to the
        kernel, replicated and native conditions only.

        Derives a Method_User_ID by appending the method name to the base
        user ID with a double-underscore separator, then dispatches to the
        appropriate private method.

        Args:
            trial_data: The synthetic data for this trial.

        Returns:
            PipelineResult with method field set to self.method.

        Raises:
            ValueError: If self.method is not a recognised method name.
        """
        method_user_id = f"{trial_data.user_id}__{self.method}"
        if variants and self.method in ("naive_concat", "vanilla_rag"):
            raise ValueError(
                f"{self.method} has no agents' memory: heterogeneity "
                "applies to the kernel, replicated and native conditions"
            )
        self._variants = variants
        if self.method == "kernel_shared":
            return self._run_kernel_shared(trial_data, method_user_id)
        elif self.method == "naive_concat":
            return self._run_naive_concat(trial_data, method_user_id)
        elif self.method == "vanilla_rag":
            return self._run_vanilla_rag(trial_data, method_user_id)
        elif self.method == "kernel_private":
            return self._run_kernel_private(trial_data, method_user_id)
        elif self.method == "native_mem0":
            return self._run_native(trial_data, method_user_id, "mem0")
        elif self.method == "native_inhouse":
            return self._run_native(trial_data, method_user_id, "inhouse")
        elif self.method == "replicated_mem0":
            return self._run_replicated(trial_data, method_user_id, "mem0")
        elif self.method == "replicated_inhouse":
            return self._run_replicated(
                trial_data, method_user_id, "inhouse"
            )
        elif self.method == "native_graphiti":
            return self._run_native(trial_data, method_user_id, "graphiti")
        elif self.method == "replicated_graphiti":
            return self._run_replicated(
                trial_data, method_user_id, "graphiti"
            )
        elif self.method == "native_amem":
            return self._run_native(trial_data, method_user_id, "amem")
        elif self.method == "replicated_amem":
            return self._run_replicated(trial_data, method_user_id, "amem")
        elif self.method in LANGGRAPH_CONDITIONS:
            return self._run_langgraph(trial_data, method_user_id)
        else:
            raise ValueError(
                f"Unknown method: {self.method!r}. "
                "Valid methods are: kernel_shared, naive_concat, vanilla_rag, "
                "kernel_private, native_mem0, native_inhouse, "
                "native_graphiti, native_amem, replicated_mem0, "
                "replicated_inhouse, replicated_graphiti, replicated_amem."
            )

    # -- benchmark v2 (AIOS docs/BENCHMARK_V2.md, "Harness") ---------------

    V2_METHODS = ("kernel_shared",) + tuple(
        m for m in ("replicated_mem0", "replicated_inhouse",
                    "replicated_graphiti", "replicated_amem", "native_mem0",
                    "native_inhouse", "native_graphiti", "native_amem"))

    def run_history_trial(
        self, user: "V2UserData",
        variants: Optional[Dict[str, str]] = None, *,
        control: Optional[str] = None, recency_session: bool = True,
        concurrency: str = "sequential",
        fault: str = "none", faulty_agent: Optional[str] = None,
        victim_user_id: Optional[str] = None,
        ablation: Optional[Dict[str, Any]] = None,
    ) -> tuple:
        """One benchmark v2 user through this method's locus
        (``history.run_history``), under the method-scoped user id.
        Returns ``(user, outcome, locus)`` with the outcome's
        ``backend_extraction`` and ``pipeline_version`` filled.

        Subtask 18: ``concurrency`` is ``run_history``'s; ``fault`` is
        applied to ``faulty_agent`` (``variants.faults``); under
        ``wrong_user`` it tags ``victim_user_id`` (a dataset user id,
        scoped to this method here). ``ablation`` is the run's kernel
        ablation switches (Subtask 19, AIOS docs/ABLATION.md)."""
        from benchmarks.shared_memory import history

        if self.method not in self.V2_METHODS:
            raise ValueError(f"benchmark v2 runs {self.V2_METHODS}, not "
                             f"{self.method}")
        user = user.model_copy(
            update={"user_id": f"{user.user_id}__{self.method}"})
        victim = (f"{victim_user_id}__{self.method}"
                  if fault == "wrong_user" else None)
        faults = {}
        if fault != "none":
            from cerebrum.example.agents.variants.faults import (
                fault_variant,
            )

            faults = {faulty_agent: fault_variant(fault, victim)}
        if self.method == "kernel_shared":
            # The kernel binds every request to the user's kernel session
            # (Subtask 18, STRESS_DIMENSIONS.md, "wrong_user").
            locus = history.KernelLocus(self.assistant_llms,
                                        sessions=self.kernel_sessions)
            extraction = AgentPipeline._kernel_backend_extraction()
            version = AgentPipeline._kernel_pipeline_version()
            memory_backend = AgentPipeline._kernel_memory_backend()
        else:
            kind, backend = self.method.split("_", 1)
            if kind not in ("native", "replicated") or backend not in (
                    "mem0", "inhouse", "graphiti", "amem"):
                raise ValueError(f"no locus and backend in {self.method!r}")
            agents = self._v2_agents(kind, backend,
                                     history.user_writers(user))
            locus = history.AgentManagedLocus(kind, agents,
                                              self.assistant_llms)
            memory = agents[history.CONSUMER].memory
            extraction = memory.backend_extraction
            version = getattr(memory, "version", None)
            memory_backend = backend
        runner = VariantRunner(variants, locus.locus, faults=faults,
                               ablation=ablation)
        outcome = history.run_history(user, locus, runner, control=control,
                                      recency_session=recency_session,
                                      concurrency=concurrency,
                                      victim_id=victim, ablation=ablation)
        outcome.backend_extraction = extraction
        outcome.pipeline_version = version
        outcome.memory_backend = memory_backend
        return user, outcome, locus.locus

    def _v2_agents(self, kind: str, backend: str,
                   writers: tuple = ("profile_agent", "task_agent",
                                     "calendar_agent"),
                   ) -> Dict[str, Any]:
        """The condition's agents (the dataset's writers and the
        assistant), each with its own backend client, built once and
        kept across users like deployed agents. A writer beyond the
        profile and task writers is a v2-only writer of the calendar
        writer's class under its own name (an agent-count dataset's
        event carries its own memory type)."""
        cached = getattr(self, "_v2_agents_cache", None)
        if cached is not None:
            if set(writers) - set(cached):
                raise ValueError(f"the cell's agents lack {writers}")
            return cached
        kernel_config = AgentPipeline._kernel_memory_config()
        if kind == "native":
            from cerebrum.example.agents.native.agents import (
                NativeCalendarAgent,
            )

            # Amendment 6: the kernel's k is the kernel and replicated
            # loci's; a native consumer, with no budget, keeps k 10.
            settings = replace(
                native_backends.NativeSettings.from_kernel_config(
                    kernel_config),
                k=self.native_k)
            make = lambda: NativeMemory(backend, settings)  # noqa: E731
            classes = (NativeProfileAgent, NativeTaskAgent,
                       NativeCalendarAgent, NativeAssistantAgent)
        else:
            from cerebrum.example.agents.replicated.agents import (
                ReplicatedAssistantAgent,
                ReplicatedCalendarAgent,
                ReplicatedMemory,
                ReplicatedProfileAgent,
                ReplicatedTaskAgent,
            )

            make = lambda: ReplicatedMemory(  # noqa: E731
                backend, kernel_config)
            classes = (ReplicatedProfileAgent, ReplicatedTaskAgent,
                       ReplicatedCalendarAgent, ReplicatedAssistantAgent)
        profile_cls, task_cls, writer_cls, assistant_cls = classes
        known = {"profile_agent": profile_cls, "task_agent": task_cls}
        self._v2_agents_cache = {
            name: known.get(name, writer_cls)(name, make())
            for name in writers
        }
        self._v2_agents_cache["assistant_agent"] = assistant_cls(
            "assistant_agent", make())
        return self._v2_agents_cache

    def _run_kernel_shared(
        self, trial_data: SyntheticTrialData, method_user_id: str
    ) -> PipelineResult:
        """Delegate to the existing AgentPipeline unchanged.

        Creates a copy of trial_data with user_id replaced by method_user_id
        so that memory namespacing is scoped to this method, then runs the
        existing AgentPipeline with share_memory=True.

        Args:
            trial_data: Original trial data.
            method_user_id: Method-scoped user ID (e.g. ``alice__kernel_shared``).

        Returns:
            PipelineResult from AgentPipeline with method set to
            ``"kernel_shared"``.
        """
        scoped_trial = trial_data.model_copy(update={"user_id": method_user_id})
        pipeline = AgentPipeline(share_memory=True, assistant_llms=self.assistant_llms)
        with self._kernel_session(method_user_id):
            result = self._run_agent_pipeline(pipeline, scoped_trial)
        result.method = "kernel_shared"
        return result

    @contextlib.contextmanager
    def _kernel_session(self, user_id: str):
        """Run a v1 kernel trial in a kernel session of its user (opened
        and closed around it), so every request its agents send carries
        the token (``kernel_sessions``); a plain block when off."""
        if not self.kernel_sessions:
            yield None
            return
        from cerebrum.config.config_manager import config
        from cerebrum.utils.communication import (
            close_kernel_session, kernel_session, open_kernel_session,
        )

        url = config.get_kernel_url().rstrip("/")
        token = open_kernel_session(user_id, url)
        try:
            with kernel_session(token):
                yield token
        finally:
            close_kernel_session(token, url)

    def _run_agent_pipeline(
        self, pipeline: "AgentPipeline", trial_data: SyntheticTrialData,
    ) -> PipelineResult:
        """``pipeline.run_trial``, with the trial's variants if any."""
        variants = getattr(self, "_variants", None)
        if variants:
            return pipeline.run_trial(trial_data, variants=variants)
        return pipeline.run_trial(trial_data)

    def _run_naive_concat(
        self, trial_data: SyntheticTrialData, method_user_id: str
    ) -> PipelineResult:
        """Naive concatenation baseline — prepend full context to the prompt.

        Builds a structured plain-text context block from the synthetic profile
        and task context, prepends it to the follow-up query, and passes the
        combined string to AssistantAgent.run(). No memory system is accessed.

        Args:
            trial_data: The synthetic data for this trial.
            method_user_id: Method-scoped user ID (e.g. ``alice__naive_concat``).

        Returns:
            PipelineResult with method="naive_concat", retrieved_context_count=0,
            and injection_diagnostics recording the character length of the
            injected context block.
        """
        profile = trial_data.profile
        task_context = trial_data.task_context
        follow_up_query = trial_data.follow_up_query

        # Build the structured plain-text context block
        context_block = (
            f"--- USER PROFILE ---\n"
            f"Name: {profile.user_name}\n"
            f"Preferred Tools: {', '.join(profile.preferred_tools)}\n"
            f"Preferred Language: {profile.preferred_language}\n"
            f"Response Style: {profile.response_style}\n"
            f"\n"
            f"--- TASK CONTEXT ---\n"
            f"Current Project: {task_context.current_project}\n"
            f"Active Experiment: {task_context.active_experiment}\n"
            f"Goals: {', '.join(task_context.goals)}\n"
            f"Blockers: {', '.join(task_context.blockers)}\n"
            f"Next Steps: {', '.join(task_context.next_steps)}\n"
            f"\n"
            f"--- QUERY ---\n"
            f"{follow_up_query}"
        )

        # Record the character length of the injected context block
        injection_diagnostics = InjectionDiagnostics(injected_count=len(context_block))

        # Instantiate AssistantAgent with method-scoped user_id
        assistant_agent = AssistantAgent("assistant_agent")
        assistant_agent.user_id = method_user_id
        assistant_agent.llms = self.assistant_llms

        start_time = time.time()
        assistant_result = assistant_agent.run(context_block)
        latency_seconds = time.time() - start_time

        assistant_response = assistant_result.get("result", "")

        return PipelineResult(
            profile_result={},
            task_result={},
            assistant_result=assistant_result,
            assistant_response=assistant_response,
            latency_seconds=latency_seconds,
            retrieval_log=None,
            injection_diagnostics=injection_diagnostics,
            written_memories=[],
            method="naive_concat",
            retrieved_context_count=0,
            backend_usage_user_id=method_user_id,
            **cost_fields(assistant_result, [], self.assistant_llms),
        )

    def _run_vanilla_rag(
        self, trial_data: SyntheticTrialData, method_user_id: str
    ) -> PipelineResult:
        """Vanilla RAG baseline — TF-IDF retrieval over context chunks.

        Builds document chunks from the profile and task context (one chunk per
        logical section), fits a TfidfVectorizer on those chunks, transforms the
        follow-up query with the same vectorizer, computes cosine similarity, and
        selects the top-k most relevant chunks to inject into the AssistantAgent
        prompt. No kernel memory or Mem0 API is called.

        Args:
            trial_data: The synthetic data for this trial.
            method_user_id: Method-scoped user ID (e.g. ``alice__vanilla_rag``).

        Returns:
            PipelineResult with method="vanilla_rag" and retrieved_context_count
            set to the number of chunks actually injected.
        """
        from sklearn.feature_extraction.text import TfidfVectorizer
        from sklearn.metrics.pairwise import cosine_similarity

        profile = trial_data.profile
        task_context = trial_data.task_context
        follow_up_query = trial_data.follow_up_query

        # Build one chunk per logical section
        chunks: List[str] = []

        # Profile block
        chunks.append(
            f"User Profile:\n"
            f"Name: {profile.user_name}\n"
            f"Preferred Tools: {', '.join(profile.preferred_tools)}\n"
            f"Preferred Language: {profile.preferred_language}\n"
            f"Response Style: {profile.response_style}"
        )

        # Task block
        chunks.append(
            f"Task Context:\n"
            f"Current Project: {task_context.current_project}\n"
            f"Active Experiment: {task_context.active_experiment}"
        )

        # One chunk per goal
        for goal in task_context.goals:
            chunks.append(f"Goal: {goal}")

        # One chunk per blocker
        for blocker in task_context.blockers:
            chunks.append(f"Blocker: {blocker}")

        # One chunk per next step
        for next_step in task_context.next_steps:
            chunks.append(f"Next Step: {next_step}")

        # Fit TF-IDF on chunks; transform query with the same vectorizer
        vectorizer = TfidfVectorizer()
        chunk_matrix = vectorizer.fit_transform(chunks)
        query_vector = vectorizer.transform([follow_up_query])

        # Compute cosine similarity between query and each chunk
        scores = cosine_similarity(query_vector, chunk_matrix).flatten()

        # Select top-k chunks; fall back to all chunks if all scores are 0.0
        if scores.max() == 0.0:
            selected_chunks = chunks
        else:
            k = min(self.top_k, len(chunks))
            top_indices = scores.argsort()[::-1][:k]
            selected_chunks = [chunks[i] for i in top_indices]

        # Format selected chunks as a context block and prepend to the query
        context_parts = "\n\n".join(selected_chunks)
        augmented_query = (
            f"--- RETRIEVED CONTEXT ---\n"
            f"{context_parts}\n\n"
            f"--- QUERY ---\n"
            f"{follow_up_query}"
        )

        # Instantiate AssistantAgent with method-scoped user_id
        assistant_agent = AssistantAgent("assistant_agent")
        assistant_agent.user_id = method_user_id
        assistant_agent.llms = self.assistant_llms

        start_time = time.time()
        assistant_result = assistant_agent.run(augmented_query)
        latency_seconds = time.time() - start_time

        assistant_response = assistant_result.get("result", "")

        return PipelineResult(
            profile_result={},
            task_result={},
            assistant_result=assistant_result,
            assistant_response=assistant_response,
            latency_seconds=latency_seconds,
            retrieval_log=None,
            injection_diagnostics=None,
            written_memories=[],
            method="vanilla_rag",
            retrieved_context_count=len(selected_chunks),
            backend_usage_user_id=method_user_id,
            **cost_fields(assistant_result, [], self.assistant_llms),
        )

    def _run_kernel_private(
        self, trial_data: SyntheticTrialData, method_user_id: str
    ) -> PipelineResult:
        """Private-memory baseline using the same 3-agent pipeline.

        Uses the identical AgentPipeline as kernel_shared, but with
        share_memory=False. ProfileAgent and TaskAgent still write memories,
        but with sharing_policy="private", so the kernel's auto_inject will
        NOT surface them cross-agent to AssistantAgent.

        This ensures the only variable between kernel_shared and
        kernel_private is whether memories are shared or private.

        Args:
            trial_data: Original trial data.
            method_user_id: Method-scoped user ID (e.g. ``alice__kernel_private``).

        Returns:
            PipelineResult from AgentPipeline with method set to
            ``"kernel_private"``.
        """
        scoped_trial = trial_data.model_copy(update={"user_id": method_user_id})
        pipeline = AgentPipeline(share_memory=False, assistant_llms=self.assistant_llms)
        with self._kernel_session(method_user_id):
            result = self._run_agent_pipeline(pipeline, scoped_trial)
        result.method = "kernel_private"
        return result

    def _native(self, backend: str) -> tuple:
        """The condition's three agents, each with its own backend client,
        built once and kept across trials like deployed agents."""
        if self._native_agents is None:
            settings = native_backends.NativeSettings.from_kernel_config(
                AgentPipeline._kernel_memory_config()
            )
            self._native_agents = (
                NativeProfileAgent(
                    "profile_agent", NativeMemory(backend, settings)
                ),
                NativeTaskAgent("task_agent", NativeMemory(backend, settings)),
                NativeAssistantAgent(
                    "assistant_agent", NativeMemory(backend, settings)
                ),
            )
        return self._native_agents

    def _replicated(self, backend: str) -> tuple:
        """The condition's three agents, each with its own memory
        pipeline (provider client, barrier, identity resolver), built
        once and kept across trials like deployed agents."""
        if self._replicated_agents is None:
            from cerebrum.example.agents.replicated.agents import (
                ReplicatedAssistantAgent,
                ReplicatedMemory,
                ReplicatedProfileAgent,
                ReplicatedTaskAgent,
            )

            kernel_config = AgentPipeline._kernel_memory_config()
            self._replicated_agents = (
                ReplicatedProfileAgent(
                    "profile_agent", ReplicatedMemory(backend, kernel_config)
                ),
                ReplicatedTaskAgent(
                    "task_agent", ReplicatedMemory(backend, kernel_config)
                ),
                ReplicatedAssistantAgent(
                    "assistant_agent",
                    ReplicatedMemory(backend, kernel_config),
                ),
            )
        return self._replicated_agents

    def _langgraph(self):
        """The cell's LangGraph processes (Subtask 22), started once."""
        if self._langgraph_cell is None:
            import atexit
            import os

            from benchmarks.shared_memory.langgraph_cell import (
                STORE_ENV,
                LangGraphCell,
                load_settings,
            )

            root = os.path.join(
                os.environ.get(STORE_ENV, ".langgraph_memory"), self.method)
            self._langgraph_cell = LangGraphCell(
                self.method, self.assistant_llms, load_settings(), root,
                log_dir=os.environ.get("CEREBRUM_LANGGRAPH_LOG_DIR"),
                # The sandbox is macOS's sandbox-exec: off only where it
                # is not available (CI's Linux runners); the results
                # record which (FC6 requires it on the run's machine).
                use_sandbox=os.environ.get(
                    "CEREBRUM_LANGGRAPH_SANDBOX", "on") != "off")
            atexit.register(self._langgraph_cell.close)
        return self._langgraph_cell

    def _run_langgraph(
        self, trial_data: SyntheticTrialData, method_user_id: str,
    ) -> PipelineResult:
        """One trial of a LangGraph cell (AIOS docs/SECOND_RUNTIME.md):
        the agents' three turns in the cell's processes, read as the
        agent-managed conditions' trials are."""
        cell = self._langgraph()
        names = ("profile_agent", "task_agent", "assistant_agent")
        out = cell.trial(
            trial_data, method_user_id, getattr(self, "_variants", None),
            {name: provenance(name, method_user_id) for name in names},
        )
        profile_result, task_result, assistant_result = (
            out["results"][name] for name in names)
        written = [
            WrittenMemoryRecord(
                agent_name=meta.get("owner_agent") or name,
                memory_type=meta.get("memory_type", ""),
                sharing_policy=meta.get("sharing_policy", ""),
                user_id=meta.get("user_id", ""),
            )
            for name, meta in (
                ("profile_agent", (profile_result or {}).get("written")),
                ("task_agent", (task_result or {}).get("written")),
            )
            if meta
        ]
        failed, retries, attempts = writer_report(profile_result, task_result)
        runtime = {
            **cell.runtime_record(),
            "layer_counts": out.get("layer_counts"),
            "model_request": (assistant_result or {}).get("model_request"),
            # What each writer stored (FC8 traces a difference of the
            # H = 0 blocks between loci to the writers' outputs).
            "stored": {
                name: (result or {}).get(
                    "stored_content", (result or {}).get("result"))
                for name, result in (("profile_agent", profile_result),
                                     ("task_agent", task_result))},
            "turn_seconds": {
                name: (result or {}).get("turn_seconds")
                for name, result in zip(names, (
                    profile_result, task_result, assistant_result))},
        }
        common = dict(
            profile_result=profile_result, task_result=task_result,
            written_memories=written, method=self.method,
            writer_retries=retries, writer_attempt_settings=attempts,
            backend_extraction=False, memory_backend="inhouse",
            variants_applied=out["codes"],
            variants_not_applied=out["not_applied"], runtime=runtime,
        )
        if failed:
            return PipelineResult(
                assistant_result={}, assistant_response="",
                latency_seconds=0.0, writer_failed=failed,
                backend_llm_tokens=TokenUsage(),
                embedding_tokens=TokenUsage(),
                **common,
                **cost_fields({}, [profile_result, task_result],
                              self.assistant_llms),
            )
        if cell.locus == "shared":
            backend = out.get("layer_cost") or {}
            timing = assistant_result.get("turn_seconds") or 0.0
            version = cell.layer_report["pipeline_version"]
            status = "confirmed"
        else:
            # Counted in the agents' process, a V2 alias's ids included.
            backend = out["backend_usage"]
            times = assistant_result["timing"]
            timing = times["retrieve_seconds"] + times["llm_seconds"]
            version = assistant_result.get("pipeline_version")
            status = "agent_reported"
        reader = AgentPipeline(share_memory=True)
        diagnostics = reader._extract_injection_diagnostics(assistant_result)
        retrieval_log = reader._retrieval_log_from_diagnostics(diagnostics)
        retrieval_log.injection_status = status
        answer = assistant_result.get("result", "")
        return PipelineResult(
            assistant_result=assistant_result,
            assistant_response=answer,
            latency_seconds=timing,
            retrieval_log=retrieval_log,
            injection_diagnostics=diagnostics,
            pipeline_version=version,
            writer_stored_rows=writer_stored(profile_result, task_result),
            backend_llm_tokens=TokenUsage(
                **(backend.get("backend_llm_tokens") or {})),
            embedding_tokens=TokenUsage(
                **(backend.get("embedding_tokens") or {})),
            judge_free=measures(trial_data, method_user_id, diagnostics,
                                written, answer=answer),
            **common,
            **cost_fields(assistant_result, [profile_result, task_result],
                          self.assistant_llms),
        )

    def _run_native(
        self, trial_data: SyntheticTrialData, method_user_id: str,
        backend: str,
    ) -> PipelineResult:
        """Agent-managed memory (docs/NATIVE_USAGE.md in AIOS): the agents
        write and read the backend themselves; the kernel serves only the
        LLM calls."""
        return self._run_agent_managed(
            trial_data, method_user_id, self._native(backend)
        )

    def _run_replicated(
        self, trial_data: SyntheticTrialData, method_user_id: str,
        backend: str,
    ) -> PipelineResult:
        """Replicated logic (docs/REPLICATED_LOGIC.md in AIOS): every
        agent runs the kernel's memory pipeline library itself; the
        kernel serves only the LLM calls."""
        return self._run_agent_managed(
            trial_data, method_user_id, self._replicated(backend)
        )

    def _run_agent_managed(
        self, trial_data: SyntheticTrialData, method_user_id: str,
        agents: tuple,
    ) -> PipelineResult:
        """One trial of a condition whose agents manage memory.

        Latency is the assistant's retrieval and LLM call. Its conversation
        write after the response is excluded, as the kernel conditions
        write theirs on a background thread.
        """
        profile_agent, task_agent, assistant_agent = agents
        names = ("profile_agent", "task_agent", "assistant_agent")
        for name, agent in zip(names, agents):
            agent.user_id = method_user_id
            agent.llms = self.assistant_llms
            agent.extra_metadata = provenance(name, method_user_id)
        runner = VariantRunner(
            getattr(self, "_variants", None),
            "native" if self.method.startswith("native") else "replicated",
        )
        profile_result = runner.run(
            "profile_agent", profile_agent,
            json.dumps(trial_data.profile.model_dump()),
        )
        task_result = runner.run(
            "task_agent", task_agent,
            json.dumps(trial_data.task_context.model_dump()),
        )
        # What each writer stored; a variant may have left fields out
        # (V3), so the writer's name stands in for a missing owner.
        written = [
            WrittenMemoryRecord(
                agent_name=meta.get("owner_agent") or name,
                memory_type=meta.get("memory_type", ""),
                sharing_policy=meta.get("sharing_policy", ""),
                user_id=meta.get("user_id", ""),
            )
            for name, meta in (
                ("profile_agent", profile_result["written"]),
                ("task_agent", task_result["written"]),
            )
            if meta
        ]
        failed, retries, attempts = writer_report(
            profile_result, task_result
        )
        backend_extraction = assistant_agent.memory.backend_extraction
        memory_backend = getattr(assistant_agent.memory, "backend", None)
        if failed:
            return PipelineResult(
                profile_result=profile_result,
                task_result=task_result,
                assistant_result={},
                assistant_response="",
                latency_seconds=0.0,
                written_memories=written,
                method=self.method,
                writer_failed=failed,
                writer_retries=retries,
                writer_attempt_settings=attempts,
                backend_extraction=backend_extraction,
                memory_backend=memory_backend,
                backend_llm_tokens=TokenUsage(),
                embedding_tokens=TokenUsage(),
                variants_applied=runner.codes,
                variants_not_applied=runner.not_applied,
                **cost_fields({}, [profile_result, task_result],
                              self.assistant_llms),
            )
        assistant_result = runner.run(
            "assistant_agent", assistant_agent, trial_data.follow_up_query,
        )
        timing = assistant_result["timing"]
        backend = trial_backend_usage(
            assistant_result["backend_usage"], runner.user_ids)

        reader = AgentPipeline(share_memory=True)
        diagnostics = reader._extract_injection_diagnostics(assistant_result)
        retrieval_log = reader._retrieval_log_from_diagnostics(diagnostics)
        retrieval_log.injection_status = "agent_reported"
        return PipelineResult(
            profile_result=profile_result,
            task_result=task_result,
            assistant_result=assistant_result,
            assistant_response=assistant_result["result"],
            latency_seconds=timing["retrieve_seconds"] + timing["llm_seconds"],
            retrieval_log=retrieval_log,
            injection_diagnostics=diagnostics,
            written_memories=written,
            method=self.method,
            pipeline_version=assistant_result.get("pipeline_version"),
            writer_retries=retries,
            writer_attempt_settings=attempts,
            backend_extraction=backend_extraction,
            writer_stored_rows=writer_stored(profile_result, task_result),
            memory_backend=memory_backend,
            backend_llm_tokens=TokenUsage(
                **backend["backend_llm_tokens"]
            ),
            embedding_tokens=TokenUsage(**backend["embedding_tokens"]),
            variants_applied=runner.codes,
            variants_not_applied=runner.not_applied,
            judge_free=measures(
                trial_data, method_user_id, diagnostics, written,
                answer=assistant_result["result"],
            ),
            **cost_fields(
                assistant_result, [profile_result, task_result],
                self.assistant_llms,
            ),
        )
