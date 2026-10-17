"""Unit tests for the mem0_default pipeline path.

Since Cerebrum ``6255bee`` mem0_default is the private-memory baseline:
it runs the same three-agent ``AgentPipeline`` as kernel_shared with
``share_memory=False`` (agents write ``sharing_policy="private"``), and
does not construct a ``mem0.Memory`` client. These tests cover that
path. No test here sends a request to the kernel: ``AgentPipeline``
is mocked, or the HTTP transport is patched to fail.
"""

import sys
sys.path.insert(0, ".")

from unittest.mock import patch

import requests

from benchmarks.shared_memory.pipeline import (
    AgentPipeline,
    MethodPipeline,
    PipelineResult,
)
from benchmarks.shared_memory.models import (
    SyntheticProfile,
    SyntheticTaskContext,
    SyntheticTrialData,
)


def _make_trial_data():
    """Return a minimal SyntheticTrialData for testing."""
    return SyntheticTrialData(
        profile=SyntheticProfile(
            user_name="Eve Davis",
            preferred_tools=["jupyter", "pandas"],
            preferred_language="Python",
            response_style="analytical",
        ),
        task_context=SyntheticTaskContext(
            current_project="ML pipeline",
            active_experiment="feature engineering",
            goals=["improve model accuracy", "reduce training time"],
            blockers=["data quality issues"],
            next_steps=["clean the dataset", "run cross-validation"],
        ),
        follow_up_query="How do I handle missing values in my dataset?",
        user_id="eve_davis",
    )


def _pipeline_result():
    return PipelineResult(
        profile_result={}, task_result={}, assistant_result={},
        assistant_response="mocked response", latency_seconds=0.1,
    )


class _Recorder:
    """Records AgentPipeline construction and run_trial calls.

    ``init`` / ``run`` are plain functions (not bound methods) so they
    bind to the AgentPipeline instance when patched onto the class.
    """

    def __init__(self):
        self.share_memory = []
        self.calls = []
        rec = self

        def init(pipeline_self, share_memory, assistant_llms=None):
            rec.share_memory.append(share_memory)
            pipeline_self.share_memory = share_memory
            pipeline_self.assistant_llms = assistant_llms
            pipeline_self._run_model = None

        def run(pipeline_self, td, trial_id=None, run_id=None):
            rec.calls.append(
                {"user_id": td.user_id, "trial_id": trial_id,
                 "run_id": run_id}
            )
            return _pipeline_result()

        self.init = init
        self.run = run


def _run_with_recorder(method="mem0_default", trial_id="7", run_id="run-x"):
    rec = _Recorder()
    pipeline = MethodPipeline(method=method)
    with patch.object(AgentPipeline, "__init__", rec.init), \
            patch.object(AgentPipeline, "run_trial", rec.run):
        result = pipeline.run_trial(
            _make_trial_data(), trial_id=trial_id, run_id=run_id,
        )
    return rec, result


def test_uses_private_agent_pipeline_once():
    """mem0_default runs one AgentPipeline with share_memory=False."""
    rec, _ = _run_with_recorder()
    assert rec.share_memory == [False]
    assert len(rec.calls) == 1


def test_scopes_user_id_and_labels_result():
    """The trial is scoped to ``{user}__mem0_default`` and labeled."""
    rec, result = _run_with_recorder()
    assert rec.calls[0]["user_id"] == "eve_davis__mem0_default"
    assert result.method == "mem0_default"
    assert result.scoped_user_id == "eve_davis__mem0_default"


def test_threads_trial_id_and_run_id():
    """trial_id and run_id reach AgentPipeline.run_trial, as for
    kernel_shared, so the kernel's episode events carry them. (Before
    the fix mem0_default dropped both.)"""
    rec, _ = _run_with_recorder(trial_id="7", run_id="run-x")
    assert rec.calls[0]["trial_id"] == "7"
    assert rec.calls[0]["run_id"] == "run-x"


def test_matches_kernel_shared_call_shape():
    """mem0_default and kernel_shared differ only in share_memory and
    the method suffix of the scoped user_id."""
    rec_m, _ = _run_with_recorder("mem0_default")
    rec_k, _ = _run_with_recorder("kernel_shared")
    assert rec_k.share_memory == [True]

    def base(calls):
        return [{**c, "user_id": c["user_id"].split("__")[0]} for c in calls]

    assert base(rec_m.calls) == base(rec_k.calls)


def test_retrieved_context_count_not_set():
    """retrieved_context_count counts external-baseline context chunks;
    like every kernel tier, mem0_default leaves it None."""
    _, result = _run_with_recorder()
    assert result.retrieved_context_count is None


def test_does_not_construct_mem0_client():
    """The direct Mem0 client of the pre-6255bee baseline is gone."""
    with patch("mem0.Memory") as mock_memory:
        _run_with_recorder()
    mock_memory.assert_not_called()


def test_transport_failure_does_not_fail_trial():
    """With the kernel unreachable, the agents catch the error, the
    assistant still runs and a result is returned."""
    pipeline = MethodPipeline(method="mem0_default")
    assistant_calls = []

    def counting_run(self_agent, task_input):
        assistant_calls.append(task_input)
        return {"agent_name": "assistant_agent", "result": "ok", "rounds": 1}

    def refuse(*args, **kwargs):
        raise requests.exceptions.ConnectionError("kernel unreachable")

    with patch("requests.post", side_effect=refuse), \
            patch("requests.get", side_effect=refuse), \
            patch(
                "benchmarks.shared_memory.pipeline.AssistantAgent.run",
                counting_run,
            ):
        result = pipeline._run_mem0_default(
            _make_trial_data(), "eve_davis__mem0_default",
        )

    assert result is not None
    assert result.method == "mem0_default"
    assert result.assistant_response == "ok"
    assert len(assistant_calls) == 1
    assert result.retrieved_context_count is None
