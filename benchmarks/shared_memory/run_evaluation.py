"""CLI entry point and orchestrator for the shared memory evaluation harness.

Runs a two-condition experiment comparing private-only memory (Phase 1)
against shared memory (Phase 2) across synthetic trials, collecting
profile-usage, task-usage, integration, memory-count, and latency metrics.

The kernel's ``memory.auto_inject`` is assumed to be enabled for both phases.
The only difference between phases is the ``share_memory`` flag on agents:
- Phase 1: agents write memories with sharing_policy="private" → kernel
  auto-inject finds nothing eligible to inject cross-agent.
- Phase 2: agents write memories with sharing_policy="shared" → kernel
  auto-inject retrieves and injects them into AssistantAgent's context.

Restart the kernel between phases to clear the memory store and prevent
rollover.

Usage::

    # Legacy --condition workflow (backward compatible)
    python benchmarks/shared_memory/run_evaluation.py --trials 10 --output results/ --condition phase1 --csv
    # restart kernel to clear memory
    python benchmarks/shared_memory/run_evaluation.py --trials 10 --output results/ --condition phase2 --csv

    # New --method workflow
    python benchmarks/shared_memory/run_evaluation.py --trials 10 --output results/ --method naive_concat
    python benchmarks/shared_memory/run_evaluation.py --trials 10 --output results/ --method all --csv
"""

import argparse
import logging
import os
import statistics
import sys
from datetime import datetime

import requests

# Ensure the project root is on sys.path when running as a script
_project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

from tqdm import tqdm

from benchmarks.shared_memory.models import (
    ConditionResults,
    ExperimentMetadata,
    ExperimentResults,
    JudgeScores,
    MemoryCounts,
    TrialResult,
)
from benchmarks.shared_memory.judge import HybridJudge
from benchmarks.shared_memory.pipeline import AgentPipeline, MethodPipeline
from benchmarks.shared_memory.results import (
    ResultsWriter,
    effective_memory_counts,
)
from benchmarks.shared_memory.reward_logging import (
    log_report_reward,
    log_report_reward_failure,
)
from benchmarks.shared_memory.synth import SyntheticDataGenerator
from cerebrum.config.config_manager import config

logger = logging.getLogger(__name__)

# All valid method names (excluding the meta-value "all").
# The three kernel_shared* tiers share an identical client-side call path
# (AgentPipeline with share_memory=True); they differ only in server-side
# kernel memory-gating config (adaptive vs. static thresholds).
_ALL_METHODS = [
    "kernel_shared",
    "kernel_shared_tuned",
    "kernel_shared_adaptive",
    "naive_concat",
    "vanilla_rag",
    "mem0_default",
]

# Methods whose correctness depends on the live kernel's memory-gating state,
# and which therefore require the GET /memory/gating_status pre-flight check.
# The other three methods (naive_concat, vanilla_rag, mem0_default) do NOT talk
# to AIOS memory-gating logic and are intentionally excluded — see
# docs/harness-aios-gating-dependency-scope.md.
_GATING_VERIFIED_METHODS = (
    "kernel_shared",
    "kernel_shared_tuned",
    "kernel_shared_adaptive",
    "kernel_shared_learner",
)

# Expected kernel gating state per tier, asserted by the pre-flight check.
# Each entry maps a gating_status field to its required boolean value. Fields
# not listed are not asserted (e.g. kernel_shared_adaptive does not constrain
# static_thresholds_enabled). See docs/harness-aios-gating-dependency-scope.md.
_GATING_EXPECTATIONS: dict[str, dict[str, bool]] = {
    "kernel_shared": {
        "adaptive_policy_enabled": False,
        "static_thresholds_enabled": False,
    },
    "kernel_shared_tuned": {
        "static_thresholds_enabled": True,
        "adaptive_policy_enabled": False,
    },
    "kernel_shared_adaptive": {
        "adaptive_policy_enabled": True,
    },
    # Subtask 16: the kernel's learner mode (gate_policy.mode learner;
    # thresholds from the batch loop). A string field, compared by
    # equality. Not part of ``--method all`` (its kernel config differs
    # from every other tier); full wiring is Subtask 22.
    "kernel_shared_learner": {
        "policy_mode": "learner",
        "adaptive_policy_enabled": False,
        "static_thresholds_enabled": False,
    },
}


def _parse_model_arg(model_str: str | None) -> list | None:
    """Parse a 'name:backend' model string into an llms list.

    Accepts formats:
    - ``"qwen2.5:7b:ollama"``  → ``[{"name": "qwen2.5:7b", "backend": "ollama"}]``
    - ``"gpt-4.5:openai"``     → ``[{"name": "gpt-4.5", "backend": "openai"}]``
    - ``None``                 → ``None`` (use kernel default)

    The last colon-separated token is treated as the backend; everything
    before it is the model name.
    """
    if model_str is None:
        return None
    parts = model_str.rsplit(":", 1)
    if len(parts) == 2:
        name, backend = parts
        return [{"name": name, "backend": backend}]
    # No backend specified — pass name only
    return [{"name": model_str}]


def _format_model_label(llms: list | None) -> str | None:
    """Render a parsed llms list back to a "name:backend" label for provenance.

    Inverse of ``_parse_model_arg`` for recording which model a run used:
    - ``[{"name": "gpt-4o", "backend": "azure"}]`` → ``"gpt-4o:azure"``
    - ``[{"name": "gpt-4o"}]``                     → ``"gpt-4o"`` (no backend)
    - ``None`` / empty                             → ``None`` (kernel default)

    Only the first entry is labeled (the harness passes a single-model list).
    """
    if not llms:
        return None
    first = llms[0]
    if not isinstance(first, dict):
        return None
    name = first.get("name")
    if not name:
        return None
    backend = first.get("backend")
    return f"{name}:{backend}" if backend else str(name)


