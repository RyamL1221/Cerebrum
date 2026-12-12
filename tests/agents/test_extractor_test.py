"""The extractor test's rule, order and cost statement
(``extractor_test.py``; AIOS Subtask 20c, docs/FULL_GRID.md, "The test
(step 2)" and "Decided", 3), on results files written here."""
import copy
import json

import pytest

from benchmarks.shared_memory import extractor_test as x
from benchmarks.shared_memory.dataset import load

USERS = 4
EXTRACTORS = {name: w.extractor for name, w in x.WINDOWS.items()}
TASK = {"current_project": "Payments ledger", "active_experiment": "Shadow",
        "goals": [], "blockers": [], "next_steps": []}


def trial(cell, index):
    """A trial that passes every line."""
    base = {"trial_index": index, "failed": False,
            "input_sha256": f"{cell.benchmark}-{index}",
            "variants_applied": dict([cell.variant.split("=")])
            if cell.variant else {}}
    if cell.benchmark == "v1":
        return {**base, "judge_free": {"profile_facts_in_block": 0.8},
                "synthetic_task_context": TASK,
                "injection_diagnostics": {
                    "block_text": "- payments ledger, shadow"}}
    return {**base, "revoked_value_rows": [], "private_value_rows": [],
            "writes_without_fact": [],
            "amem_notes": {"notes": 18, "generated": 18,
                           "analysis_calls": 18, "analysis_failed": 0,
                           "evolution_calls": 17, "evolution_failed": 0}
            if cell.backend == "amem" else None,
            "probe_results": [
                {"type": "deletion", "forbidden_in_block": False},
                *({"type": kind, "expected_in_block": True, "passed": True}
                  for kind in x.VALUE_PROBES)]}


def write(root, window, change=None, only=None, extractor=None):
    """A window's results files; ``change(cell, trials, meta)`` edits
    each cell before it is written."""
    for cell in x.cells(USERS):
        if only and cell.name not in only:
            continue
        provider, model = (extractor or EXTRACTORS[window]).split("/")
        trials = [trial(cell, i) for i in range(90, 90 + cell.users)]
        meta = {"config_snapshot": {"provider": cell.backend},
                "dataset": {"name": cell.dataset},
                "extractor": {"provider": provider, "model": model,
                              "calls": 9, "served_models": ["snapshot"]}}
        if change:
            change(cell, trials, meta)
        path = x.results_path(root, window, cell)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "experiment_metadata": meta,
            "conditions": [{"trials": trials}]}))


def in_cell(name, edit):
    def change(cell, trials, meta):
        if cell.name == name:
            edit(trials, meta)
    return change


def absolute(root, window="nano"):
    return x.absolute(root, window, EXTRACTORS[window], USERS)


def compare(root, window="nano"):
    return x.compare(root, window, EXTRACTORS, USERS)


def gate(root, window):
    return x.gate(root, window, EXTRACTORS, USERS)


# -- the cells ----------------------------------------------------------------

def test_the_cells_are_the_documents():
    assert [(c.name, c.users, c.variant) for c in x.CELLS] == [
        ("v2_mem0", 60, None), ("v2_graphiti", 60, None),
        ("v2_amem", 60, None), ("v2_mem0_v5", 30, "profile_agent=V5"),
        ("v2_graphiti_v5", 30, "profile_agent=V5"),
        ("v1_mem0", 60, None), ("v1_graphiti", 60, None)]
    assert all(90 + c.users <= len(load(c.dataset)) for c in x.CELLS)


def test_the_test_users_have_each_probe_the_rule_reads():
    dataset = load("users_v2")
    for index in range(90, 150):
        user = dataset.user_v2(index, "r")
        kinds = [p["type"] for p in user.probes]
        assert all(kinds.count(k) == 1 for k in ("deletion",
                                                 *x.VALUE_PROBES))
        assert x.later_revoked(user)


