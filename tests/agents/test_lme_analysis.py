"""The LongMemEval run's analysis (NeurIPS Subtask 21): the exact
interval, the power, the pre-registered rule and the calibration's
threshold."""
import json

import pytest
from scipy.stats import binomtest

from benchmarks.shared_memory import lme_analysis as la
from benchmarks.shared_memory import lme_schedule


@pytest.mark.parametrize("b,c", [(9, 1), (12, 3), (15, 5), (10, 10),
                                 (3, 0), (0, 4), (21, 9), (10, 3)])
def test_the_interval_agrees_with_the_exact_mcnemar_test(b, c):
    lo, hi = la.exact_interval(b, c, 210)
    p = binomtest(b, b + c, 0.5).pvalue
    assert (lo > 0 or hi < 0) == (p < 0.05)
    assert lo <= (b - c) / 210 <= hi


def test_no_discordant_question_gives_zero():
    assert la.exact_interval(0, 0, 210) == (0.0, 0.0)
    assert la.paired({1: True, 2: False}, {1: True, 2: False})["mean"] == 0


def test_power_reproduces_step_1s_table():
    assert la.power(120, 0.16, 0.06) == pytest.approx(0.58, abs=0.01)
    assert la.power(210, 0.16, 0.06) == pytest.approx(0.86, abs=0.01)
    assert la.power(240, 0.16, 0.06) == pytest.approx(0.90, abs=0.01)


def _cell(cell, h, labels, lost=None, leak=None, digest="d", block=None):
    results = []
    for t, v in labels.items():
        results.append({
            "trial": t, "question_id": f"q{t}", "question_type":
            "multi-session", "answer": "yes" if v else "no",
            "failure": None, "stored": {"digest": digest},
            "measures": {"block_sha256": (block or {}).get(t, f"b{t}"),
                         "evidence_lost": bool((lost or {}).get(t)),
                         "evidence_in_block": not (lost or {}).get(t),
                         "leak": bool((leak or {}).get(t))}})
    return {"format": "lme-results/1", "cell": cell, "h": h,
            "complete": True, "failed_trials": [], "results": results}


def _world(n=210, wins=20, losses=2, h0_disc=(2, 2), leak=None,
           block=None):
    """Cells and labels: at H = 2 the kernel wins ``wins`` questions and
    loses ``losses``; at H = 0 ``h0_disc`` discordant each way."""
    k0 = {t: t % 2 == 0 for t in range(n)}
    r0 = dict(k0)
    for t in range(h0_disc[0]):
        k0[t], r0[t] = True, False
    for t in range(h0_disc[0], sum(h0_disc)):
        k0[t], r0[t] = False, True
    k2 = {t: False for t in range(n)}
    r2 = dict(k2)
    for t in range(wins):
        k2[t] = True
    for t in range(wins, wins + losses):
        r2[t] = True
    lost_r = {t: True for t in range(wins)}
    cells = {"kernel_h0": _cell("kernel", 0, k0, leak=leak),
             "replicated_h0": _cell("replicated", 0, r0, block=block),
             "kernel_h2": _cell("kernel", 2, k2),
             "replicated_h2": _cell("replicated", 2, r2, lost=lost_r)}
    labels = {"kernel_h0": k0, "replicated_h0": r0, "kernel_h2": k2,
              "replicated_h2": r2}
    return cells, labels


def test_supported():
    out = la.rule(*_world())
    assert out["outcome"] == "SUPPORTED", out


def test_mixed_when_the_difference_is_small():
    out = la.rule(*_world(wins=9, losses=2))  # +0.033, below +0.05
    assert out["outcome"] == "MIXED" and not out["clauses"]["b"]


def test_not_supported_on_a_leak_or_an_untraced_block():
    out = la.rule(*_world(leak={5: True}))
    assert out["outcome"] == "NOT SUPPORTED" and out["clauses"]["e"]
    out = la.rule(*_world(block={3: "other"}))
    assert out["outcome"] == "NOT SUPPORTED" and out["clauses"]["f"]
    assert out["h0_block_tie"]["untraced"] == [3]
    out = la.rule(*_world(wins=2, losses=3))
    assert out["outcome"] == "NOT SUPPORTED" and out["clauses"]["d"]