def build_arg_parser() -> argparse.ArgumentParser:
    """Build and return the CLI argument parser.

    Extracted as a standalone function so it can be imported and tested
    independently of the ``main()`` entry point.

    Returns:
        Configured ArgumentParser instance.
    """
    parser = argparse.ArgumentParser(
        description="Shared Memory Evaluation Harness — measures whether "
        "shared memory improves personalization quality.",
    )
    parser.add_argument(
        "--trials",
        type=int,
        default=10,
        help=(
            "Number of trials per condition (default: 10). One-shot legacy "
            "mode: each trial is an independent single-interaction user. "
            "Ignored when --users is set (accumulating-session mode)."
        ),
    )
    parser.add_argument(
        "--users",
        type=int,
        default=None,
        help=(
            "Accumulating-session mode: number of simulated users (sessions) "
            "per condition. When set, the harness runs "
            "users x interactions-per-user interactions, each session sharing "
            "one stable user_id so memory accumulates. When unset, the "
            "one-shot --trials mode is used."
        ),
    )
    parser.add_argument(
        "--interactions-per-user",
        type=int,
        default=1,
        help=(
            "Accumulating-session mode: number of evolving interactions per "
            "session (default: 1). Fully parametric — any value >= 1 works; "
            "the evolving task-context generator makes no assumption about "
            "session length. Only used when --users is set."
        ),
    )
    parser.add_argument(
        "--output",
        type=str,
        default="results/",
        help="Output directory for result files (default: results/).",
    )
    parser.add_argument(
        "--csv",
        action="store_true",
        help="Also write a CSV file alongside the JSON results.",
    )
    parser.add_argument(
        "--condition",
        choices=["both", "phase1", "phase2"],
        default=None,
        help=(
            "Legacy condition flag. When specified, maps phase1 → kernel_shared "
            "with share_memory=False and phase2 → kernel_shared with "
            "share_memory=True. Use --method for the new workflow."
        ),
    )
    parser.add_argument(
        "--method",
        choices=[
            "kernel_shared",
            "kernel_shared_tuned",
            "kernel_shared_adaptive",
            "kernel_shared_learner",
            "naive_concat",
            "vanilla_rag",
            "mem0_default",
            "all",
        ],
        default="kernel_shared",
        help=(
            "Personalization method to evaluate (default: kernel_shared). "
            "Use 'all' to run all four methods on the same trial data."
        ),
    )
    parser.add_argument(
        "--kernel-url",
        type=str,
        default=None,
        help=(
            "AIOS kernel base URL (e.g. http://localhost:8001). "
            "Overrides the CEREBRUM_KERNEL_URL env var and config default."
        ),
    )
    parser.add_argument(
        "--assistant-model",
        type=str,
        default=None,
        help=(
            "LLM for the assistant and synthetic data generation, as "
            "'name:backend' (e.g. 'qwen2.5:7b:ollama' or 'gpt-4o-mini:openai'). "
            "Defaults to the kernel's currently selected model."
        ),
    )
    parser.add_argument(
        "--judge-model",
        type=str,
        default=None,
        help=(
            "LLM for the judge, as 'name:backend' "
            "(e.g. 'gpt-4.5:openai' or 'qwen2.5:7b:ollama'). "
            "Defaults to the same model as --assistant-model."
        ),
    )
    parser.add_argument(
        "--rubric-version",
        type=str,
        choices=["v1", "v2"],
        default="v1",
        help=(
            "Which scoring rubric the judge uses. Selects the prompt/parsing "
            "path and stamps every score's rubric_version so v1 and v2 runs "
            "never pool in aggregation, CSV output, or reward calculation. "
            "Inert until the v2 path lands (subtask 3); defaults to 'v1'."
        ),
    )
    parser.add_argument(
        "--run-id",
        type=str,
        default=None,
        help=(
            "Run-specific discriminator appended to user_id for namespace "
            "isolation. Prevents residual memories from prior runs from "
            "polluting current run results. When not specified, a random "
            "UUID suffix is generated automatically."
        ),
    )
    parser.add_argument(
        "--dataset",
        type=str,
        default=None,
        help=(
            "Path to a fixed benchmark dataset file "
            "(benchmarks/shared_memory/dataset.py). With a dataset, "
            "--users N --interactions-per-user M replay the first N users "
            "and M interactions of --split, and NO synthetic data is "
            "generated. Requires --users. Asking for more users or "
            "interactions than the split holds is an error."
        ),
    )
    parser.add_argument(
        "--split",
        type=str,
        default="dev",
        choices=["dev", "test"],
        help=(
            "Dataset split to replay (default: dev). All development, "
            "pilots and tuning use dev; test is for the final evaluation "
            "only. Only used with --dataset."
        ),
    )
    parser.add_argument(
        "--kernel-logs",
        type=str,
        default=None,
        help=(
            "Path to captured AIOS kernel stdout file. When provided, the "
            "orchestrator parses injection log lines and cross-references "
            "them with harness-side audit results for ground truth verification."
        ),
    )
    parser.add_argument(
        "--missing-facts",
        type=str,
        default="off",
        help=(
            "Enable the Subtask-11 missing-fact judge (a SEPARATE GPT-5.4 "
            "call; does not change the 3 scoring scores). One of: 'off' "
            "(default — existing runs unaffected), 'all' (judge every "
            "trial), or 'sample:<p>' (judge each trial with probability p, "
            "e.g. 'sample:0.3'). Missing facts are sent in report_reward's "
            "trial_metadata and land in the reward episode event's "
            "missing_facts field."
        ),
    )
    parser.add_argument(
        "--missing-facts-model",
        type=str,
        default=None,
        help=(
            "Model for the missing-fact judge (name:backend). Defaults to "
            "--judge-model. The spec runs this on gpt-5.4:azure while the "
            "assistant/scoring judge may be a local model."
        ),
    )
    return parser


class _NoGeneration:
    """Stands in for the synthetic-data generator on a ``--dataset`` run.

    A dataset run replays stored users; any attempt to generate data is
    a bug, so every generator method raises instead of calling a model.
    """

    def __init__(self, dataset_path: str):
        self._dataset_path = dataset_path

    def __getattr__(self, name: str):
        raise RuntimeError(
            f"synthetic data generation ({name}) was requested on a "
            f"--dataset run ({self._dataset_path}); a dataset run must "
            "not generate data"
        )


def _parse_missing_facts_mode(spec: str):
    """Parse the --missing-facts spec into (enabled, sample_rate).

    'off' -> (False, 0.0); 'all' -> (True, 1.0);
    'sample:<p>' -> (True, p) with 0 < p <= 1.
    """
    spec = (spec or "off").strip().lower()
    if spec == "off":
        return (False, 0.0)
    if spec == "all":
        return (True, 1.0)
    if spec.startswith("sample:"):
        try:
            p = float(spec.split(":", 1)[1])
        except (ValueError, IndexError):
            raise ValueError(f"invalid --missing-facts sample spec: {spec!r}")
        if not (0.0 < p <= 1.0):
            raise ValueError(
                f"--missing-facts sample probability must be in (0,1]; "
                f"got {p}")
        return (True, p)
    raise ValueError(
        f"--missing-facts must be off|all|sample:<p>; got {spec!r}")