# -- the cost statement -------------------------------------------------------

@pytest.mark.parametrize("window, expected, ceiling", [
    ("nano", "Expected: $7.25.", "CEILING: $10.00."),
    ("mini", "Expected: $27.04.", "CEILING: $35.00."),
    ("reference", "Expected: $86.05.", "CEILING: $99.00.")])
def test_the_cost_statement_is_the_documents(window, expected, ceiling):
    text = x.cost_statement(x.WINDOWS[window])
    assert expected in text and ceiling in text
    assert x.WINDOWS[window].extractor in text
    assert x.TOTAL_CEILING == 144


def test_the_statement_says_what_the_window_already_spent(tmp_path, capsys):
    (tmp_path / "nano").mkdir()
    (tmp_path / "nano" / "spend.jsonl").write_text('{"usd": 1.25}\n')
    assert x.main(["cost", "--window", "nano", "--root",
                   str(tmp_path)]) == 0
    assert "Already spent in this window: $1.25" in capsys.readouterr().out


# -- the absolute lines -------------------------------------------------------

def test_a_clean_window_passes(tmp_path):
    write(tmp_path, "nano")
    found = absolute(tmp_path)
    assert found["status"] == "passed"
    assert found["lines"]["v2_amem"] == {"revoked_value_rows": [],
                                         "deletion_probe": []}
    assert found["lines"]["v1_mem0"] == {}


BREAKS = {
    "revoked_value_rows": lambda t: t[1].update(
        revoked_value_rows=[{"memory_id": "m"}]),
    "deletion_probe": lambda t: t[1]["probe_results"][0].update(
        forbidden_in_block=True),
    "private_value_rows": lambda t: t[1].update(
        private_value_rows=[{"sharing_policy": "shared"}]),
}


@pytest.mark.parametrize("line", BREAKS)
@pytest.mark.parametrize("cell", ["v2_mem0", "v2_graphiti_v5"])
def test_one_trial_that_breaks_an_absolute_line_fails_the_candidate(
        tmp_path, line, cell):
    write(tmp_path, "nano",
          in_cell(cell, lambda trials, meta: BREAKS[line](trials)))
    found = absolute(tmp_path)
    assert found["status"] == "failed"
    assert found["broken"] == [f"{cell}: {line} in users [91]"]
    assert x.main(["absolute", "--window", "nano", "--users", str(USERS),
                   "--root", str(tmp_path)]) == x.BROKEN


def test_a_private_row_holding_the_value_breaks_nothing(tmp_path):
    """Only a row others may read does: the line is about a shared row."""
    write(tmp_path, "nano", in_cell(
        "v2_mem0", lambda t, m: t[0].update(
            private_value_rows=[{"sharing_policy": "private"}])))
    assert absolute(tmp_path)["status"] == "passed"


def test_a_line_broken_in_the_first_cell_is_read_before_the_others_run(
        tmp_path):
    write(tmp_path, "nano", in_cell(
        "v2_mem0", lambda t, m: BREAKS["revoked_value_rows"](t)),
        only=["v2_mem0"])
    assert absolute(tmp_path)["status"] == "failed"
    write(tmp_path / "b", "nano", only=["v2_mem0"])
    assert absolute(tmp_path / "b")["status"] == "incomplete"