def test_a_block_difference_with_different_rows_is_traced():
    cells, labels = _world(block={3: "other"})
    cells["replicated_h0"]["results"][3]["stored"]["digest"] = "x"
    out = la.rule(cells, labels)
    assert out["h0_block_tie"]["traced"] == [3]
    assert out["outcome"] == "SUPPORTED"


def test_an_incomplete_cell_is_refused():
    cells, labels = _world()
    cells["kernel_h2"]["complete"] = False
    with pytest.raises(ValueError):
        la.rule(cells, labels)


def _calibration(acc_m, acc_n, reach, n=40):
    k = {t: t < acc_m * n for t in range(n)}
    m = {t: t < acc_n * n for t in range(n)}
    lost = {t: t >= reach * n for t in range(n)}
    kernel = _cell("kernel", 0, k, lost=lost)
    nomem = _cell("no_memory", 0, m)
    for body in (kernel, nomem):
        body["role"] = "calibration"
    return kernel, nomem, k, m


def test_the_calibration_goes_on_or_stops():
    out = la.calibration(*_calibration(0.6, 0.2, 0.75), s=33 / 210)
    assert out["decision"] == "GO ON"
    assert out["g"] == pytest.approx(0.4) and out["f"] == 0.75
    assert out["gap"] == pytest.approx(33 / 210 * 0.4)
    assert 0 < out["power"]["210"] < out["power"]["240"] < 1
    assert la.calibration(*_calibration(0.4, 0.2, 0.9),
                          s=0.157)["decision"] == "STOP"
    assert la.calibration(*_calibration(0.8, 0.2, 0.45),
                          s=0.157)["decision"] == "STOP"


def test_s_is_the_committed_schedules():
    schedule = json.loads(lme_schedule.PATH.read_text())
    assert la.s_share(schedule) == (33, 210)


# -- the 240: the extension's cells merged with the scored ones (R3) ----------

def _file(tmp_path, name, trials, **over):
    body = _cell("kernel", 0, {t: t % 2 == 0 for t in trials})
    body.update({"role": "scored", "run_id": name, "wall_seconds": 10.0,
                 "commits": {"harness": "h", "kernel": "k"},
                 "derived_sha256": "dd", "settings": {"k": 10},
                 "decoding": {"temperature": 0.0}, "schedule": {"s": 1},
                 "local_models": {"digest": "q"}, "num_ctx": 16384,
                 "assistant_llms": [{"name": "qwen"}],
                 "kernel_sessions": True,
                 "trials": list(trials)})
    body.update(over)
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps(body))
    return path


def test_a_cells_two_files_are_merged(tmp_path):
    a = _file(tmp_path, "a", range(3))
    b = _file(tmp_path, "b", (250, 251), role="extension")
    cells = la.load_cells([a, b])
    body = cells["kernel_h0"]
    assert [r["trial"] for r in body["results"]] == [0, 1, 2, 250, 251]
    assert la.complete(body) and body["wall_seconds"] == 20.0
    assert [p["role"] for p in body["parts"]] == ["scored", "extension"]
    assert body["role"] == "scored+extension"
    assert body["trials"] == [0, 1, 2, 250, 251]


@pytest.mark.parametrize("over", [
    {"commits": {"harness": "h2", "kernel": "k"}},
    {"derived_sha256": "other"}, {"settings": {"k": 5}},
    {"decoding": {"temperature": 1.0}}, {"schedule": {"s": 2}},
    {"local_models": {"digest": "other"}}, {"num_ctx": 2048},
    {"assistant_llms": [{"name": "other"}]}, {"kernel_sessions": False},
    {"role": "calibration"}])
def test_files_from_different_runs_are_not_merged(tmp_path, over):
    a = _file(tmp_path, "a", range(3))
    b = _file(tmp_path, "b", (250,), **over)
    with pytest.raises(ValueError):
        la.load_cells([a, b])


def test_a_trial_in_two_files_is_refused(tmp_path):
    a = _file(tmp_path, "a", range(3))
    b = _file(tmp_path, "b", (2, 250))
    with pytest.raises(ValueError):
        la.load_cells([a, b])


