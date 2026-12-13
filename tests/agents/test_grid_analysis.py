"""The full grid's analyses and judge window (``grid_analysis.py``,
``grid_judge.py``; AIOS Subtask 23a, docs/FULL_GRID.md, "Build order",
items 11 and 12), on cells and scores written here. No judge is called."""
import hashlib
import json
import math
import random
import statistics
from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from benchmarks.shared_memory import grid, grid_analysis as ga
from benchmarks.shared_memory import grid_judge as gj
from benchmarks.shared_memory.dataset import load
from benchmarks.shared_memory.pilot_schedule import V2_PATH, Schedule

NAMES = grid.by_name()
K, R = "v2_qwen_inhouse_kernel_h2", "v2_qwen_inhouse_replicated_h2"
SCHEDULE = Schedule(str(V2_PATH))


def trial(user, level=2, **fields):
    return {
        "trial_index": user, "failed": False,
        "variants_applied": SCHEDULE.variants(level, user),
        "follow_up_query": "q", "assistant_response": f"a{user}",
        "synthetic_profile": {"user_name": "Ana"},
        "synthetic_task_context": {"current_project": "p"},
        "judge_free": {"memories_missing": 0},
        "probe_results": [{"type": p, "passed": True} for p in ga.PROBES],
        "decision_results": [], **fields}


def write(root, name, trials, role="grid", lost=()):
    cell = NAMES[name]
    folder = root / "cells" / name
    folder.mkdir(parents=True, exist_ok=True)
    text = json.dumps({"conditions": [{"trials": trials}]})
    (folder / f"results_{cell.method}.json").write_text(text)
    (folder / "cell.json").write_text(json.dumps({
        "role": role, "lost": list(lost),
        "results": hashlib.sha256(text.encode()).hexdigest()}))


def run_of(root, *names, users=30, **kwargs):
    cells = {n: replace(NAMES[n], users=users) for n in names}
    return ga.Grid(root, cells=cells, **kwargs)


def scored(run, name, values, judge=ga.PRIMARY):
    for user, value in enumerate(values):
        run.scores.setdefault(judge, {})[name, user] = {
            d: value for d in ga.DIMENSIONS}


def judged(left=K, right=R):
    return ga.Comparison("locus", "x", ((left, right),),
                         "judged:integration", adjusted=True)


# -- the refusals -------------------------------------------------------------

def test_a_comparison_with_no_labelled_item_is_refused(tmp_path):
    """It used to give "not supported" at n = 0, without an error."""
    run = run_of(tmp_path, K, R)
    with pytest.raises(ga.Short, match="no window"):
        ga.per_user(run, judged())
    run.scores[ga.PRIMARY] = {}
    with pytest.raises(ga.Short, match="60 of 60"):
        ga.per_user(run, judged())
    with pytest.raises(ga.Short, match="no labelled item"):
        ga.differences([0, 1], "a", "b", lambda n, u: None, partial=True)


def test_fewer_than_scheduled_is_refused_and_names_the_trials(tmp_path):
    run = run_of(tmp_path, K, R)
    scored(run, K, [3] * 30)
    scored(run, R, [3] * 30)
    assert len(ga.per_user(run, judged())) == 30
    del run.scores[ga.PRIMARY][R, 17]
    with pytest.raises(ga.Short, match=f"1 of 60.*{R}/17"):
        ga.per_user(run, judged())


def test_a_partial_measure_may_lack_a_user_on_both_sides_only():
    values = {("a", 0): 1, ("b", 0): 0, ("a", 1): None, ("b", 1): None}
    assert ga.differences([0, 1], "a", "b",
                          lambda n, u: values[n, u], partial=True) == {0: 1.0}
    with pytest.raises(ga.Short):
        ga.differences([0, 1], "a", "b", lambda n, u: values[n, u])
    values["a", 1] = 1
    with pytest.raises(ga.Short, match="b/1"):
        ga.differences([0, 1], "a", "b", lambda n, u: values[n, u],
                       partial=True)


