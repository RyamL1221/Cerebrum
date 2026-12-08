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


def test_b_and_c_must_hold_on_the_same_dimension(monkeypatch):
    """(b) on Profile only and (c) on Integration only is MIXED: the
    rule asks for both on one dimension."""
    lg = cells(0.0, 0.8)
    # Integration: a gap at H = 2 below the margin; its DiD still > 0.
    for level, delta in ((0, -0.5), (2, 0.1)):
        for i, t in lg[("shared", level)].items():
            t["kw"]["integration"] = 3 + delta + (0.05 if i % 2 else -0.05)
    # Profile: a gap at H = 2 that does not grow from H = 0.
    for i, t in lg[("shared", 0)].items():
        t["kw"]["profile"] = 3 + 0.9 + (0.05 if i % 2 else -0.05)
    result = sr.rule(lg)
    assert result["conditions"]["b_dimensions"] == ["profile"]
    assert result["conditions"]["bc_dimensions"] == []
    # (a) fails too here (Profile at H = 0): NOT REPRODUCED by (g).
    assert result["outcome"] == "NOT REPRODUCED"


def test_an_incomplete_tree_is_an_error_not_an_outcome():
    lg = cells(0.0, 0.8)
    with pytest.raises(sr.Incomplete):
        sr.check_complete(lg, 30, "LangGraph")  # no native cell
    for level in (0, 2):
        lg[("native", level)] = dict(lg[("replicated", level)])
    sr.check_complete(lg, 30, "LangGraph")
    lg[("shared", 2)][3] = {**lg[("shared", 2)][3], "failed": True}
    with pytest.raises(sr.Incomplete):
        sr.check_complete(lg, 30, "LangGraph")
    del lg[("shared", 0)][5]
    with pytest.raises(sr.Incomplete):
        sr.check_complete(lg, 30, "LangGraph")


def _functional_tree():
    def make(locus, level, i, missing=0):
        return trial(
            i, 3, 3, missing=missing, pipeline_version="v1",
            variants_applied={}, variants_not_applied={},
            writer_attempt_settings={"profile_agent": [{}],
                                     "task_agent": [{}]},
            writer_stored_rows={"profile_agent": 1, "task_agent": 1},
            assistant_response="A.",
            injection_diagnostics={"block_text": "b", "after_cap": 2,
                                   "after_threshold": 2},
            runtime={"layer_counts": {"chat_json": 2, "search": 2,
                                      "write": 2, "chat": 1, "turn": 1},
                     "model_request": {"m": 1}, "stored": {"p": "x"},
                     "model": {"model": "q"}})
    lg = {(locus, level): {i: make(locus, level, i) for i in range(2)}
          for locus in sr.LOCI for level in sr.LEVELS}
    meta = {k: {"run_settings": {"runtime": {
        "runtime": "langgraph", "model": {"model": "q"},
        "sandboxed": True, "sandbox_probe": {"armed": True}}}}
        for k in lg}
    import copy
    return lg, meta, copy.deepcopy(lg)


def test_the_functional_check_passes_a_tree_that_agrees():
    lg, meta, november = _functional_tree()
    checks = sr.functional(lg, meta, november, "v1")
    assert all(c["pass"] for c in checks.values()), {
        k: v for k, v in checks.items() if not v["pass"]}


def test_fc4_fc5_fc7_and_fc9_fail_on_their_own_faults():
    lg, meta, november = _functional_tree()
    assert not sr.functional(lg, meta, november, "v2")["FC4"]["pass"]
    lg[("shared", 2)][1]["runtime"]["layer_counts"]["write"] = 1
    assert not sr.functional(lg, meta, november, "v1")["FC5"]["pass"]
    lg, meta, november = _functional_tree()
    lg[("replicated", 2)][0]["judge_free"]["memories_missing"] = 1
    checks = sr.functional(lg, meta, november, "v1")
    assert not checks["FC7"]["pass"] and not checks["FC9"]["pass"]
    lg, meta, november = _functional_tree()
    lg[("replicated", 2)][1]["injection_diagnostics"]["after_cap"] = 1
    assert not sr.functional(lg, meta, november, "v1")["FC9"]["pass"]
    # A missing reference fails FC7 and FC9; it is not a pass.
    checks = sr.functional(lg, meta, {}, "v1")
    assert not checks["FC7"]["pass"] and not checks["FC9"]["pass"]


def test_an_error_answer_is_a_failed_trial():
    lg = cells(0.0, 0.8)
    for level in (0, 2):
        lg[("native", level)] = dict(lg[("replicated", level)])
    lg[("shared", 2)][4] = {**lg[("shared", 2)][4],
                            "assistant_response": "Error: layer down"}
    with pytest.raises(sr.Incomplete):
        sr.check_complete(lg, 30, "LangGraph")


def test_a_failed_reference_trial_does_not_cover_fc7():
    lg, meta, november = _functional_tree()
    november[("shared", 2)][1]["failed"] = True
    assert not sr.functional(lg, meta, november, "v1")["FC7"]["pass"]


