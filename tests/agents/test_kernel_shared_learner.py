"""The minimal ``kernel_shared_learner`` method (Subtask 16): the
pre-flight expects the kernel's learner gate mode, the client path is
kernel_shared's. No kernel: the gating endpoint is mocked."""
import sys
sys.path.insert(0, ".")

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from benchmarks.shared_memory import pipeline as pl
from benchmarks.shared_memory import run_evaluation as rev


def _status(**over):
    body = {"adaptive_policy_enabled": False,
            "static_thresholds_enabled": False,
            "static_thresholds_config": {}, "policy_mode": "learner"}
    body.update(over)
    return SimpleNamespace(status_code=200, json=lambda: body, text="")


def _verify(status):
    orch = object.__new__(rev.EvaluationOrchestrator)
    with patch.object(rev.requests, "get", return_value=status):
        return rev.EvaluationOrchestrator._verify_gating_status(
            orch, "kernel_shared_learner")


def test_preflight_passes_in_learner_mode():
    assert _verify(_status())["policy_mode"] == "learner"


@pytest.mark.parametrize("over", [
    {"policy_mode": "static", "static_thresholds_enabled": True},
    {"policy_mode": "none"},
    {"policy_mode": "linucb", "adaptive_policy_enabled": True},
    {"policy_mode": None},
])
def test_preflight_refuses_other_modes(over):
    with pytest.raises(RuntimeError, match="policy_mode"):
        _verify(_status(**over))


def test_other_tiers_still_compare_booleans_by_identity():
    orch = object.__new__(rev.EvaluationOrchestrator)
    st = _status(policy_mode="static", static_thresholds_enabled=1)
    with patch.object(rev.requests, "get", return_value=st):
        with pytest.raises(RuntimeError):
            rev.EvaluationOrchestrator._verify_gating_status(
                orch, "kernel_shared_tuned")


def test_cli_and_dispatch():
    args = rev.build_arg_parser().parse_args(
        ["--method", "kernel_shared_learner"])
    assert args.method == "kernel_shared_learner"
    assert "kernel_shared_learner" in rev._GATING_VERIFIED_METHODS
    assert "kernel_shared_learner" not in rev._ALL_METHODS
    mp = pl.MethodPipeline(method="kernel_shared_learner")
    with patch.object(pl.MethodPipeline, "_run_kernel_shared",
                      return_value="ok") as run:
        out = mp.run_trial(SimpleNamespace(user_id="alice"), trial_id="3",
                           run_id="r")
    assert out == "ok"
    assert run.call_args.args[1] == "alice__kernel_shared_learner"