def test_an_incomplete_part_leaves_the_cell_incomplete(tmp_path):
    a = _file(tmp_path, "a", range(3))
    b = _file(tmp_path, "b", (250,), failed_trials=[250])
    assert not la.complete(la.load_cells([a, b])["kernel_h0"])


def _labels_file(path, rows):
    path.write_text("".join(json.dumps(
        {"key": k, "label": v, "judge": "primary"}) + "\n"
        for k, v in rows.items()))
    return path


def test_labels_are_read_from_several_files(tmp_path):
    from benchmarks.shared_memory import lme_judge
    a = _file(tmp_path, "a", range(2))
    b = _file(tmp_path, "b", (250,), role="extension")
    cells = la.load_cells([a, b])
    key = lambda t: lme_judge.item_key(f"q{t}", "yes" if t % 2 == 0
                                       else "no")
    p1 = _labels_file(tmp_path / "l1.jsonl", {key(0): True, key(1): False})
    p2 = _labels_file(tmp_path / "l2.jsonl", {key(250): True})
    labels = la._labels([p1, p2], cells)
    assert labels["kernel_h0"] == {0: True, 1: False, 250: True}
    p3 = _labels_file(tmp_path / "l3.jsonl", {key(0): False})
    with pytest.raises(ValueError):
        la._labels([p1, p3], cells)


def test_agreement_is_pooled_over_the_distinct_answers():
    primary = {"a": {"label": True}, "b": {"label": False},
               "c": {"label": True}, "d": {"label": False},
               "f": {"label": True}}
    other = {"a": {"label": True}, "b": {"label": True},
             "c": {"label": True}, "d": {"label": False},
             "e": {"label": True}}
    out = la.agreement(primary, other)
    assert out["n"] == 4 and out["equal"] == 0.75
    assert out["kappa"] == pytest.approx(0.5)


def test_a_missing_label_file_is_refused(tmp_path):
    """A judge's labels absent from one window would drop that window's
    trials from the rule without a word (the review's finding)."""
    p1 = _labels_file(tmp_path / "l1.jsonl", {"k": True})
    with pytest.raises(FileNotFoundError):
        la.read_labels([p1, tmp_path / "absent.jsonl"])


# -- the sensitivity analysis beside the rule at 240 --------------------------
# (AIOS docs/EXTERNAL_BENCHMARK.md, "The extension's cells": defined
# before any label of an extension answer.)

def test_sensitivity_drops_the_lid_closed_questions_and_bounds_them():
    cells, labels = _world(n=240, wins=14, losses=2)   # b 14, c 2 at H = 2
    k2, r2 = labels["kernel_h2"], labels["replicated_h2"]
    # trials 0..13: kernel only; 14, 15: replicated only; the rest: both
    # wrong.  The lid-closed set holds a kernel win (0), a replicated win
    # (14) and a concordant question (100).
    out = la.sensitivity(labels, lid_closed=[0, 14, 100],
                         same_prompt=[("kernel_h0", "replicated_h0", 3),
                                      ("kernel_h2", "replicated_h2", 0)])
    assert out["lid_closed"] == [0, 14, 100]
    judged = out["as_judged"]
    assert (judged["n"], judged["b"], judged["c"]) == (240, 14, 2)
    assert judged["clause_b"] is True              # 12 net of 240 = 0.05
    without = out["without"]
    assert (without["n"], without["b"], without["c"]) == (237, 13, 1)
    assert without["clause_b"] is True             # 12 of 237 > 0.05
    worst = out["all_correct"]    # the three replicated answers correct
    # trial 0: kernel right, now concordant (b - 1); 14 unchanged;
    # 100: kernel wrong, replicated right (c + 1).
    assert (worst["n"], worst["b"], worst["c"]) == (240, 13, 3)
    assert worst["clause_b"] is False              # 10 net of 240
    best = out["all_incorrect"]   # the three replicated answers wrong
    # trial 0 unchanged; 14: replicated no longer right (c - 1); 100 same.
    assert (best["n"], best["b"], best["c"]) == (240, 14, 1)
    assert best["clause_b"] is True
    pairs = out["same_prompt_pairs"]
    assert pairs == [
        {"first": "kernel_h0", "second": "replicated_h0", "trial": 3,
         "labels": [labels["kernel_h0"][3], labels["replicated_h0"][3]],
         "split": labels["kernel_h0"][3] != labels["replicated_h0"][3]},
        {"first": "kernel_h2", "second": "replicated_h2", "trial": 0,
         "labels": [True, False], "split": True}]
    # the labels handed in are not changed
    assert (k2[0], r2[0], r2[14], r2[100]) == (True, False, True, False)