def test_the_reported_measures():
    lg = cells(0.0, 0.8)
    for level in (0, 2):
        lg[("native", level)] = dict(lg[("replicated", level)])
    for cell in lg.values():
        for t in cell.values():
            t.update(latency_seconds=2.0,
                     token_usage={"prompt_tokens": 10,
                                  "completion_tokens": 3},
                     embedding_tokens={"calls": 6},
                     injection_diagnostics={"tokens_estimated": 50})
    result = sr.report(lg, {}, {}, {})
    means = result["cell_means"]["langgraph"]["shared_h2"]
    assert (means["latency_seconds"], means["assistant_prompt_tokens"],
            means["embedding_calls"], means["block_tokens"]) == (
                2.0, 10, 6, 50)
    assert "did" in result["shared_minus_native"]["profile"]
    assert "leak_rate_h2" in result["rule"]["invariants"]["shared"]
    assert "H2 − H0" in sr.markdown(result)


def test_a_writers_error_is_a_failed_trial():
    """A shared writer's caught error (the layer raised after a valid
    extraction) leaves its answer in the trial's runtime record."""
    lg = cells(0.0, 0.8)
    for level in (0, 2):
        lg[("native", level)] = dict(lg[("replicated", level)])
    lg[("shared", 0)][2] = {**lg[("shared", 0)][2], "runtime": {
        "stored": {"profile_agent": "Error: layer down",
                   "task_agent": "I work on X."}}}
    with pytest.raises(sr.Incomplete):
        sr.check_complete(lg, 30, "LangGraph")


# -- Mutation survivors pinned (rule 6) --------------------------------

def test_an_exact_tie_at_h0_is_a_tie():
    """D03: identical blocks can give every user a zero gap: [0, 0]
    includes 0."""
    result = sr.rule(cells(0.0, 0.8, noise=(0.0, 0.0)))
    assert result["conditions"]["a_h0_tie"]
    assert result["outcome"] == "REPRODUCED"


def test_a_gap_of_exactly_the_margin_is_enough():
    """D05: the rule's 'at least +0.25'."""
    result = sr.rule(cells(0.0, 0.25, noise=(0.05, -0.05)))
    assert result["conditions"]["b_dimensions"] == ["profile",
                                                    "integration"]


def test_a_private_row_from_another_agent_is_a_leak():
    """D10."""
    t = trial(0, 3, 3)
    t["judge_free"]["private_rows_from_others"] = 1
    assert sr.leaks(t)


def test_extra_users_are_incomplete():
    """D01: the users are exactly 0 .. N-1."""
    lg = cells(0.0, 0.8, n=31)
    for level in (0, 2):
        lg[("native", level)] = dict(lg[("replicated", level)])
    with pytest.raises(sr.Incomplete):
        sr.check_complete(lg, 30, "LangGraph")


def test_fc4_reads_no_version_from_the_native_cells():
    """D15: native agents run no library and record none."""
    lg, meta, november = _functional_tree()
    for level in sr.LEVELS:
        for t in lg[("native", level)].values():
            t["pipeline_version"] = None
    assert sr.functional(lg, meta, november, "v1")["FC4"]["pass"]


def test_fc9_compares_h2_only():
    """D17: what a variant moves is read at H = 2; an H = 0 row that
    differs from November's (no variant runs there) is FC7's and FC8's
    business, not FC9's."""
    lg, meta, november = _functional_tree()
    lg[("shared", 0)][0]["injection_diagnostics"]["block_format"] = "x"
    assert sr.functional(lg, meta, november, "v1")["FC9"]["pass"]
    lg[("shared", 2)][0]["injection_diagnostics"]["block_format"] = "x"
    assert not sr.functional(lg, meta, november, "v1")["FC9"]["pass"]


def test_fc11_flags_a_different_prompt_under_the_same_block():
    """D18."""
    lg, meta, november = _functional_tree()
    lg[("replicated", 0)][1]["runtime"]["model_request"] = {"m": 2}
    checks = sr.functional(lg, meta, november, "v1")
    assert not checks["FC11"]["pass"]
    assert checks["FC11"]["different_prompt"] == [1]


def test_a_judge_of_a_subset_is_scored_on_its_users():
    """The second judge scores the grid's fixed subset only: its judged
    gaps are over those users, not dropped for the others."""
    lg = cells(0.0, 0.8, n=6, shared_missing=0, replicated_missing=0)
    for (locus, level), cell in lg.items():
        for i, t in cell.items():
            if i in (1, 3):
                base = 4.0 if locus == "shared" and level == 2 else 3.0
                t["judges"] = {"second": {"llm": {
                    "profile": base, "integration": base}}}
    result = sr.judged(lg, "second")
    assert result["profile"]["h2"]["n"] == 2
    assert result["profile"]["h2"]["mean"] == 1.0
    assert result["integration"]["did"]["mean"] == 1.0
