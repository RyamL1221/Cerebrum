"""Every kernel cell runs in kernel sessions unless a run turns them off
(AIOS Subtask 20b, gap G6; docs/GUARANTEES.md and FULL_GRID.md).

Session binding holds only for requests that carry a token. The v2
kernel locus ran in sessions since Subtask 18; the v1 kernel trials
(kernel_shared and kernel_private) did not. ``MethodPipeline`` now runs
both in sessions by default, ``run_evaluation --kernel-sessions off``
turns them off (for the check that sessions move no number), and the
results file records which.
"""
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from benchmarks.shared_memory import history
from benchmarks.shared_memory import pipeline as pipeline_module
from benchmarks.shared_memory import run_evaluation
from benchmarks.shared_memory.models import (
    SyntheticProfile,
    SyntheticTaskContext,
    SyntheticTrialData,
)
from benchmarks.shared_memory.pipeline import MethodPipeline, PipelineResult
from cerebrum.utils.communication import current_kernel_session


def trial():
    return SyntheticTrialData(
        user_id="u001", profile=SyntheticProfile(
            user_name="Ana Li", preferred_tools=["vim"],
            preferred_language="Go", response_style="terse"),
        task_context=SyntheticTaskContext(
            current_project="web", active_experiment="load", goals=["ship"],
            blockers=["ci"], next_steps=["fix"]),
        follow_up_query="What next?")


@contextmanager
def recorded_sessions():
    opened, closed, seen = [], [], []

    def open_session(user_id, base_url=None):
        opened.append(user_id)
        return f"token-{len(opened)}"

    def run(self, trial_data, variants=None):
        seen.append(current_kernel_session())
        return PipelineResult(profile_result={}, task_result={},
                              assistant_result={}, assistant_response="",
                              latency_seconds=0.0)

    with patch("cerebrum.utils.communication.open_kernel_session",
               open_session), \
            patch("cerebrum.utils.communication.close_kernel_session",
                  lambda token, base_url=None: closed.append(token)), \
            patch.object(pipeline_module.AgentPipeline, "run_trial", run):
        yield opened, closed, seen


@pytest.mark.parametrize("method", ["kernel_shared", "kernel_private"])
def test_a_v1_kernel_trial_runs_in_a_session_of_its_user(method):
    with recorded_sessions() as (opened, closed, seen):
        MethodPipeline(method).run_trial(trial())
    assert opened == [f"u001__{method}"]
    assert seen == ["token-1"] and closed == ["token-1"]


@pytest.mark.parametrize("method", ["kernel_shared", "kernel_private"])
def test_with_sessions_off_a_v1_kernel_trial_runs_without_one(method):
    with recorded_sessions() as (opened, closed, seen):
        MethodPipeline(method, kernel_sessions=False).run_trial(trial())
    assert opened == [] and seen == [None]


def test_the_v2_kernel_locus_follows_the_switch():
    for on in (True, False):
        built = []

        def locus(*args, **kwargs):
            built.append(kwargs.get("sessions"))
            raise RuntimeError("built")

        with patch.object(history, "KernelLocus", locus):
            with pytest.raises(RuntimeError, match="built"):
                MethodPipeline("kernel_shared", kernel_sessions=on) \
                    .run_history_trial(object.__new__(_User))
        assert built == [on]


class _User:
    user_id = "u001"

    def model_copy(self, update):
        return self


def test_the_command_line_defaults_to_sessions_on():
    parser = run_evaluation.build_arg_parser()
    assert parser.parse_args([]).kernel_sessions == "on"
    assert parser.parse_args(["--kernel-sessions", "off"]) \
        .kernel_sessions == "off"
    with pytest.raises(SystemExit):
        parser.parse_args(["--kernel-sessions", "maybe"])


def test_the_results_record_the_switch(tmp_path):
    for value in (True, False):
        orchestrator = run_evaluation.EvaluationOrchestrator(
            trials=1, output_dir=str(tmp_path), write_csv=False,
            condition=None, method="kernel_shared",
            kernel_sessions=value)
        assert orchestrator._run_settings()["kernel_sessions"] is value


def test_a_v2_run_records_the_switch():
    orchestrator = object.__new__(run_evaluation.EvaluationOrchestrator)
    orchestrator.__dict__.update(v2=True, control=None, recency=True,
                                 preflight=None, kernel_sessions=False)
    assert orchestrator._run_settings()["kernel_sessions"] is False


@pytest.mark.parametrize("value", ["on", "off"])
def test_the_command_line_switch_reaches_the_orchestrator(value):
    seen = {}

    class Stop(Exception):
        pass

    def orchestrator(**kwargs):
        seen.update(kwargs)
        raise Stop

    # The mode check asks the kernel; the switch is all this test reads.
    with patch.object(run_evaluation, "EvaluationOrchestrator",
                      orchestrator), \
            patch.object(run_evaluation, "check_kernel_mode",
                         lambda *args, **kwargs: None), \
            patch("sys.argv", ["run_evaluation", "--kernel-sessions",
                               value]):
        with pytest.raises(Stop):
            run_evaluation.main()
    assert seen["kernel_sessions"] is (value == "on")


@pytest.mark.parametrize("value", [True, False])
def test_the_orchestrator_passes_the_switch_to_each_method(value, tmp_path):
    seen = []

    class Stop(Exception):
        pass

    def pipeline(**kwargs):
        seen.append(kwargs.get("kernel_sessions"))
        raise Stop

    orchestrator = run_evaluation.EvaluationOrchestrator(
        trials=1, output_dir=str(tmp_path), write_csv=False,
        condition=None, method="kernel_shared", kernel_sessions=value)
    with patch.object(run_evaluation, "MethodPipeline", pipeline):
        with pytest.raises(Stop):
            orchestrator._run_method()
    assert seen == [value]