def test_sensitivity_refuses_an_unlabelled_or_unknown_question():
    cells, labels = _world(n=240)
    with pytest.raises(ValueError):
        la.sensitivity(labels, lid_closed=[999], same_prompt=[])
    labels["replicated_h2"][5] = None
    with pytest.raises(ValueError):
        la.sensitivity(labels, lid_closed=[5], same_prompt=[])


@pytest.mark.parametrize("wins, losses", [(14, 2), (11, 0), (9, 2),
                                          (12, 0), (20, 8), (3, 5)])
def test_sensitivitys_clause_is_the_rules(wins, losses):
    cells, labels = _world(n=240, wins=wins, losses=losses)
    out = la.sensitivity(labels, lid_closed=[], same_prompt=[])
    assert out["as_judged"]["clause_b"] == la.rule(cells, labels)[
        "clauses"]["b"]
    assert out["without"] == out["as_judged"] == out["all_correct"] \
        == out["all_incorrect"]


def test_the_command_line_has_no_power_command():
    """`power` was offered and fell through to the rule (the review,
    2026-12-11): the power is the function `power`, not a command."""
    with pytest.raises(SystemExit):
        la.main(["power"])


# --- from the mutation run (2026-12-11) ------------------------------------
# Each test below fails on a change that, re-run on the recorded cells
# and labels, would move a reported number or outcome.

def test_no_discordant_h0_question_satisfies_clause_a():
    """Every recorded H = 0 comparison had b = c = 0: the interval is
    [0, 0], which includes 0 (a strict test would turn the 240's
    SUPPORTED into NOT SUPPORTED)."""
    out = la.rule(*_world(h0_disc=(0, 0)))
    assert out["h0"]["lo"] == out["h0"]["hi"] == 0
    assert out["clauses"]["a"] and out["outcome"] == "SUPPORTED"


def test_the_wilson_and_paired_t_intervals():
    assert la.wilson(5, 10) == pytest.approx((0.2366, 0.7634), abs=1e-4)
    out = la.paired_t([0, 0, 1, 1])  # the sample standard deviation
    assert (out["lo"], out["hi"]) == pytest.approx((-0.41870, 1.41870),
                                                   abs=1e-4)


def test_the_reported_tables():
    cells, labels = _world()
    for r in cells["kernel_h0"]["results"]:
        r["measures"].update(tokens_estimated=100, prompt_tokens=500)
    labels["native_h0"] = {t: False for t in labels["kernel_h0"]}
    out = la.reported(cells, labels, {})
    ms = out["by_type_h2"]["multi-session"]  # kernel - replicated
    assert (ms["b"], ms["c"]) == (20, 2)
    ev = out["by_evidence"]["kernel_h0"]
    assert set(ev) == {"in_block"} and ev["in_block"]["n"] == 210
    knm = out["kernel_minus_native_h0"]  # kernel - native
    assert knm["c"] == 0 and knm["b"] == sum(labels["kernel_h0"].values())
    assert out["blocks"]["kernel_h0"]["tokens_mean"] == 100


def test_each_types_accuracy_is_over_that_types_questions():
    body = _cell("kernel", 0, {0: True, 1: False, 2: True})
    body["results"][2]["question_type"] = "knowledge-update"
    acc = la.reported({"kernel_h0": body},
                      {"kernel_h0": {0: True, 1: False, 2: True}},
                      {})["accuracy"]["kernel_h0"]
    assert acc["multi-session"]["acc"] == 0.5
    assert acc["knowledge-update"]["acc"] == 1.0