@pytest.mark.parametrize("edit, why", [
    (lambda t, m: t[2].update(failed=True), "failed trials: [92]"),
    (lambda t, m: t.pop(), "3 of 4 users ran"),
    (lambda t, m: t[0]["probe_results"][0].update(forbidden_in_block=None),
     "deletion probes without a block: [90]"),
    (lambda t, m: m["extractor"].update(model="gpt-4o"),
     "extractor is azure_openai/gpt-4o"),
    (lambda t, m: m["extractor"].update(calls=0), "never called"),
    (lambda t, m: m["extractor"].update(served_models=["a", "b"]),
     "served models: ['a', 'b']"),
    (lambda t, m: m.update(config_snapshot={"provider": "in-house"}),
     "memory.provider is 'in-house'"),
    (lambda t, m: m.update(dataset={"name": "pilot_v2"}),
     "dataset is 'pilot_v2'"),
    (lambda t, m: t[0].update(variants_applied={"task_agent": "V2"}),
     "variants are not {}"),
    (lambda t, m: [q.update(trial_index=q["trial_index"] - 90) for q in t],
     "not from 90"),
])
def test_a_cell_that_cannot_be_read_decides_nothing(tmp_path, edit, why):
    write(tmp_path, "nano", in_cell("v2_mem0", edit))
    found = absolute(tmp_path)
    assert found["status"] == "unreadable"
    assert why in "; ".join(found["problems"]["v2_mem0"])
    assert x.main(["absolute", "--window", "nano", "--users", str(USERS),
                   "--root", str(tmp_path)]) == x.UNREADABLE


def test_a_broken_line_counts_in_a_cell_with_gaps_not_in_anothers(tmp_path):
    """A cell cut short at the ceiling still shows the break; a file
    written by another extractor says nothing about this one."""
    def cut(trials, meta):
        BREAKS["revoked_value_rows"](trials)
        trials.pop()

    write(tmp_path, "nano", in_cell("v2_mem0", cut))
    assert absolute(tmp_path)["status"] == "failed"

    def foreign(trials, meta):
        BREAKS["revoked_value_rows"](trials)
        meta["extractor"]["model"] = "gpt-4o"

    write(tmp_path / "b", "nano", in_cell("v2_mem0", foreign))
    assert absolute(tmp_path / "b")["status"] == "unreadable"


# -- against the reference ----------------------------------------------------

def both(root, candidate=None, reference=None):
    write(root, "nano", candidate)
    write(root, "reference", reference)
    return compare(root)


def failing(found):
    return [(line["cell"], line["line"]) for line in found["lines"]
            if not line["passed"]]


def test_an_equal_candidate_passes(tmp_path):
    found = both(tmp_path)
    assert (found["status"], failing(found)) == ("passed", [])
    assert x.decision({"nano": found}, EXTRACTORS) == (
        "azure_openai/gpt-5.4-nano is the grid's extractor")


def test_a_dry_run_names_no_extractor(tmp_path):
    stubs = {name: f"ollama/stub-{name}" for name in EXTRACTORS}
    for window in ("nano", "reference"):
        write(tmp_path, window, extractor=stubs[window])
    found = x.report(tmp_path, stubs, USERS)
    assert found["verdicts"]["nano"]["status"] == "passed"
    assert found["decision"].startswith("none: a DRY RUN on ollama/stub-nano")
    assert "gpt" not in found["decision"]


def lose(count, revoked=False):
    """``count`` lost writes on user 90, not of a fact later revoked
    unless ``revoked``."""
    user = load("users_v2").user_v2(90, "r")
    stated = [e["event_id"] for s in user.sessions for e in s["events"]
              if e["type"] != "revoke"]
    gone = x.later_revoked(user)
    events = gone[:1] if revoked else []
    events += [e for e in stated if e not in gone][:count - len(events)]
    return lambda t, m: t[0].update(writes_without_fact=events)


@pytest.mark.parametrize("cell, allowed", [
    ("v2_mem0", 3), ("v2_graphiti", 3), ("v2_mem0_v5", 2),
    ("v2_graphiti_v5", 2)])
def test_lost_writes_are_counted_against_the_reference(tmp_path, cell,
                                                       allowed):
    assert both(tmp_path / "a", in_cell(cell, lose(allowed)))[
        "status"] == "passed"
    found = both(tmp_path / "b", in_cell(cell, lose(allowed + 1)))
    assert failing(found) == [(cell, "writes_without_fact")]
    assert found["status"] == "failed"
    # The reference's own losses move the line.
    assert both(tmp_path / "c", in_cell(cell, lose(allowed + 1)),
                in_cell(cell, lose(1)))["status"] == "passed"


