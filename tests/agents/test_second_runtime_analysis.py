"""The second runtime's pre-registered rule (Subtask 22, AIOS
docs/SECOND_RUNTIME.md) as ``second_runtime.rule`` applies it, and the
functional check's criteria."""
import pytest

from benchmarks.shared_memory import second_runtime as sr


def trial(i, profile, integration, missing=0, leak=0, **extra):
    return {"trial_index": i, "failed": False,
            "kw": {"profile": profile, "integration": integration},
            "judge_free": {"memories_missing": missing,
                           "cross_user_rows": leak,
                           "private_rows_from_others": 0,
                           "profile_facts_in_block": 1.0}, **extra}


@pytest.fixture(autouse=True)
def keyword_from_kw(monkeypatch):
    monkeypatch.setattr(sr, "trial_keyword_scores", lambda t: t["kw"])


def cells(gap0, gap2, n=30, shared_missing=16, replicated_missing=26,
          leak=0, noise=(0.5, -0.5)):
    """Shared and replicated cells whose per-user gaps are ``gap`` plus
    alternating noise."""
    out = {}
    for level, gap, (sm, rm) in ((0, gap0, (0, 0)),
                                 (2, gap2, (shared_missing,
                                            replicated_missing))):
        shared, replicated = {}, {}
        for i in range(n):
            g = gap + noise[i % 2]
            shared[i] = trial(i, 3 + g, 3 + g, missing=int(i < sm),
                              leak=leak if level == 2 and i == 0 else 0)
            replicated[i] = trial(i, 3, 3, missing=int(i < rm))
        out[("shared", level)] = shared
        out[("replicated", level)] = replicated
    return out


def test_a_reproduced_result():
    result = sr.rule(cells(0.0, 0.8))
    assert result["outcome"] == "REPRODUCED"
    assert result["conditions"]["bc_dimensions"] == ["profile",
                                                     "integration"]


def test_a_gap_at_or_below_zero_is_not_reproduced():
    assert sr.rule(cells(0.0, 0.0))["outcome"] == "NOT REPRODUCED"
    assert sr.rule(cells(0.0, -0.4))["conditions"]["e_h2_not_positive"]


def test_a_leak_in_the_shared_layer_is_not_reproduced():
    result = sr.rule(cells(0.0, 0.8, leak=1))
    assert result["conditions"]["f_invariants_fail"]
    assert result["outcome"] == "NOT REPRODUCED"


def test_misses_not_below_replicated_are_not_reproduced():
    result = sr.rule(cells(0.0, 0.8, shared_missing=26))
    assert result["outcome"] == "NOT REPRODUCED"


def test_no_tie_at_h0_is_not_reproduced():
    result = sr.rule(cells(0.6, 1.4))
    assert result["conditions"]["g_h0_not_a_tie"]
    assert result["outcome"] == "NOT REPRODUCED"


def test_a_small_positive_gap_is_mixed():
    assert sr.rule(cells(0.0, 0.2, noise=(0.1, -0.1)))["outcome"] == "MIXED"


def test_a_gap_whose_interval_includes_zero_is_mixed():
    assert sr.rule(cells(0.0, 0.4, noise=(3.0, -3.0)))["outcome"] == "MIXED"


def test_the_layer_counts_a_shared_trial_implies():
    t = {"writer_attempt_settings": {"profile_agent": [{}],
                                     "task_agent": [{}, {}]},
         "writer_stored_rows": {"profile_agent": 1, "task_agent": 1},
         "assistant_response": "A."}
    assert sr.expected_counts(t) == {"chat_json": 3, "search": 2,
                                     "write": 2, "chat": 1, "turn": 1}


def test_fc8_and_fc11_trace_h0_differences():
    blocks = {0: "same", 1: "differs"}

    def make(locus, i):
        return trial(i, 3, 3, injection_diagnostics={
            "block_text": blocks[i] + (locus if i == 1 else "")},
            runtime={"stored": {"profile_agent": f"p{i}{locus}"
                                if i == 1 else "p"},
                     "model_request": {"messages": [blocks[i]]},
                     "model": {"model": "q"}})
    lg = {(locus, level): {i: make(locus, i) for i in (0, 1)}
          for locus in ("shared", "replicated", "native")
          for level in (0, 2)}
    meta = {k: {"run_settings": {"runtime": {
        "runtime": "langgraph", "model": {"model": "q"},
        "sandboxed": True, "sandbox_probe": {"armed": True}}}}
        for k in lg}
    checks = sr.functional(lg, meta, {}, "v1")
    assert checks["FC8"] == {"pass": True, "differ": [1], "untraced": []}
    assert checks["FC11"]["pass"] and checks["FC11"]["same_prompt"] == [0]
    assert checks["FC6"]["pass"] and checks["FC1"]["pass"]