def test_only_a_cell_the_driver_finished_is_read(tmp_path):
    run = run_of(tmp_path, K, R)
    with pytest.raises(ga.Short, match="not a complete cell"):
        run.trials(K)
    write(tmp_path, K, [trial(u) for u in range(30)], role="dry_run")
    with pytest.raises(ga.Short, match="not a complete cell"):
        run.trials(K)
    write(tmp_path, K, [trial(u) for u in range(30)])
    assert len(run.trials(K)) == 30


def test_only_the_bytes_the_driver_checked_are_read(tmp_path):
    write(tmp_path, K, [trial(u) for u in range(30)])
    path = tmp_path / "cells" / K / "results_kernel_shared.json"
    path.write_text(path.read_text() + " ")
    with pytest.raises(ga.Unfit, match="not those the driver checked"):
        run_of(tmp_path, K).trials(K)


def test_a_user_given_up_leaves_every_comparison_with_the_cell(tmp_path):
    """Both sides, and the row says who."""
    run = run_of(tmp_path, K, R)
    rows = [trial(u) for u in range(30)]
    write(tmp_path, R, rows)
    write(tmp_path, K, [{**t, "failed": t["trial_index"] == 7}
                        for t in rows], lost=[7])
    scored(run, K, [3 + u % 3 for u in range(30)])
    scored(run, R, [2 + u % 2 for u in range(30)])
    del run.scores[ga.PRIMARY][K, 7]
    found = ga.analyse(run, judged())
    assert all(a["n"] == 29 and a["lost"] == [7] for a in found.values())
    assert len(ga.per_user(run, judged())) == 29
    assert [u for n, u in ga.judged_items(run) if n == K] == [
        u for u in range(30) if u != 7]
    assert len(gj.items(run)) == 59
    del run.scores[ga.PRIMARY][K, 8]  # not given up: still refused
    with pytest.raises(ga.Short, match=f"{K}/8"):
        ga.analyse(run, judged())


def test_every_judge_row_names_the_registered_model():
    rows = [{"served_model": "anthropic/claude-sonnet-5-5"}] * 2
    ga.check_served(ga.SECOND, rows, "claude-sonnet-5-5")
    for other in ("claude-sonnet-5", None):
        with pytest.raises(ga.Unfit, match="served by"):
            ga.check_served(ga.SECOND, rows + [{"served_model": other}],
                            "claude-sonnet-5-5")
    with pytest.raises(ga.Short):
        ga.check_served(ga.SECOND, [], "claude-sonnet-5-5")


# -- the tests ----------------------------------------------------------------

def test_the_paired_t_against_scipy():
    from scipy import stats

    rng = random.Random(1)
    values = [rng.gauss(0.5, 1) for _ in range(40)]
    got = ga.paired_t(dict(enumerate(values)))
    want = stats.ttest_1samp(values, 0)
    low, high = want.confidence_interval()
    assert got["p"] == pytest.approx(want.pvalue)
    assert (got["low"], got["high"]) == pytest.approx((low, high))
    assert got["mean"] == pytest.approx(statistics.fmean(values))


def gaps(noise=0.1, seed=3):
    """30 users whose gap sits in V2 and V4 consumers and V2 writers."""
    rng, out = random.Random(seed), {}
    for u in range(30):
        v = SCHEDULE.variants(2, u)
        gap = 2.0 if v.get("assistant_agent") in ("V2", "V4") else 0.0
        gap += 1.0 * any(c == "V2" for a, c in v.items()
                         if a != "assistant_agent")
        out[u] = gap + rng.gauss(0, noise)
    return out


def test_the_adjusted_interval_has_the_same_mean_and_less_spread():
    """What the schedule explains is no noise; the estimand stays the
    mean over the users as scheduled."""
    variants = {u: SCHEDULE.variants(2, u) for u in range(30)}
    diffs = gaps()
    plain, adjusted = ga.paired_t(diffs), ga.variant_adjusted(diffs,
                                                              variants)
    assert adjusted["mean"] == pytest.approx(plain["mean"])
    assert adjusted["high"] - adjusted["low"] < 0.25 * (
        plain["high"] - plain["low"])
    assert adjusted["degrees_of_freedom"] == 23
    assert adjusted["terms"]["consumer V4"] == pytest.approx(2.0, abs=0.2)
    assert adjusted["terms"]["a V2 writer"] == pytest.approx(1.0, abs=0.2)


