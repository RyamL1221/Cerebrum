"""Results aggregation and output for the shared memory evaluation harness.

Provides the ResultsWriter class for computing summary statistics over
trial results and writing experiment output as JSON and optionally CSV.
"""

import csv
import json
import os
import statistics
from typing import List, Optional

from benchmarks.shared_memory.models import (
    ConditionSummary,
    ExperimentResults,
    MemoryCounts,
    SummaryStatistics,
    TrialResult,
)


def effective_memory_counts(trial: TrialResult) -> MemoryCounts:
    """Injection counts for a trial, from the best available source.

    Single source of truth for every injection metric (DESIGN_S19 §2.1).
    Both the per-trial ``memory_counts`` (run_evaluation.py) and the
    summary statistics (this module) call this, so the per-trial JSON,
    the summary block, and the CSV ``shared_memory_count`` column all
    agree by construction.

    Precedence:
      1. ``trial.injection_diagnostics.injected_memories`` — when
         ``injection_diagnostics`` is not None AND ``injected_count > 0``
         (kernel-confirmed; future-proofs the Option-D passthrough).
      2. else ``trial.retrieval_log.retrieved_memories`` — when
         ``retrieval_log`` is not None (audit-inferred; the live path
         today, since the kernel does not yet surface diagnostics).
      3. else ``MemoryCounts()`` (all zeros — genuinely no data).

    Split rule (identical for either source; both entry types carry
    ``owner_agent``):
      shared  = entries with ``owner_agent != "assistant_agent"``
      private = entries with ``owner_agent == "assistant_agent"``
      total   = shared + private

    Never raises: a failed trial, or both source fields None, yields
    ``MemoryCounts()``.
    """
    entries = None

    diag = getattr(trial, "injection_diagnostics", None)
    if diag is not None and getattr(diag, "injected_count", 0) > 0:
        entries = getattr(diag, "injected_memories", None)

    if entries is None:
        rlog = getattr(trial, "retrieval_log", None)
        if rlog is not None:
            entries = getattr(rlog, "retrieved_memories", None)

    if not entries:
        return MemoryCounts()

    shared = sum(
        1 for e in entries
        if getattr(e, "owner_agent", "") != "assistant_agent"
    )
    private = sum(
        1 for e in entries
        if getattr(e, "owner_agent", "") == "assistant_agent"
    )
    return MemoryCounts(total=shared + private, shared=shared, private=private)