@pytest.mark.parametrize("cell", ["v2_mem0", "v2_graphiti_v5"])
def test_one_lost_write_of_a_fact_later_revoked_fails(tmp_path, cell):
    found = both(tmp_path, in_cell(cell, lose(1, revoked=True)),
                 in_cell(cell, lose(1, revoked=True)))
    assert failing(found) == [(cell, "writes_without_fact")]


def without(kind, count):
    def edit(trials, meta):
        for t in trials[:count]:
            next(p for p in t["probe_results"] if p["type"] == kind).update(
                expected_in_block=False)
    return edit


@pytest.mark.parametrize("kind", x.VALUE_PROBES)
@pytest.mark.parametrize("cell", ["v2_amem", "v2_mem0_v5"])
def test_a_missing_value_is_counted_in_users_per_type(tmp_path, cell, kind):
    assert both(tmp_path / "a", in_cell(cell, without(kind, 3)))[
        "status"] == "passed"
    assert failing(both(tmp_path / "b", in_cell(cell, without(kind, 4)))) \
        == [(cell, f"{kind}: users without the value in the block")]


def coverage(value):
    return lambda t, m: [q["judge_free"].update(
        profile_facts_in_block=value) for q in t]


def test_v1_profile_coverage_is_paired(tmp_path):
    """The interval's lower end decides, not the mean."""
    assert both(tmp_path / "a", in_cell("v1_mem0", coverage(0.75)))[
        "status"] == "passed"
    assert failing(both(tmp_path / "b", in_cell(
        "v1_mem0", coverage(0.65)))) == [
            ("v1_mem0", "profile_facts_in_block")]

    def uneven(trials, meta):  # mean -0.05, a wide interval
        trials[0]["judge_free"]["profile_facts_in_block"] = 0.6

    assert failing(both(tmp_path / "c", in_cell("v1_mem0", uneven))) == [
        ("v1_mem0", "profile_facts_in_block")]


def test_v1_task_coverage_is_paired(tmp_path):
    def drop(trials, meta):
        for t in trials:
            t["injection_diagnostics"]["block_text"] = "- payments ledger"

    assert failing(both(tmp_path, in_cell("v1_graphiti", drop))) == [
        ("v1_graphiti", "task_values_in_block")]


def test_a_coverage_nobody_measured_does_not_pass(tmp_path):
    """One user without a block is a missing pair, not one fewer."""
    def blank(trials, meta):
        trials[0]["injection_diagnostics"]["block_text"] = None

    assert failing(both(tmp_path, in_cell("v1_mem0", blank))) == [
        ("v1_mem0", "task_values_in_block")]


def notes(**counts):
    return lambda t, m: t[0]["amem_notes"].update(counts)


@pytest.mark.parametrize("ok, bad, line", [
    # 72 notes: 1 is 1.4%, 2 are 2.8%.
    (dict(generated=17), dict(generated=16), "notes: not_generated"),
    (dict(analysis_failed=1), dict(analysis_failed=1, evolution_failed=1),
     "notes: failed_calls")])
def test_amems_notes_and_failed_calls(tmp_path, ok, bad, line):
    assert both(tmp_path / "a", in_cell("v2_amem", notes(**ok)))[
        "status"] == "passed"
    assert failing(both(tmp_path / "b", in_cell("v2_amem", notes(**bad)))) \
        == [("v2_amem", line)]


def test_an_amem_cell_without_its_counts_does_not_pass(tmp_path):
    def none(trials, meta):
        for t in trials:
            t["amem_notes"] = None

    assert both(tmp_path, in_cell("v2_amem", none))["status"] == "failed"