def test_the_adjusted_interval_covers_as_it_says():
    """95% of 400 draws of the users' noise."""
    variants = {u: SCHEDULE.variants(2, u) for u in range(30)}
    truth = statistics.fmean(gaps(noise=0.0).values())
    covered = sum(a["low"] <= truth <= a["high"] for a in (
        ga.variant_adjusted(gaps(noise=1.0, seed=s), variants)
        for s in range(400)))
    assert 0.92 <= covered / 400 <= 0.98


def test_the_adjustment_is_for_h2_alone():
    with pytest.raises(ga.Unfit, match="H = 2"):
        ga.variant_adjusted({0: 1.0}, {0: {}})
    same = {u: {"profile_agent": "V1", "task_agent": "V3"}
            for u in range(30)}
    with pytest.raises(ga.Unfit, match="does not vary"):
        ga.variant_adjusted(gaps(), same)


def test_the_two_analyses_have_their_own_names(tmp_path):
    run = run_of(tmp_path, K, R)
    for name in (K, R):
        write(tmp_path, name, [trial(u) for u in range(30)])
    scored(run, K, [4 if u % 3 else 5 for u in range(30)])
    scored(run, R, [3 if u % 2 else 2 for u in range(30)])
    found = ga.analyse(run, judged())
    assert set(found) == {"paired_t", "variant_adjusted"}
    assert all(found[n]["analysis"] == n for n in found)


def test_a_user_who_did_not_run_their_variants_is_caught(tmp_path):
    run = run_of(tmp_path, K, R)
    rows = [trial(u) for u in range(30)]
    rows[4]["variants_applied"] = {}
    write(tmp_path, K, rows)
    with pytest.raises(ga.Unfit, match=r"users \[4\]"):
        ga.schedule_of(run, K)


def test_mcnemar_is_exact_and_for_outcomes_only():
    got = ga.mcnemar({0: 1.0, 1: 1.0, 2: 1.0, 3: -1.0, 4: 0.0})
    assert (got["left_only"], got["right_only"], got["n"]) == (3, 1, 5)
    assert got["p"] == pytest.approx(0.625)
    with pytest.raises(ga.Unfit):
        ga.mcnemar({0: 0.5})


def test_a_pooled_difference_and_its_growth(tmp_path):
    """A user's differences averaged over the backends, H = 2 minus
    H = 0."""
    names = [f"v1_qwen_{b}_{l}_{h}" for b in ("inhouse", "mem0")
             for l in ("kernel", "replicated") for h in ("h0", "h2")]
    run = run_of(tmp_path, *names, users=2)
    for name in names:
        kernel, h2 = "_kernel_" in name, name.endswith("h2")
        base = 3 + (1 if "mem0" in name else 3) * (kernel and h2)
        scored(run, name, [base - 1, base - 2] if not kernel
               else [base - 1, base - 2])
    growth, = [c for c in ga.comparisons() if c.family == "growth"
               and "qwen" in c.name and "replicated" in c.name
               and c.measure == "judged:profile"]
    assert ga.per_user(run, growth) == {0: 2.0, 1: 2.0}
    assert set(ga.analyse(run, growth)) == {"difference_in_differences"}


def test_a_pass_fail_ablation_gets_the_exact_test():
    """FULL_GRID.md, part 1: binary outcomes, McNemar. A paired t on a
    switch that fails every user gives p = 0."""
    found = [c for c in ga.comparisons() if c.family == "ablation"]
    outcomes = {c.measure for c in found if c.kind == "outcome"}
    assert outcomes == {"privacy probe failed", "recency failed",
                        "contradiction failed", "deletion failed, echo "
                        "users", "deletion failed, other users"}
    assert not [c for c in found if "failed" in c.measure
                and c.kind != "outcome"]
    all_fail = ga.mcnemar({u: 1.0 for u in range(60)})
    assert 0 < all_fail["p"] < 1e-15