class ResultsWriter:
    """Aggregates trial results and writes JSON/CSV output."""

    def __init__(self, output_dir: str, write_csv: bool = False):
        """Configure output directory and CSV flag.

        Args:
            output_dir: Directory path for writing result files.
            write_csv: If True, also write a CSV file alongside JSON.
        """
        self.output_dir = output_dir
        self.write_csv_flag = write_csv

    def _compute_metric_stats(self, values: List[float]) -> SummaryStatistics:
        """Compute summary statistics for a list of numeric values.

        Args:
            values: Non-empty list of float values.

        Returns:
            SummaryStatistics with mean, std, min, max.
        """
        mean = statistics.mean(values)
        std = statistics.stdev(values) if len(values) > 1 else 0.0
        return SummaryStatistics(
            mean=mean,
            std=std,
            min=min(values),
            max=max(values),
        )

    def compute_summary_statistics(self, trials: List[TrialResult]) -> ConditionSummary:
        """Compute summary statistics for all metrics, excluding failed trials.

        Args:
            trials: List of TrialResult objects for a single condition.

        Returns:
            ConditionSummary with statistics for each metric.
        """
        # Enforce the "never pool v1 and v2 scores" invariant: scores from
        # different rubric versions must not be averaged into one summary. Only
        # trials that actually CONTRIBUTE a score are considered — failed trials
        # (and any with no score) carry no scores to pool and are excluded from
        # the stats below anyway, so their rubric_version tag is irrelevant here.
        # (A failed trial defaults rubric_version="v1" even in a v2 run, so
        # including it would spuriously trip this guard — that was a real bug.)
        # In a normal single-version run this is one group; a genuine mix of
        # scored v1 and v2 trials still refuses rather than silently pooling.
        scored_versions = {
            t.rubric_version
            for t in trials
            if not t.failed and (
                t.profile_usage_score is not None
                or t.task_usage_score is not None
                or t.integration_score is not None
            )
        }
        if len(scored_versions) > 1:
            raise ValueError(
                "Refusing to pool trials from multiple rubric versions into a "
                f"single summary: found {sorted(scored_versions)}. Aggregate each "
                "rubric_version separately."
            )

        total_trials = len(trials)
        failed_trials = sum(1 for t in trials if t.failed)
        non_failed = [t for t in trials if not t.failed]

        relevance_vals = [t.profile_usage_score for t in non_failed if t.profile_usage_score is not None]
        task_usage_vals = [t.task_usage_score for t in non_failed if t.task_usage_score is not None]
        integration_vals = [t.integration_score for t in non_failed if t.integration_score is not None]
        latency_vals = [t.latency_seconds for t in non_failed if t.latency_seconds is not None]
        # DESIGN_S19 §2.1/§3 (Bug A + Bug B): derive every injection
        # metric from the single reconciled source, NOT from the stale
        # hardcoded per-trial ``memory_counts`` constant (Bug A) or the
        # always-null ``injection_diagnostics.injected_count`` (Bug B).
        # ``injected_memories`` maps to ``.shared`` — the cross-agent
        # injected count, matching the CSV's ``shared_memory_count``
        # column already treated as correct (DESIGN_S19 §1.1).
        _emc = [effective_memory_counts(t) for t in non_failed]
        memory_total_vals = [float(mc.total) for mc in _emc]
        memory_shared_vals = [float(mc.shared) for mc in _emc]
        memory_private_vals = [float(mc.private) for mc in _emc]
        injected_vals = [float(mc.shared) for mc in _emc]

        def _safe_stats(vals: List[float]) -> SummaryStatistics:
            if not vals:
                return SummaryStatistics(mean=0.0, std=0.0, min=0.0, max=0.0)
            return self._compute_metric_stats(vals)

        return ConditionSummary(
            profile_usage=_safe_stats([float(v) for v in relevance_vals]),
            task_usage=_safe_stats([float(v) for v in task_usage_vals]),
            integration=_safe_stats([float(v) for v in integration_vals]),
            latency=_safe_stats(latency_vals),
            memory_total=_safe_stats(memory_total_vals),
            memory_shared=_safe_stats(memory_shared_vals),
            memory_private=_safe_stats(memory_private_vals),
            injected_memories=_safe_stats(injected_vals),
            total_trials=total_trials,
            failed_trials=failed_trials,
        )

    def write_json(self, experiment: ExperimentResults, filename: str | None = None) -> str:
        """Write the full experiment results to a JSON file.

        Args:
            experiment: Complete experiment results to serialize.
            filename: Optional output filename. When provided, used as the
                output file name (not path) within the output directory.
                Defaults to ``"results.json"`` when not provided.

        Returns:
            File path of the written JSON file.
        """
        os.makedirs(self.output_dir, exist_ok=True)
        output_filename = filename if filename is not None else "results.json"
        file_path = os.path.join(self.output_dir, output_filename)
        with open(file_path, "w", encoding="utf-8") as f:
            json.dump(experiment.model_dump(), f, indent=2)
        return file_path

    def write_csv(self, experiment: ExperimentResults) -> str:
        """Write per-trial CSV with one row per trial across all conditions.

        Args:
            experiment: Complete experiment results to export.

        Returns:
            File path of the written CSV file.
        """
        os.makedirs(self.output_dir, exist_ok=True)
        file_path = os.path.join(self.output_dir, "results.csv")
        # NOTE: JudgeScores/TrialResult.criteria_breakdown (the v2 per-criterion
        # 0/1 map + justifications) is intentionally NOT a CSV column: it is a
        # nested dict per dimension and does not serialize to a flat cell
        # cleanly. It is preserved in full in the JSON results file (via
        # write_json → model_dump), which is the authoritative artifact for
        # per-criterion analysis. The CSV stays flat and v1/v2 share the same
        # numeric columns (distinguished by rubric_version).
        columns = [
            "condition",
            "method",
            "retrieved_context_count",
            "trial_index",
            "session_id",
            "interaction_index",
            "rubric_version",
            "profile_usage_score",
            "task_usage_score",
            "integration_score",
            "memory_total",
            "memory_shared",
            "memory_private",
            "shared_memory_count",
            "cross_agent_found",
            "latency_seconds",
            "query",
            "response",
        ]
        with open(file_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(columns)
            for condition_result in experiment.conditions:
                for trial in condition_result.trials:
                    retrieval_log = trial.retrieval_log
                    shared_mem_count = retrieval_log.shared_memory_count if retrieval_log else 0
                    cross_found = retrieval_log.cross_agent_found if retrieval_log else False
                    writer.writerow([
                        trial.condition,
                        trial.method,
                        trial.retrieved_context_count,
                        trial.trial_index,
                        trial.session_id,
                        trial.interaction_index,
                        trial.rubric_version,
                        trial.profile_usage_score,
                        trial.task_usage_score,
                        trial.integration_score,
                        trial.memory_counts.total,
                        trial.memory_counts.shared,
                        trial.memory_counts.private,
                        shared_mem_count,
                        cross_found,
                        trial.latency_seconds,
                        trial.follow_up_query,
                        trial.assistant_response,
                    ])
        return file_path

    def print_summary(self, experiment: ExperimentResults) -> None:
        """Print a comparative summary table to stdout.

        When more than one method is present in the experiment, includes a
        delta column showing (method_mean - kernel_shared_mean) for
        profile_usage, task_usage, and integration. When only one method is
        present, omits the delta column. Always includes total and failed
        trial counts per method.

        Args:
            experiment: Complete experiment results to summarize.
        """
        conditions = experiment.conditions
        if not conditions:
            print("No results to summarize.")
            return

        # Determine whether to show delta column
        multi_method = len(conditions) > 1

        # Find kernel_shared baseline for delta computation
        kernel_summary = None
        if multi_method:
            for c in conditions:
                if c.condition == "kernel_shared":
                    kernel_summary = c.summary
                    break

        # Column widths
        col_method = 20
        col_metric = 10

        if multi_method and kernel_summary is not None:
            header = (
                f"{'Method':<{col_method}} "
                f"{'Profile':>{col_metric}} "
                f"{'Task':>{col_metric}} "
                f"{'Integration':>{col_metric}} "
                f"{'Latency':>{col_metric}} "
                f"{'DeltaProfile':>{col_metric+2}} "
                f"{'DeltaTask':>{col_metric+2}} "
                f"{'DeltaInteg':>{col_metric+2}} "
                f"{'Total':>7} "
                f"{'Failed':>7}"
            )
        else:
            header = (
                f"{'Method':<{col_method}} "
                f"{'Profile':>{col_metric}} "
                f"{'Task':>{col_metric}} "
                f"{'Integration':>{col_metric}} "
                f"{'Latency':>{col_metric}} "
                f"{'Total':>7} "
                f"{'Failed':>7}"
            )

        separator = "-" * len(header)
        print()
        print("=== Personalization Method Comparison ===")
        print(separator)
        print(header)
        print(separator)

        for cond in conditions:
            s = cond.summary
            method = cond.condition

            profile_mean = s.profile_usage.mean
            task_mean = s.task_usage.mean
            integ_mean = s.integration.mean
            latency_mean = s.latency.mean
            total = s.total_trials
            failed = s.failed_trials

            if multi_method and kernel_summary is not None:
                delta_profile = profile_mean - kernel_summary.profile_usage.mean
                delta_task = task_mean - kernel_summary.task_usage.mean
                delta_integ = integ_mean - kernel_summary.integration.mean
                row = (
                    f"{method:<{col_method}} "
                    f"{profile_mean:>{col_metric}.3f} "
                    f"{task_mean:>{col_metric}.3f} "
                    f"{integ_mean:>{col_metric}.3f} "
                    f"{latency_mean:>{col_metric}.3f} "
                    f"{delta_profile:>+{col_metric+2}.3f} "
                    f"{delta_task:>+{col_metric+2}.3f} "
                    f"{delta_integ:>+{col_metric+2}.3f} "
                    f"{total:>7} "
                    f"{failed:>7}"
                )
            else:
                row = (
                    f"{method:<{col_method}} "
                    f"{profile_mean:>{col_metric}.3f} "
                    f"{task_mean:>{col_metric}.3f} "
                    f"{integ_mean:>{col_metric}.3f} "
                    f"{latency_mean:>{col_metric}.3f} "
                    f"{total:>7} "
                    f"{failed:>7}"
                )
            print(row)

        print(separator)
        print()