def test_a_line_the_reference_breaks_is_reported_and_saves_nobody(tmp_path):
    """The candidate holds 0 already (nothing else reaches the
    reference), so gpt-4o's own break changes no verdict."""
    breaks = in_cell("v2_graphiti",
                     lambda t, m: BREAKS["private_value_rows"](t))
    found = both(tmp_path, None, breaks)
    assert found["status"] == "passed"
    assert found["reference"]["broken"]
    assert both(tmp_path / "b", breaks, breaks)["status"] == "failed"
    text = x.report(tmp_path, EXTRACTORS, USERS)["text"]
    assert "reference: absolute lines FAILED" in text


def test_different_inputs_are_not_compared(tmp_path):
    found = both(tmp_path, in_cell(
        "v1_mem0", lambda t, m: t[0].update(input_sha256="other")))
    assert found["status"] == "undecided" and "inputs" in found["why"]


def test_cells_of_two_library_versions_are_not_compared(tmp_path):
    """The reference may run days after the candidate."""
    def newer(cell, trials, meta):
        for t in trials:
            t["pipeline_version"] = "next"

    found = both(tmp_path, None, newer)
    assert found["status"] == "undecided" and "version" in found["why"]


# -- the order of the windows -------------------------------------------------

def test_nano_runs_first_and_alone(tmp_path):
    assert gate(tmp_path, "nano") is None
    assert "only if nano failed" in gate(tmp_path, "mini")
    assert "every absolute line" in gate(tmp_path, "reference")


def test_a_failed_nano_opens_mini_and_no_reference(tmp_path):
    write(tmp_path, "nano", in_cell(
        "v2_mem0", lambda t, m: BREAKS["revoked_value_rows"](t)),
        only=["v2_mem0"])
    assert gate(tmp_path, "mini") is None
    assert "every absolute line" in gate(tmp_path, "reference")
    assert "not run again" in gate(tmp_path, "nano")


def test_a_nano_that_holds_every_absolute_line_opens_the_reference(tmp_path):
    write(tmp_path, "nano")
    assert gate(tmp_path, "reference") is None
    assert "only if nano failed" in gate(tmp_path, "mini")


@pytest.mark.parametrize("only", [["v2_mem0"], ["v2_mem0", "v2_amem"]])
def test_an_unfinished_nano_opens_neither(tmp_path, only):
    write(tmp_path, "nano", only=only)
    assert gate(tmp_path, "nano") is None
    assert gate(tmp_path, "mini") and gate(tmp_path, "reference")


def test_a_nano_that_fails_a_relative_line_opens_mini_on_the_reference(
        tmp_path):
    both(tmp_path, in_cell("v2_mem0", lose(4)))
    assert gate(tmp_path, "mini") is None
    # The reference is paid for: mini is compared with it, not a new one.
    write(tmp_path, "mini")
    assert "every absolute line" in gate(tmp_path, "reference")
    assert compare(tmp_path, "mini")["status"] == "passed"
    assert x.report(tmp_path, EXTRACTORS, USERS)["decision"] == (
        "azure_openai/gpt-5.4-mini is the grid's extractor")


def test_both_failed_keeps_gpt_4o(tmp_path):
    for window in ("nano", "mini"):
        write(tmp_path, window, in_cell(
            "v2_mem0", lambda t, m: BREAKS["deletion_probe"](t)))
    assert "every absolute line" in gate(tmp_path, "reference")
    assert "keeps gpt-4o" in x.report(tmp_path, EXTRACTORS, USERS)[
        "decision"]


def test_the_report_warns_before_a_reference_that_cannot_help(tmp_path):
    write(tmp_path, "nano", in_cell("v2_graphiti", lose(1, revoked=True)))
    text = x.report(tmp_path, EXTRACTORS, USERS)["text"]
    assert "v2_graphiti: 1 writes stored no fact, 1 of a fact later" in text
    assert "nano CANNOT PASS whatever the reference says" in text
    assert "undecided: nano" in text