class EvaluationOrchestrator:
    """Orchestrates the shared memory evaluation experiment.

    Args:
        trials: Number of trials to run per condition.
        output_dir: Directory path for writing result files.
        write_csv: If True, also write a CSV file alongside JSON.
        condition: Legacy condition flag — "both", "phase1", "phase2", or None.
            When set, the orchestrator uses the legacy AgentPipeline path for
            backward compatibility.
        method: Method to evaluate — one of "kernel_shared", "naive_concat",
            "vanilla_rag", "mem0_default", or "all". Ignored when ``condition``
            is set.
    """

    def __init__(
        self,
        trials: int,
        output_dir: str,
        write_csv: bool,
        condition: str,
        method: str = "kernel_shared",
        assistant_llms: list | None = None,
        judge_llms: list | None = None,
        kernel_url: str | None = None,
        run_id: str | None = None,
        kernel_logs_path: str | None = None,
        rubric_version: str = "v1",
        users: int | None = None,
        interactions_per_user: int = 1,
        missing_facts: str = "off",
        missing_facts_llms: list | None = None,
        dataset: str | None = None,
        split: str = "dev",
    ):
        self.trials = trials
        self.output_dir = output_dir
        self.write_csv = write_csv
        self.condition = condition
        self.method = method
        # Accumulating-session mode: when users is not None, run
        # users x interactions_per_user interactions grouped into sessions
        # (each session shares one stable user_id). When None, one-shot
        # --trials mode (interactions_per_user is ignored).
        self.users = users
        self.interactions_per_user = interactions_per_user
        self.assistant_llms = assistant_llms  # passed to AssistantAgent and SyntheticDataGenerator
        self.judge_llms = judge_llms or assistant_llms  # falls back to assistant model if not set
        self.rubric_version = rubric_version  # selects judge prompt/parsing path (inert until subtask 3)
        self.run_id = run_id  # None → SyntheticDataGenerator auto-generates UUID

        # Resolve kernel URL: CLI arg > config default
        resolved_url = kernel_url or config.get_kernel_url()
        self.kernel_url = resolved_url

        self.generator = SyntheticDataGenerator(llms=self.assistant_llms, run_id=self.run_id)
        self.generator.kernel_url = resolved_url

        # Fixed dataset (--dataset): the run replays stored users instead
        # of generating them. The sessions are built here, so a request
        # that does not fit the split fails before anything runs, and the
        # generator is replaced by a guard: no generation call can be
        # made by accident.
        self.dataset_metadata: dict | None = None
        self._dataset_sessions: list | None = None
        if dataset is not None:
            from benchmarks.shared_memory.dataset import BenchmarkDataset
            if self.users is None:
                raise ValueError(
                    "--dataset requires --users (accumulating-session mode)."
                )
            if condition is not None or method == "all":
                raise ValueError(
                    "--dataset is supported with a single --method only."
                )
            loaded = BenchmarkDataset.load(dataset)
            # User ids stay run-scoped; generate a discriminator when
            # the caller gave none, exactly as the generator did.
            self.run_id = self.run_id or self.generator.run_id
            self._dataset_sessions = loaded.sessions(
                split, self.users, self.interactions_per_user, self.run_id
            )
            self.dataset_metadata = loaded.metadata(
                split, self.users, self.interactions_per_user
            )
            self.generator = _NoGeneration(dataset)

        self.judge = HybridJudge(llms=self.judge_llms, rubric_version=self.rubric_version)
        self.judge.llm_judge.kernel_url = resolved_url

        # Missing-fact judge (Subtask 11) — a SEPARATE call, off by default.
        self.missing_facts_enabled, self.missing_facts_rate = (
            _parse_missing_facts_mode(missing_facts)
        )
        self.missing_fact_judge = None
        if self.missing_facts_enabled:
            from benchmarks.shared_memory.judge import MissingFactJudge
            # The missing-fact judge can use a DIFFERENT model from the
            # 3-score judge (the spec runs it on GPT-5.4 while the
            # assistant/scoring may be qwen). Falls back to judge_llms.
            self.missing_fact_judge = MissingFactJudge(
                kernel_url=resolved_url,
                llms=(missing_facts_llms or self.judge_llms))
        # Deterministic per-run RNG for sampling + decoy selection.
        import random as _random
        self._mf_rng = _random.Random(
            f"missing_facts:{self.run_id}" if self.run_id else 1234
        )
        # Decoy-source cache: first-seen trial_data per distinct user_id, so
        # a trial can draw decoys from a DIFFERENT user deterministically.
        self._decoy_pool: dict = {}
        # Ordinal of the missing-fact-judged trial within this run; keys
        # the per-trial pick from the synthetic decoy persona pool.
        self._mf_trial_seq = 0

        self.writer = ResultsWriter(output_dir=output_dir, write_csv=write_csv)

        # Kernel log cross-reference: deferred to after trials complete.
        # The log file is written by the kernel DURING the run, so we parse
        # it after all trials finish and retroactively update injection_status.
        self.kernel_logs_path = kernel_logs_path
        self.kernel_log_counts: dict[str, int] | None = None

    def _cross_reference_kernel_logs(self, trials: list[TrialResult]) -> None:
        """Parse kernel logs after trials complete and update injection_status.

        The kernel appends injection lines to the log file DURING the run,
        so this must be called AFTER all trials finish. It retroactively
        updates each trial's retrieval_log.injection_status based on the
        kernel's ground truth.
        """
        if not self.kernel_logs_path:
            return

        from benchmarks.shared_memory.kernel_log_parser import parse_injection_lines
        try:
            self.kernel_log_counts = parse_injection_lines(self.kernel_logs_path)
            logger.info(
                "Post-run kernel log cross-reference: %d user_ids with injection data from %s",
                len(self.kernel_log_counts), self.kernel_logs_path,
            )
        except (FileNotFoundError, OSError) as e:
            logger.warning(
                "Failed to load kernel logs from %s: %s. "
                "Skipping post-run cross-reference.",
                self.kernel_logs_path, e,
            )
            return

        for trial in trials:
            if trial.failed or not trial.retrieval_log:
                continue
            # Look up user_id from the trial's synthetic data
            user_id = getattr(trial, "_user_id", None)
            if not user_id and trial.synthetic_profile:
                # Reconstruct from profile — but we don't have run_id here.
                # Use retrieval_log metadata or fall back to scanning all keys.
                pass
            # Try matching by checking all kernel log user_ids against trial index
            # The most reliable approach: check if any kernel log user_id
            # is a substring match for this trial's profile name.
            profile_name = ""
            if trial.synthetic_profile:
                profile_name = trial.synthetic_profile.user_name.lower().replace(" ", "_")

            kernel_count = 0
            for uid, count in self.kernel_log_counts.items():
                if profile_name and profile_name in uid:
                    kernel_count = count
                    break

            audit_count = trial.retrieval_log.shared_memory_count
            if kernel_count > 0 and audit_count == 0:
                logger.info(
                    "Trial %d: Kernel log confirms %d injections for '%s' "
                    "but audit returned 0. Updating injection_status.",
                    trial.trial_index, kernel_count, profile_name,
                )
                trial.retrieval_log.injection_status = "kernel_confirmed_audit_missed"
            elif kernel_count > 0 and audit_count > 0:
                logger.info(
                    "Trial %d: Kernel log (%d) and audit (%d) agree for '%s'.",
                    trial.trial_index, kernel_count, audit_count, profile_name,
                )

    def _pool_decoy_source(self, trial_seq):
        """A synthetic DIFFERENT-user trial to source decoy facts from
        when the run has only one real user (so the decoy-reliability
        control still works at 1 user x N interactions). Picked per trial
        from the fixed persona pool in ``facts.py`` — deterministic for a
        given (run_id, trial ordinal), and varied across a run's trials
        so the same decoys are not re-judged every interaction."""
        from benchmarks.shared_memory.facts import decoy_persona
        return decoy_persona(self.run_id or "x", trial_seq)

    def _write_missing_fact_audit(self, trial_data, response, facts, verdicts):
        """Append a per-fact judge-verdict audit row (Subtask 11 live
        validation): decoy false-relevance + sampled judgments. One JSONL
        line per trial under ``<output_dir>/missing_fact_audit.jsonl``.
        Best-effort; never raises into the trial loop."""
        try:
            import os as _os
            import json as _json
            _os.makedirs(self.output_dir, exist_ok=True)
            path = _os.path.join(self.output_dir, "missing_fact_audit.jsonl")
            rows = []
            for f in facts:
                v = verdicts.get(f.fact_id)
                if v is None:
                    continue
                rows.append({
                    "fact_id": f.fact_id, "text": f.text,
                    "category": f.category, "is_decoy": f.is_decoy,
                    "value": f.value,
                    "source_category": f.source_category,
                    "relevant": v["relevant"], "reflected": v["reflected"],
                    # The judge's one-line reason lives ONLY here (audit),
                    # never in the missing-facts payload sent to the kernel.
                    "reason": v.get("reason", ""),
                })
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(_json.dumps({
                    "run_id": self.run_id,
                    "user_id": getattr(trial_data, "user_id", ""),
                    "query": trial_data.follow_up_query,
                    "response": response,
                    "facts": rows,
                }) + "\n")
        except Exception as e:
            logger.warning("missing-fact audit write failed: %s", e)

    def _compute_missing_facts_payload(self, trial_data, response):
        """Run the SEPARATE missing-fact judge for this trial (Subtask 11).

        Returns a list of ``{fact_id, text, category, value}`` dicts for the
        relevant-but-absent REAL facts, plus a ``_decoy_audit`` sidecar is
        NOT returned (decoys never leave as misses). Returns ``[]`` when
        the judge is off, not sampled-in this trial, or found no misses.
        Never raises into the trial loop.
        """
        if not self.missing_facts_enabled or self.missing_fact_judge is None:
            return []
        # Sampling: judge each trial with probability missing_facts_rate.
        if self.missing_facts_rate < 1.0:
            if self._mf_rng.random() > self.missing_facts_rate:
                return []
        try:
            from benchmarks.shared_memory.facts import (
                build_fact_inventory, build_real_facts,
            )
            from benchmarks.shared_memory.judge import compute_missing_facts

            uid = getattr(trial_data, "user_id", "") or getattr(
                trial_data, "session_id", "")
            # Register this user's data as a decoy source for OTHER users,
            # and pick an already-seen DIFFERENT user as this trial's decoy
            # source (deterministic: first different key in insertion order).
            decoy_source = None
            for k, v in self._decoy_pool.items():
                if k != uid:
                    decoy_source = v
                    break
            self._decoy_pool.setdefault(uid, trial_data)
            trial_seq = self._mf_trial_seq
            self._mf_trial_seq += 1
            # With a single-user run there is no OTHER already-seen user to
            # draw decoys from, so take a synthetic different-user source
            # from the fixed persona pool, picked deterministically PER
            # TRIAL. This guarantees the decoy-reliability control works
            # even at 1 user x N interactions (the spec's live-validation
            # shape) without repeating one persona's decoys every trial.
            if decoy_source is None:
                decoy_source = self._pool_decoy_source(trial_seq)

            facts = build_fact_inventory(
                trial_data, decoy_source=decoy_source,
                decoy_seed=f"{self.run_id or 'x'}|{trial_seq}")
            # Shuffle so decoys are not positionally distinguishable; keep it
            # deterministic via the per-run RNG.
            facts = list(facts)
            self._mf_rng.shuffle(facts)
            # Get the raw per-fact verdicts ONCE so we can both derive the
            # missing reals AND write a reliability/sample audit (decoy
            # false-relevance + sampled judgments with reasoning).
            verdicts = self.missing_fact_judge.evaluate(
                trial_data.follow_up_query, response, facts)
            self._write_missing_fact_audit(trial_data, response, facts, verdicts)
            missing = []
            for f in facts:
                v = verdicts.get(f.fact_id)
                if v is None:
                    continue
                if v["relevant"] and not v["reflected"] and not f.is_decoy:
                    missing.append(f)
            return [
                {"fact_id": f.fact_id, "text": f.text,
                 "category": f.category, "value": f.value}
                for f in missing
            ]
        except Exception as e:  # never crash the trial loop
            logger.warning("Missing-fact computation failed: %s", e)
            return []

    def run_single_trial(
        self,
        trial_index: int,
        condition: str,
        pipeline: AgentPipeline,
        method: str = "",
        trial_data=None,
    ) -> TrialResult:
        """Execute one trial with log-and-continue error handling.

        Args:
            trial_index: Zero-based trial index.
            condition: Condition label for the trial result (e.g. "phase1",
                "kernel_shared", "naive_concat").
            pipeline: The AgentPipeline (or MethodPipeline) to run.
            method: Method name to record on the TrialResult. When empty,
                the condition string is used as the method label.
            trial_data: Pre-generated SyntheticTrialData to reuse. When None,
                the orchestrator generates fresh data for this trial.

        Returns:
            TrialResult with all fields populated.
        """
        effective_method = method if method else condition

        # Step 1: Generate (or reuse) synthetic data
        if trial_data is None:
            try:
                trial_data = self.generator.generate_trial_data(trial_index)
            except Exception as e:
                logger.error("Trial %d: synthetic data generation failed: %s", trial_index, e)
                return TrialResult(
                    trial_index=trial_index,
                    condition=condition,
                    method=effective_method,
                    rubric_version=self.rubric_version,
                    failed=True,
                    error_message=str(e),
                )

        # Step 2: Run agent pipeline. Thread the run-global trial_index
        # (the SAME value later sent to report_reward as trial_id) so the
        # kernel's retrieve gate can key its decisions to this trial.
        try:
            pipeline_result = pipeline.run_trial(
                trial_data, trial_id=str(trial_index),
                run_id=self.run_id,
            )
        except Exception as e:
            logger.error("Trial %d: agent pipeline failed: %s", trial_index, e)
            return TrialResult(
                trial_index=trial_index,
                condition=condition,
                method=effective_method,
                session_id=getattr(trial_data, "session_id", ""),
                interaction_index=getattr(trial_data, "interaction_index", 0),
                rubric_version=self.rubric_version,
                failed=True,
                error_message=str(e),
                synthetic_profile=trial_data.profile,
                synthetic_task_context=trial_data.task_context,
                follow_up_query=trial_data.follow_up_query,
            )

        # Extract retrieval log from pipeline result
        retrieval_log = pipeline_result.retrieval_log

        # Phase 1 isolation verification
        if condition == "phase1" and retrieval_log:
            if not retrieval_log.cross_agent_found:
                logger.info("Trial %d: Phase 1 isolation verified — zero cross-agent memories.", trial_index)
            else:
                entries = [(e.owner_agent, e.memory_type) for e in retrieval_log.retrieved_memories]
                logger.warning(
                    "Trial %d: Cross-agent memory leakage detected! count=%d entries=%s",
                    trial_index, len([e for e in retrieval_log.retrieved_memories if e.owner_agent != "assistant_agent"]), entries,
                )

        # Phase 2 retrieval audit
        if condition == "phase2" and retrieval_log:
            entries = [(e.owner_agent, e.memory_type) for e in retrieval_log.retrieved_memories]
            logger.info(
                "Trial %d: Retrieved %d shared memories. Entries: %s",
                trial_index, retrieval_log.shared_memory_count, entries,
            )

        # Kernel log cross-reference is now handled post-run by
        # _cross_reference_kernel_logs() after all trials complete.

        # Step 3: Judge the assistant response
        try:
            scores = self.judge.evaluate(
                query=trial_data.follow_up_query,
                response=pipeline_result.assistant_response,
                profile=trial_data.profile,
                task_context=trial_data.task_context,
                plausible_actions=trial_data.plausible_actions,
            )
        except Exception as e:
            logger.warning("Trial %d: judge evaluation failed: %s", trial_index, e)
            scores = JudgeScores()

        # Step 3b (Subtask 11): the SEPARATE missing-fact judge. Off unless
        # --missing-facts is set. Produces the list of relevant-but-absent
        # facts (reals only; decoys are judged for reliability but never
        # returned as missing). Never affects the 3 scores above.
        missing_facts_payload = self._compute_missing_facts_payload(
            trial_data, pipeline_result.assistant_response)

        # ----------------------------------------------------------------
        # report_reward: log locally AND send to the kernel (post-judging).
        #
        # The trial's core query→response→judge flow is complete before this
        # point. The reward report is a fire-and-forget follow-up: it must not
        # crash the loop or block the trial result from being recorded.
        #
        # NAIVE ATTRIBUTION (v1) — equal credit: this is a pure pass-through.
        # We do NOT inspect, filter, weight, or branch on memory_ids_involved
        # or reward_value beyond passing them through. The exact same three
        # values (reward_value, memory_ids_involved, trial_metadata) computed
        # here are used by BOTH the local log and the send — no re-derivation.
        # ----------------------------------------------------------------
        reward_scores = [
            s for s in (
                scores.profile_usage_score,
                scores.task_usage_score,
                scores.integration_score,
            ) if s is not None
        ]
        reward_value = (sum(reward_scores) / len(reward_scores)) if reward_scores else 0.0
        memory_ids_involved = (
            list(retrieval_log.injected_memory_ids) if retrieval_log else []
        )
        trial_metadata = {
            "condition": condition,
            "method": effective_method,
            "profile_usage_score": scores.profile_usage_score,
            "task_usage_score": scores.task_usage_score,
            "integration_score": scores.integration_score,
            "injection_status": (
                retrieval_log.injection_status if retrieval_log else None
            ),
        }
        # Count of memories actually retrieved/injected for this trial —
        # independent of whether their IDs were captured (Mem0 ID gap). Used to
        # distinguish "empty due to gap" from "empty because nothing retrieved".
        retrieved_memory_count = (
            len(retrieval_log.retrieved_memories) if retrieval_log else 0
        )

        # Log every attempted send, unconditionally, before the send itself so
        # the attempt is recorded regardless of the kernel's response.
        log_report_reward(
            trial_id=trial_index,
            memory_ids_involved=memory_ids_involved,
            reward_value=reward_value,
            trial_metadata=trial_metadata,
            retrieved_memory_count=retrieved_memory_count,
        )

        # Send to the kernel's dedicated reward endpoint: POST /memory/report_reward.
        # This is a separate HTTP route (NOT /query) because MemoryQuery.operation_type
        # is a fixed Literal and routing report_reward through /query fails pydantic
        # validation (HTTP 500). The dedicated endpoint needs no SDK change.
        #
        # Failure behavior (documented): a raise OR success:false must not crash the
        # trial loop or block the trial result — the trial is already judged/complete.
        # Failures are logged distinctly via reward_logging. Still a pure pass-through:
        # we only forward the already-computed reward_value / memory_ids_involved /
        # trial_metadata; no inspection, weighting, or per-memory branching.
        try:
            # Include trial_id in metadata so the kernel's per-trial policy log
            # can join to this trial (per the endpoint contract).
            # Subtask 8: also carry run_id / user_id / llm_core and the
            # three judge scores as a nested ``judge_scores`` dict so the
            # kernel's episode ``reward`` + ``store_count`` events get the
            # full envelope. Identifier/annotation passthrough only — the
            # reward math is unchanged.
            # The kernel writes/reads memories under the METHOD-SCOPED
            # user_id (``{base}__{method}``, see MethodPipeline), so the
            # episode store_count/reward events must carry that same
            # scoped id — NOT the bare base user_id — or store_count
            # would count an empty base-id collection (Subtask 8).
            # Use the id the pipeline actually scoped to (reported on the
            # result) rather than reconstructing it here (Subtask 8
            # follow-up); fall back to the base user_id if unset.
            _scoped_uid = getattr(
                pipeline_result, "scoped_user_id", None
            ) or getattr(trial_data, "user_id", None)
            reward_metadata = {
                **trial_metadata,
                "trial_id": trial_index,
                "run_id": self.run_id,
                "user_id": _scoped_uid,
                "llm_core": (
                    (self.assistant_llms[0] or {}).get("name")
                    if self.assistant_llms else None
                ),
                "judge_scores": {
                    "profile_usage_score": scores.profile_usage_score,
                    "task_usage_score": scores.task_usage_score,
                    "integration_score": scores.integration_score,
                },
                # Subtask 11: relevant-but-absent facts (id, text, category)
                # from the SEPARATE missing-fact judge. Empty list when the
                # judge is off or found no misses. Lands in the kernel's
                # reward episode event ``missing_facts`` field; the kernel's
                # attribution subscriber emits one miss event per entry.
                "missing_facts": missing_facts_payload,
            }
            reward_url = f"{config.get_kernel_url().rstrip('/')}/memory/report_reward"
            reward_response = requests.post(
                reward_url,
                json={
                    "agent_name": "assistant_agent",
                    "memory_ids_involved": memory_ids_involved,
                    "reward_value": reward_value,
                    "trial_metadata": reward_metadata,
                },
                timeout=30,
            )
            reward_response.raise_for_status()
            body = reward_response.json()
            # A non-success body (success:false / error set) is also a failure,
            # but still non-fatal to the trial.
            if isinstance(body, dict) and (body.get("error") or body.get("success") is False):
                log_report_reward_failure(
                    trial_id=trial_index,
                    error=body.get("error") or "kernel returned success=false",
                    reward_value=reward_value,
                    memory_ids_involved=memory_ids_involved,
                )
        except Exception as e:
            log_report_reward_failure(
                trial_id=trial_index,
                error=e,
                reward_value=reward_value,
                memory_ids_involved=memory_ids_involved,
            )

        # DESIGN_S19 §2.1 (Bug A): memory_counts is the single reconciled
        # count derived from this trial's own retrieval_log (or kernel
        # diagnostics when present), NOT the old hardcoded condition
        # constant that zeroed every method-mode run. Build the result,
        # then set memory_counts from effective_memory_counts(trial) so
        # the function's TrialResult signature (DESIGN_S19 §2.1) is honored
        # and the per-trial field matches the summary/CSV by construction.
        trial_result = TrialResult(
            trial_index=trial_index,
            condition=condition,
            method=effective_method,
            session_id=getattr(trial_data, "session_id", ""),
            interaction_index=getattr(trial_data, "interaction_index", 0),
            profile_usage_score=scores.profile_usage_score,
            task_usage_score=scores.task_usage_score,
            integration_score=scores.integration_score,
            rubric_version=scores.rubric_version,
            criteria_breakdown=scores.criteria_breakdown,
            memory_counts=MemoryCounts(),
            retrieved_context_count=pipeline_result.retrieved_context_count,
            latency_seconds=pipeline_result.latency_seconds,
            follow_up_query=trial_data.follow_up_query,
            assistant_response=pipeline_result.assistant_response or "",
            synthetic_profile=trial_data.profile,
            synthetic_task_context=trial_data.task_context,
            retrieval_log=retrieval_log,
            injection_diagnostics=pipeline_result.injection_diagnostics,
            written_memories=pipeline_result.written_memories,
            token_usage=pipeline_result.token_usage,
            judge_token_usage=scores.token_usage,
        )
        trial_result.memory_counts = effective_memory_counts(trial_result)
        return trial_result

    def run(self) -> ExperimentResults:
        """Run the full experiment across all requested conditions/methods.

        When ``--condition`` is set (legacy path), the orchestrator uses
        ``AgentPipeline`` directly with the appropriate ``share_memory`` flag,
        preserving the original behavior exactly.

        When ``--method`` is used (new path), the orchestrator uses
        ``MethodPipeline`` for all methods. When ``--method all`` is specified,
        one ``SyntheticTrialData`` instance is generated per trial index and
        reused across all four method pipelines.
        """
        # Accumulating-session mode (--users) is only supported on the
        # --method path. Guard rather than silently ignore it under --condition.
        if self.users is not None and self.condition is not None:
            raise ValueError(
                "--users (accumulating-session mode) is not supported with the "
                "legacy --condition flag; use --method instead."
            )

        # ----------------------------------------------------------------
        # Legacy --condition path (backward compatible)
        # ----------------------------------------------------------------
        if self.condition is not None:
            return self._run_legacy_condition()

        # ----------------------------------------------------------------
        # New --method path
        # ----------------------------------------------------------------
        return self._run_method()

    def _run_legacy_condition(self) -> ExperimentResults:
        """Run the legacy --condition phase1/phase2 workflow unchanged."""
        if self.condition == "both":
            conditions = ["phase1", "phase2"]
        elif self.condition == "phase1":
            conditions = ["phase1"]
        else:
            conditions = ["phase2"]

        condition_results = []

        for cond in conditions:
            share_memory = cond == "phase2"
            pipeline = AgentPipeline(share_memory=share_memory, assistant_llms=self.assistant_llms)
            logger.info(
                "Running condition '%s' (share_memory=%s, kernel auto_inject assumed ON).",
                cond,
                share_memory,
            )

            trials: list[TrialResult] = []
            for i in tqdm(range(self.trials), desc=f"Condition: {cond}"):
                result = self.run_single_trial(i, cond, pipeline)
                trials.append(result)

            summary = self.writer.compute_summary_statistics(trials)
            condition_results.append(
                ConditionResults(condition=cond, trials=trials, summary=summary)
            )

        # Post-run kernel log cross-reference
        all_trials = [t for cr in condition_results for t in cr.trials]
        self._cross_reference_kernel_logs(all_trials)

        metadata = ExperimentMetadata(
            trials_per_condition=self.trials,
            timestamp=datetime.now().isoformat(),
            kernel_url=config.get_kernel_url(),
            conditions_run=conditions,
            assistant_model=_format_model_label(self.assistant_llms),
            judge_model=_format_model_label(self.judge_llms),
        )

        experiment = ExperimentResults(
            experiment_metadata=metadata,
            conditions=condition_results,
        )

        json_path = self.writer.write_json(experiment)
        logger.info("Results written to %s", json_path)

        if self.write_csv:
            csv_path = self.writer.write_csv(experiment)
            logger.info("CSV written to %s", csv_path)

        return experiment

    def _verify_gating_status(self, method_name: str) -> dict:
        """Pre-flight check of the kernel's memory-gating state for a tier.

        Calls ``GET /memory/gating_status`` on the live AIOS kernel exactly
        once (per method) and asserts the reported state matches what
        ``method_name`` requires (see ``_GATING_EXPECTATIONS``). Mirrors the
        URL-construction style of the existing ``report_reward`` POST.

        This is verify-and-raise only: it performs no retries and no
        auto-correction. Any endpoint failure (connection error, timeout,
        non-200 such as the documented 400 "Memory manager not initialized")
        or any expected-vs-actual mismatch raises ``RuntimeError`` so the run
        stops before a single trial executes. The parsed response is also
        cached on ``self._gating_status_by_method[method_name]`` for a later
        step (provenance recording) to consume; this method does not itself
        wire it into any result model.

        Args:
            method_name: The kernel_shared* tier being verified.

        Returns:
            The parsed ``gating_status`` JSON response (dict).

        Raises:
            RuntimeError: On endpoint failure or an expected-state mismatch.
                Raised before any trial runs.
        """
        gating_url = f"{config.get_kernel_url().rstrip('/')}/memory/gating_status"

        # --- Fetch (endpoint/transport failures are fatal, not caught-and-continued) ---
        try:
            response = requests.get(gating_url, timeout=30)
        except Exception as e:
            raise RuntimeError(
                f"Pre-flight gating check failed for method '{method_name}': "
                f"could not reach {gating_url} ({type(e).__name__}: {e}). "
                f"No trials will run."
            ) from e

        if response.status_code != 200:
            body_preview = response.text[:500] if response.text else "(empty body)"
            raise RuntimeError(
                f"Pre-flight gating check failed for method '{method_name}': "
                f"{gating_url} returned HTTP {response.status_code} "
                f"(expected 200). Body: {body_preview}. No trials will run."
            )

        try:
            status = response.json()
        except ValueError as e:
            raise RuntimeError(
                f"Pre-flight gating check failed for method '{method_name}': "
                f"{gating_url} returned non-JSON body ({e}). No trials will run."
            ) from e

        # --- Extract the three documented fields ---
        adaptive_policy_enabled = status.get("adaptive_policy_enabled")
        static_thresholds_enabled = status.get("static_thresholds_enabled")
        static_thresholds_config = status.get("static_thresholds_config")

        # --- Assert expected state for this tier ---
        expectations = _GATING_EXPECTATIONS[method_name]
        actual = {
            "adaptive_policy_enabled": adaptive_policy_enabled,
            "static_thresholds_enabled": static_thresholds_enabled,
            "policy_mode": status.get("policy_mode"),
        }
        # Booleans must be exactly True / False (identity); strings
        # (policy_mode) are compared by equality.
        mismatches = [
            f"{field}: expected {expected!r}, server reported {actual.get(field)!r}"
            for field, expected in expectations.items()
            if (actual.get(field) is not expected
                if isinstance(expected, bool)
                else actual.get(field) != expected)
        ]
        if mismatches:
            raise RuntimeError(
                f"Pre-flight gating check failed for method '{method_name}': "
                f"kernel gating state does not match the tier's requirement. "
                f"Mismatches: {'; '.join(mismatches)}. "
                f"Full server response: adaptive_policy_enabled="
                f"{adaptive_policy_enabled!r}, static_thresholds_enabled="
                f"{static_thresholds_enabled!r}, static_thresholds_config="
                f"{static_thresholds_config!r}. No trials will run."
            )

        logger.info(
            "Pre-flight gating check passed for '%s': adaptive_policy_enabled=%r, "
            "static_thresholds_enabled=%r.",
            method_name, adaptive_policy_enabled, static_thresholds_enabled,
        )

        # Cache the raw parsed response for a later provenance-recording step
        # to consume. Not wired into any result model here.
        if not hasattr(self, "_gating_status_by_method"):
            self._gating_status_by_method: dict = {}
        self._gating_status_by_method[method_name] = status

        return status

    def _run_method_oneshot(self, method_name: str, pipeline) -> list:
        """One-shot --trials mode: each trial is an independent single user.

        Preserves the original per-trial behavior exactly. Under ``--method
        all`` the ``_trial_data_cache`` (keyed by trial index) is reused across
        methods so scores are directly comparable.
        """
        trials: list[TrialResult] = []

        if self.method == "all":
            # Generate one SyntheticTrialData per trial index and reuse it
            # across all methods so scores are directly comparable.
            if not hasattr(self, "_trial_data_cache"):
                self._trial_data_cache: dict = {}

            for i in tqdm(range(self.trials), desc=f"Method: {method_name}"):
                if i not in self._trial_data_cache:
                    try:
                        self._trial_data_cache[i] = self.generator.generate_trial_data(i)
                    except Exception as e:
                        logger.error("Trial %d: synthetic data generation failed: %s", i, e)
                        trials.append(TrialResult(
                            trial_index=i,
                            condition=method_name,
                            method=method_name,
                            rubric_version=self.rubric_version,
                            failed=True,
                            error_message=str(e),
                        ))
                        continue

                cached_data = self._trial_data_cache[i]
                result = self.run_single_trial(
                    i, method_name, pipeline,
                    method=method_name,
                    trial_data=cached_data,
                )
                trials.append(result)
        else:
            # Single method — generate fresh data per trial.
            for i in tqdm(range(self.trials), desc=f"Method: {method_name}"):
                result = self.run_single_trial(
                    i, method_name, pipeline,
                    method=method_name,
                )
                trials.append(result)

        return trials

    def _run_method_sessions(self, method_name: str, pipeline) -> list:
        """Accumulating-session mode: users x interactions_per_user interactions.

        Runs ``self.users`` sessions, each of ``self.interactions_per_user``
        evolving interactions that share one stable per-session ``user_id`` so
        memory accumulates across the session. Key discipline (design §3.4):

        - ``trial_index`` is a **run-global monotonic** counter across ALL
          interactions of ALL sessions — it is the reward-attribution key and is
          NOT reset per session.
        - ``session_id`` / ``interaction_index`` come from the generated
          ``SyntheticTrialData`` and are descriptive/grouping only.

        Under ``--method all`` the session cache is keyed by ``session_idx`` so
        every method replays the identical sessions (the audit's session-scoped
        caching change — it does not touch the reward key).

        Interactions are run in order within a session so interaction ``i`` reads
        back the memory written by interactions ``0..i-1`` of the same session.
        """
        trials: list[TrialResult] = []
        # Run-global monotonic interaction counter → trial_index (the reward key).
        global_trial_index = 0

        # Session-scoped cache (only meaningful for --method all, where each
        # session must be replayed identically across methods).
        if self.method == "all" and not hasattr(self, "_session_cache"):
            self._session_cache: dict = {}

        total = self.users * self.interactions_per_user
        with tqdm(total=total, desc=f"Method: {method_name}") as pbar:
            for session_idx in range(self.users):
                # Build (or reuse) this session's evolving interactions.
                session = None
                gen_error: Exception | None = None
                if self.method == "all":
                    session = self._session_cache.get(session_idx)
                if self._dataset_sessions is not None:
                    # Fixed dataset: replay, never generate.
                    session = self._dataset_sessions[session_idx]
                if session is None:
                    try:
                        session = self.generator.generate_session(
                            session_idx, self.interactions_per_user
                        )
                        if self.method == "all":
                            self._session_cache[session_idx] = session
                    except Exception as e:
                        gen_error = e
                        logger.error(
                            "Session %d: synthetic session generation failed: %s",
                            session_idx, e,
                        )

                if gen_error is not None:
                    # Whole-session generation failed: emit one failed
                    # TrialResult per intended interaction, advancing the
                    # global trial_index so the reward key stays monotonic.
                    for interaction_index in range(self.interactions_per_user):
                        trials.append(TrialResult(
                            trial_index=global_trial_index,
                            condition=method_name,
                            method=method_name,
                            session_id=f"session_{session_idx}",
                            interaction_index=interaction_index,
                            rubric_version=self.rubric_version,
                            failed=True,
                            error_message=str(gen_error),
                        ))
                        global_trial_index += 1
                        pbar.update(1)
                    continue

                # Run the session's interactions in order (accumulation).
                for interaction in session.interactions:
                    result = self.run_single_trial(
                        global_trial_index, method_name, pipeline,
                        method=method_name,
                        trial_data=interaction,
                    )
                    trials.append(result)
                    global_trial_index += 1
                    pbar.update(1)

        return trials

    def _run_method(self) -> ExperimentResults:
        """Run the new --method workflow using MethodPipeline."""
        # Determine which methods to run
        if self.method == "all":
            methods_to_run = list(_ALL_METHODS)
        else:
            methods_to_run = [self.method]

        condition_results = []

        for method_name in methods_to_run:
            pipeline = MethodPipeline(method=method_name, assistant_llms=self.assistant_llms)
            logger.info("Running method '%s'.", method_name)

            # Pre-flight: for the kernel_shared* family, verify the live kernel's
            # memory-gating state matches what this tier expects BEFORE running
            # any trials. Fails loudly (raises) on mismatch or endpoint failure —
            # no trials run. Not applicable to naive_concat/vanilla_rag/mem0_default
            # (they don't depend on kernel gating state; see
            # docs/harness-aios-gating-dependency-scope.md). Runs once per method.
            if method_name in _GATING_VERIFIED_METHODS:
                self._verify_gating_status(method_name)

            if self.users is not None:
                # Accumulating-session mode.
                trials = self._run_method_sessions(method_name, pipeline)
            else:
                # One-shot --trials mode (unchanged).
                trials = self._run_method_oneshot(method_name, pipeline)

            summary = self.writer.compute_summary_statistics(trials)
            condition_results.append(
                ConditionResults(condition=method_name, trials=trials, summary=summary)
            )

        # Post-run kernel log cross-reference
        all_trials = [t for cr in condition_results for t in cr.trials]
        self._cross_reference_kernel_logs(all_trials)

        # Determine output filename
        if self.method == "all":
            output_filename = "results_all_methods.json"
        else:
            output_filename = f"results_{self.method}.json"

        # Provenance: attach the gating_status responses captured by the
        # pre-flight check (subtask 5), keyed by method. self._gating_status_by_method
        # only ever holds entries for the kernel_shared* tiers that were verified,
        # so non-gating methods (naive_concat/vanilla_rag/mem0_default) are simply
        # absent. Restrict to methods actually run this invocation, and use None
        # (not an empty dict) when nothing was verified so the field is cleanly
        # absent for non-gating runs.
        captured_gating = getattr(self, "_gating_status_by_method", {})
        gating_status_by_method = {
            m: captured_gating[m] for m in methods_to_run if m in captured_gating
        } or None

        metadata = ExperimentMetadata(
            trials_per_condition=self.trials,
            timestamp=datetime.now().isoformat(),
            kernel_url=config.get_kernel_url(),
            conditions_run=methods_to_run,
            methods_run=methods_to_run,
            assistant_model=_format_model_label(self.assistant_llms),
            judge_model=_format_model_label(self.judge_llms),
            gating_status_by_method=gating_status_by_method,
            dataset=self.dataset_metadata,
        )

        experiment = ExperimentResults(
            experiment_metadata=metadata,
            conditions=condition_results,
        )

        json_path = self.writer.write_json(experiment, filename=output_filename)
        logger.info("Results written to %s", json_path)

        if self.write_csv:
            csv_path = self.writer.write_csv(experiment)
            logger.info("CSV written to %s", csv_path)

        # Print comparative summary after all methods complete
        self.writer.print_summary(experiment)

        return experiment