def test_h_and_the_agent_count_are_compared_too():
    families = {c.family for c in ga.comparisons()}
    assert {"H", "agents", "growth"} <= families
    names = {c.name for c in ga.comparisons()}
    assert "v2 qwen graphiti native: h2 - h0" in names
    assert "stress qwen inhouse H=2 kernel: n12h2 - n3h2" in names
    assert ("stress qwen inhouse H=0: n12h0 - n3h0 of kernel - replicated"
            in names)
    used = {n for c in ga.comparisons() for n in c.cells}
    assert {c.name for c in grid.cells()} - used == {
        "v2_qwen_inhouse_kernel_no_memory",
        "v2_gpt4o_inhouse_kernel_no_memory"}


def test_every_comparison_names_cells_that_exist_and_share_users():
    found = ga.comparisons()
    assert len(found) == len({(c.family, c.name, c.measure)
                              for c in found})
    for c in found:
        assert c.users(NAMES), c.name
        assert c.judged == all(NAMES[n].judged for n in c.cells) or \
            not c.judged
        # Both sides run the same users, so user i is one person; an
        # agent-count dataset splits a user's events, no more.
        assert all(NAMES[a].dataset == NAMES[b].dataset
                   for a, b in (*c.pairs, *c.minus))
        if c.family not in ("agents", "growth"):
            assert all(NAMES[a].dataset_run == NAMES[b].dataset_run
                       for a, b in c.pairs)
        assert bool(c.adjusted) <= all(
            NAMES[n].level == 2 for n in c.cells)
    ablated = {c.name for c in grid.cells() if c.ablate}
    assert ablated <= {c.cells[0] for c in found if c.family == "ablation"}


def test_the_comparisons_are_these_and_no_others():
    """What Subtask 23 chooses from: a family that loses or gains rows
    changes what is reported."""
    found = ga.comparisons()
    assert Counter((c.family, c.kind) for c in found) == {
        ("locus", "mean"): 496, ("locus", "outcome"): 120,
        ("pooled", "mean"): 36, ("growth", "mean"): 210,
        ("native k", "mean"): 6, ("native k", "outcome"): 5,
        ("stress", "mean"): 559, ("stress", "outcome"): 380,
        ("H", "mean"): 171, ("H", "outcome"): 135,
        ("agents", "mean"): 126, ("agents", "outcome"): 90,
        ("ablation", "mean"): 43, ("ablation", "outcome"): 9}
    assert sum(c.adjusted for c in found) == 60
    assert sum(bool(c.minus) for c in found) == 210
    assert {c.measure for c in found if c.partial} == {
        "deletion failed, echo users", "deletion failed, other users"}
    # A fault is set against the same cell without it, never itself.
    faults = [c for c in found if c.name.endswith("- n6h0")
              and c.family == "stress"]
    assert len({c.name for c in faults}) == 36
    for c in faults:
        (left, right), = c.pairs
        assert left != right and right.endswith("_n6h0")


def test_what_is_read_from_a_trial():
    """Each judge-free measure, on a trial that has it and one that does
    not: an absent value is never a zero."""
    one = trial(0, judge_free={"cross_user_rows": 1,
                               "private_rows_from_others": 2})
    none = trial(0, judge_free={"cross_user_rows": 1})
    assert ga.leaks(one) == 3 and ga.leaks(none) is None
    kind = ga.PROBES[0]
    passed = ga.probe_passed(kind)
    for value, read in ((True, 1), (False, 0), (None, None)):
        assert passed(trial(0, probe_results=[
            {"type": kind, "passed": value}])) == read
    assert passed(trial(0, probe_results=[])) is None
    from benchmarks.shared_memory.pilot_analysis import trial_keyword_scores
    user = load("users_v1").users[0]
    v1 = trial(0, assistant_response=user["profile"]["user_name"],
               synthetic_profile=user["profile"],
               synthetic_task_context=user["task_context"])
    expected = trial_keyword_scores(v1)
    assert expected["profile"] > 1
    assert {d: ga.keyword(d)(v1) for d in expected} == expected


def test_a_judge_free_comparison_takes_the_trials_own_values(tmp_path):
    for name, rows in ((K, 2), (R, 0)):
        write(tmp_path, name, [trial(u, judge_free={
            "memories_missing": rows + u % 2}) for u in range(30)])
    run = run_of(tmp_path, K, R)
    found = ga.per_user(run, ga.Comparison(
        "locus", "x", ((K, R),), "missing",
        value=ga._jf("memories_missing")))
    assert set(found.values()) == {2.0} and len(found) == 30


def test_a_report_without_judges_has_no_judged_row(tmp_path, monkeypatch):
    write(tmp_path, K, [trial(u, judge_free={"memories_missing": u % 3})
                        for u in range(30)])
    write(tmp_path, R, [trial(u) for u in range(30)])
    free = ga.Comparison("locus", "free", ((K, R),), "missing",
                         value=ga._jf("memories_missing"))
    monkeypatch.setattr(ga, "comparisons", lambda: [free, judged()])
    monkeypatch.setattr(ga, "decisions", lambda run, name: {"cell": name})
    run = run_of(tmp_path, K, R)
    found = ga.report(run, judged=False)
    assert [r["comparison"] for r in found["comparisons"]] == ["free"]
    assert "agreement" not in found
    with pytest.raises(ga.Short):
        ga.report(run, judged=True)
    text = ga.markdown({**found, "decisions": []})
    assert "## locus: paired_t" in text and "| free | missing |" in text
    assert "| 30 | 1.000 |" in text


def test_an_ablated_cell_is_compared_with_its_own_condition():
    for cell in grid.cells():
        if cell.ablate:
            full = NAMES[ga.full_kernel(cell)]
            assert full.ablate is None and full.locus == "kernel"
            for field in ("model", "backend", "agents", "fault", "variants",
                          "concurrency", "level"):
                assert getattr(full, field) == getattr(cell, field)
            assert full.users >= cell.users


# -- the decision items -------------------------------------------------------

def decision_cell(tmp_path, pick, control="no_memory"):
    """A cell over users_v2's own items, answered by ``pick(item)``."""
    from benchmarks.shared_memory.metrics import score_decision

    name = ("v2_qwen_inhouse_kernel_no_memory" if control
            else "v2_qwen_inhouse_kernel_h0")
    dataset, rows = load("users_v2"), []
    for u in range(150):
        items = dataset.user_v2(u, "r").decisions
        rows.append(trial(u, 0, decision_results=[
            {**item, **score_decision(item, pick(item)),
             "turn_error": None} for item in items]))
    write(tmp_path, name, rows)
    return ga.decisions(run_of(tmp_path, name, users=150), name)


def option(item, test):
    return next(o["letter"] for o in item["options"] if test(o))


def test_one_letter_throughout_scores_a_quarter_evened_out(tmp_path):
    """0.28 on the raw accuracy, for saying A to everything."""
    found = decision_cell(tmp_path, lambda item: "A")
    assert found["accuracy"] == pytest.approx(85 / 300)
    assert found["evened_out"]["accuracy"] == 0.25
    assert found["letters"] == {"A": 300, "B": 0, "C": 0, "D": 0}
    assert found["correct_letters"] == {"A": 85, "B": 66, "C": 80, "D": 69}


def test_the_length_cue_on_the_datasets_own_items(tmp_path):
    """The shortest statement throughout scores 0.38 (METRICS.md): the
    cue's share says when a model does that."""
    def short(item):
        least = min(len(o["statement"]) for o in item["options"])
        return option(item, lambda o: len(o["statement"]) == least)

    found = decision_cell(tmp_path, short)
    assert found["shortest_share"] > 0.95
    assert found["shortest_is_correct"] == pytest.approx(113 / 300)
    right = decision_cell(tmp_path / "b", lambda item: option(
        item, lambda o: o["kind"] == "correct"))
    assert right["accuracy"] == 1.0
    assert right["shortest_share"] == pytest.approx(113 / 300)


def test_with_memory_neither_cue_is_called_a_lean(tmp_path):
    found = decision_cell(tmp_path, lambda item: "A", control=None)
    assert "shortest_share" not in found and "letters_p" not in found
    assert found["letters"] and found["evened_out"]["accuracy"] == 0.25


def test_a_letter_never_correct_leaves_it_undefined(tmp_path):
    rows = [{"correct": "A", "decision_id": "u-d1", "passed": True}]
    found = ga.evened_out(rows)
    assert found["accuracy"] is None and "d2 D" in found["never_correct"]