def main():
    """Parse CLI arguments and run the evaluation orchestrator."""
    parser = build_arg_parser()
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    if args.dataset is not None and args.users is None:
        parser.error("--dataset requires --users")

    orchestrator = EvaluationOrchestrator(
        trials=args.trials,
        output_dir=args.output,
        write_csv=args.csv,
        condition=args.condition,
        method=args.method,
        assistant_llms=_parse_model_arg(args.assistant_model),
        judge_llms=_parse_model_arg(args.judge_model),
        run_id=args.run_id,
        kernel_logs_path=args.kernel_logs,
        rubric_version=args.rubric_version,
        users=args.users,
        interactions_per_user=args.interactions_per_user,
        missing_facts=args.missing_facts,
        missing_facts_llms=_parse_model_arg(args.missing_facts_model),
        dataset=args.dataset,
        split=args.split,
    )

    experiment = orchestrator.run()

    # Legacy --condition path: print the original summary format
    if args.condition is not None:
        meta = experiment.experiment_metadata
        print(f"\n{'=' * 60}")
        print(f"Experiment complete — {meta.timestamp}")
        print(f"Conditions: {', '.join(meta.conditions_run)}")
        print(f"Trials per condition: {meta.trials_per_condition}")
        print(f"{'=' * 60}")

        for cond_result in experiment.conditions:
            s = cond_result.summary
            print(f"\n--- {cond_result.condition} ---")
            print(f"  Profile Usage:      mean={s.profile_usage.mean:.2f}  std={s.profile_usage.std:.2f}")
            print(f"  Task Usage:         mean={s.task_usage.mean:.2f}  std={s.task_usage.std:.2f}")
            print(f"  Integration:        mean={s.integration.mean:.2f}  std={s.integration.std:.2f}")
            print(f"  Latency (s):        mean={s.latency.mean:.2f}  std={s.latency.std:.2f}")
            print(f"  Memory total:       mean={s.memory_total.mean:.2f}")
            print(f"  Injected memories:  mean={s.injected_memories.mean:.2f}  std={s.injected_memories.std:.2f}")
            print(f"  Trials: {s.total_trials} total, {s.failed_trials} failed")

            non_failed = [t for t in cond_result.trials if not t.failed]
            mean_shared = statistics.mean([
                t.retrieval_log.shared_memory_count
                for t in non_failed if t.retrieval_log
            ]) if any(t.retrieval_log for t in non_failed) else 0.0
            cross_agent_count = sum(
                1 for t in non_failed if t.retrieval_log and t.retrieval_log.cross_agent_found
            )
            print(f"  Shared mem retrieved: mean={mean_shared:.2f}")
            print(f"  Cross-agent trials:  {cross_agent_count}/{len(non_failed)}")

        # Comparative analysis: Phase 1 vs Phase 2
        conditions_by_name = {c.condition: c.summary for c in experiment.conditions}
        if "phase1" in conditions_by_name and "phase2" in conditions_by_name:
            p1 = conditions_by_name["phase1"]
            p2 = conditions_by_name["phase2"]

            print(f"\n{'=' * 60}")
            print("Comparative Analysis: Phase 1 (private) vs Phase 2 (shared)")
            print(f"{'=' * 60}")
            header = f"  {'Metric':<22} {'Phase1':>12} {'Phase2':>12} {'Delta':>12}"
            print(header)
            print(f"  {'-' * 58}")

            rows = [
                ("Profile Usage mean", p1.profile_usage.mean, p2.profile_usage.mean),
                ("Profile Usage std", p1.profile_usage.std, p2.profile_usage.std),
                ("Task Usage mean", p1.task_usage.mean, p2.task_usage.mean),
                ("Task Usage std", p1.task_usage.std, p2.task_usage.std),
                ("Integration mean", p1.integration.mean, p2.integration.mean),
                ("Integration std", p1.integration.std, p2.integration.std),
                ("Injected mem mean", p1.injected_memories.mean, p2.injected_memories.mean),
            ]
            for label, v1, v2 in rows:
                delta = v2 - v1
                sign = "+" if delta >= 0 else ""
                print(f"  {label:<22} {v1:>12.2f} {v2:>12.2f} {sign + f'{delta:.2f}':>12}")

        print()


if __name__ == "__main__":
    main()