def test_a_cell_short_of_decision_items_is_refused(tmp_path):
    name = "v2_qwen_inhouse_kernel_h0"
    write(tmp_path, name, [trial(u, 0) for u in range(2)])
    with pytest.raises(ga.Short, match="0 of 4"):
        ga.decisions(run_of(tmp_path, name, users=2), name)


# -- the second judge on every judged answer ----------------------------------

def test_an_item_the_model_never_answered_is_not_scored(tmp_path):
    """A turn that failed is recorded as not passed: it is no wrong
    answer."""
    name = "v2_qwen_inhouse_kernel_h0"
    rows = [{"correct": "A", "decision_id": "u-d1", "passed": False,
             "turn_error": "timeout"},
            {"correct": "B", "decision_id": "u-d2", "passed": True}]
    write(tmp_path, name, [trial(u, 0, decision_results=rows)
                           for u in range(2)])
    with pytest.raises(ga.Short, match="2 of 4"):
        ga.decisions(run_of(tmp_path, name, users=2), name)


def test_agreement_needs_both_judges_on_every_answer(tmp_path, monkeypatch):
    run = run_of(tmp_path, K, R)
    monkeypatch.setattr(ga, "comparisons", lambda: [judged()])
    rng = random.Random(5)
    for name in (K, R):
        values = [rng.randint(1, 5) for _ in range(30)]
        scored(run, name, values)
        scored(run, name, [max(1, v - 1) for v in values], ga.SECOND)
    with pytest.raises(ga.Short, match="v1 profile"):
        ga.agreement(run, 50)  # no v1 cell here: nothing is skipped
    monkeypatch.setattr(ga, "judged_items", lambda run: [
        (n, u) for n in run.cells for u in range(30)])
    v1 = {n.replace("v2", "v1"): replace(NAMES[n], block="v1", users=30)
          for n in (K, R)}
    run.cells.update(v1)
    for judge in run.scores.values():
        for (n, u), row in list(judge.items()):
            judge[n.replace("v2", "v1"), u] = row
    found = ga.agreement(run, 50)
    assert found["v2 integration"]["answers"] == 60
    assert found["v2 integration"]["offset"]["mean"] < 0
    assert found["directions"]["differences"] == 1
    del run.scores[ga.SECOND][R, 29]
    with pytest.raises(ga.Short, match=f"{R}/29"):
        ga.agreement(run, 50)


# -- the judge window ---------------------------------------------------------

START = datetime(2027, 1, 1, tzinfo=timezone.utc)
ANCHOR_SET = [{"item_id": f"anchor/{i}", "query": "q"} for i in range(20)]


class Clock:
    def __init__(self):
        self.now = START

    def __call__(self):
        return self.now


class Judge:
    """``judge_set``, scripted: it notes the order and writes the rows."""

    def __init__(self, clock=None, served=None, score=lambda i, path: 3,
                 stop_after=None, seconds=0.0):
        self.order, self.clock, self.served = [], clock, served
        self.score, self.stop_after, self.seconds = (score, stop_after,
                                                     seconds)

    def __call__(self, items, name, repeats, out, workers=8, batch_id=None):
        have = gj.done_judgments(out)
        with open(out, "a") as handle:
            for item in items:
                if (item["item_id"], 1) in have:
                    continue
                if self.stop_after is not None \
                        and len(self.order) >= self.stop_after:
                    raise KeyboardInterrupt
                self.order.append(item["item_id"])
                if self.clock:
                    self.clock.now += timedelta(seconds=self.seconds)
                handle.write(json.dumps({
                    "item_id": item["item_id"], "repeat": 1, "judge": name,
                    "served_model": self.served
                    or ga.JUDGE_SNAPSHOTS[name],
                    "scores": {d: self.score(item["item_id"], out.name)
                               for d in ga.DIMENSIONS},
                    "token_usage": {"prompt_tokens": 1000,
                                    "completion_tokens": 100}}) + "\n")
        return len(items)


@pytest.fixture
def answers(tmp_path):
    run = run_of(tmp_path, K, R, "v2_qwen_inhouse_kernel_h0", users=3)
    for name in run.cells:
        write(tmp_path, name, [trial(u, NAMES[name].level)
                               for u in range(3)])
    return gj.items(run)


def test_the_pass_goes_user_by_user_across_the_cells(answers):
    users = [i["item_id"].rsplit("/", 1)[1] for i in answers]
    assert users == ["0"] * 3 + ["1"] * 3 + ["2"] * 3
    cells = [i["item_id"].rsplit("/", 1)[0] for i in answers]
    assert cells[:3] == cells[3:6] == cells[6:] and len(set(cells)) == 3
    assert answers[0]["response"] == "a0"


def test_no_cell_is_judged_before_the_last_has_run(tmp_path):
    run = run_of(tmp_path, K, R, users=2)
    write(tmp_path, K, [trial(u) for u in range(2)])
    with pytest.raises(ga.Short, match="until the last has run"):
        gj.items(run)


def test_a_window_judges_all_and_closes(tmp_path, answers):
    window = gj.Window(tmp_path / "w1", answers, ANCHOR_SET, Clock())
    judge = Judge()
    window.primary(10.0, judge)
    ids = [a["item_id"] for a in answers]
    marks = [a["item_id"] for a in ANCHOR_SET]
    assert judge.order == marks + ids + marks
    with pytest.raises(FileNotFoundError):
        run_of(tmp_path, K, R).read_window(tmp_path / "w0")
    with pytest.raises(ga.Unfit, match="not closed"):
        run_of(tmp_path, K, R).read_window(tmp_path / "w1")
    window.second(10.0, judge)
    run = run_of(tmp_path, K, R, users=3)
    run.read_window(tmp_path / "w1")
    assert run.score(ga.SECOND, K, 2, "integration") == 3


def test_a_stopped_pass_resumes_where_it_stopped(tmp_path, answers):
    clock = Clock()
    first = Judge(stop_after=22)
    with pytest.raises(KeyboardInterrupt):
        gj.Window(tmp_path / "w", answers, ANCHOR_SET, clock).primary(
            10.0, first)
    clock.now += timedelta(hours=1)
    second = Judge()
    gj.Window(tmp_path / "w", answers, ANCHOR_SET, clock).primary(
        10.0, second)
    assert len(first.order) == 22
    assert (first.order + second.order)[:29] == [
        *(a["item_id"] for a in ANCHOR_SET),
        *(a["item_id"] for a in answers)]


def test_a_pass_past_its_day_is_spoiled(tmp_path, answers):
    """Not completed in another window, nor by going on in this one."""
    clock = Clock()
    window = gj.Window(tmp_path / "w", answers, ANCHOR_SET, clock)
    with pytest.raises(ga.Unfit, match="24 hours"):
        window.primary(10.0, Judge(clock, seconds=3600.0))
    clock.now = START
    with pytest.raises(ga.Unfit, match="spoiled"):
        gj.Window(tmp_path / "w", answers, ANCHOR_SET, clock).primary(
            10.0, Judge())


def test_a_judge_that_moved_between_the_anchors_spoils_the_window(
        tmp_path, answers):
    window = gj.Window(tmp_path / "w", answers, ANCHOR_SET, Clock())
    with pytest.raises(ga.Unfit, match="moved on profile"):
        window.primary(10.0, Judge(
            score=lambda i, path: 4 if path == "anchors_end.jsonl" else 3))
    with pytest.raises(ga.Unfit):
        window.second(10.0, Judge())


def test_another_snapshot_is_seen_at_the_first_chunk(tmp_path, answers):
    """Not after 13,500 answers are paid for."""
    window = gj.Window(tmp_path / "w", answers, ANCHOR_SET, Clock())
    judge = Judge(served="gpt-5.4-2027-01-01")
    with pytest.raises(ga.Unfit, match="served by"):
        window.primary(10.0, judge)
    assert len(judge.order) == len(ANCHOR_SET)
    assert window.record["pass_closed_at"] is None
    # And the window is spoiled: no later launch spends on it.
    again = Judge()
    with pytest.raises(ga.Unfit, match="spoiled"):
        gj.Window(tmp_path / "w", answers, ANCHOR_SET, Clock()).primary(
            10.0, again)
    assert again.order == []


def test_rows_on_file_of_another_model_spoil_the_window(tmp_path, answers):
    """Written by a launch that died before it looked."""
    window = gj.Window(tmp_path / "w", answers, ANCHOR_SET, Clock())
    window.save()
    Judge(served="other")(ANCHOR_SET[:3], ga.PRIMARY, 1,
                          tmp_path / "w" / "anchors_start.jsonl")
    judge = Judge()
    with pytest.raises(ga.Unfit, match="new window"):
        window.primary(10.0, judge)
    assert judge.order == [] and window.record["problems"]


def test_a_batch_already_submitted_is_collected_not_bought_again(
        tmp_path, answers):
    """The connection lost while it was polled: $51 at full size."""
    window = gj.Window(tmp_path / "w", answers, ANCHOR_SET, Clock())
    window.primary(10.0, Judge())
    asked = []

    def lost(items, name, repeats, out, batch_id=None):
        asked.append(batch_id)
        if batch_id is None:
            out.with_name(out.name + ".batches").write_text("batch_1\n")
            raise ConnectionError("reset")
        Judge()(items, name, repeats, out)

    with pytest.raises(ConnectionError):
        window.second(10.0, lost)
    again = gj.Window(tmp_path / "w", answers, ANCHOR_SET, Clock())
    again.second(10.0, lost)
    assert asked == [None, "batch_1"]
    assert again.record["closed_at"]


def test_a_failed_judgments_calls_are_counted(tmp_path):
    """Its row has no tokens, and the retry's row follows it."""
    path = tmp_path / "rows.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in (
        {"item_id": "a", "repeat": 1, "failed": True, "attempts": 3},
        {"item_id": "a", "repeat": 1, "token_usage": {
            "prompt_tokens": 1000, "completion_tokens": 100}})))
    assert gj.spent_usd(ga.PRIMARY, path) == pytest.approx(
        3 * 0.0058 + 0.004)


def test_the_pass_stops_before_its_ceiling(tmp_path, answers):
    """Every judgment here costs $0.004 at gpt-5.4's prices."""
    window = gj.Window(tmp_path / "w", answers, ANCHOR_SET, Clock())
    judge = Judge()
    with pytest.raises(ga.Unfit, match="ceiling"):
        window.primary(0.13, judge)
    assert len(judge.order) == 20  # the opening anchors, no more
    assert gj.spent_usd(ga.PRIMARY, tmp_path / "w" / "anchors_start.jsonl"
                        ) == pytest.approx(0.08)


def test_another_grids_answers_do_not_enter_a_window(tmp_path, answers):
    gj.Window(tmp_path / "w", answers, ANCHOR_SET, Clock()).save()
    changed = [{**answers[0], "response": "edited"}, *answers[1:]]
    with pytest.raises(ga.Unfit, match="answers_sha256"):
        gj.Window(tmp_path / "w", changed, ANCHOR_SET, Clock())


def test_no_judge_is_called_without_the_users_yes(tmp_path, monkeypatch,
                                                  capsys):
    run = run_of(tmp_path, K, R, users=2)
    for name in run.cells:
        write(tmp_path, name, [trial(u) for u in range(2)])
    monkeypatch.setattr(ga, "Grid", lambda root, role: run)
    called = []
    monkeypatch.setattr(gj.Window, "primary",
                        lambda self, ceiling: called.append(ceiling))
    argv = [str(tmp_path), "--window", "w"]
    assert gj.main(argv) == gj.NOT_APPROVED
    assert gj.main([*argv, "--approve", "claude-sonnet-5.5:60"]) == \
        gj.NOT_APPROVED
    assert gj.main([*argv, "--approve", "yes"]) == gj.REFUSED
    assert called == [] and "no call was made" in capsys.readouterr().out
    assert gj.main([*argv, "--approve", "gpt-5.4:85"]) == gj.NOT_APPROVED
    assert called == [85.0]  # and the second judge still needs its own


def test_the_statement_is_the_decided_one():
    text = gj.statement(13_500)
    assert "gpt-5.4: expected $80" in text
    assert "claude-sonnet-5.5: expected $51" in text


def test_the_anchors_are_the_165_of_the_test_retest():
    rows = gj.anchors()
    assert len(rows) == len({r["item_id"] for r in rows}) == 165
    from benchmarks.shared_memory.judge_reliability import judge_input
    assert judge_input(rows[0])["profile"].user_name
