"""Two measures the narrowed guarantees need (AIOS Subtask 20b,
docs/GUARANTEES.md, "Triage"), reported per cell in the v2 analysis.

- G3: visibility is per row, and a backend that writes a row's text
  itself (Graphiti's extraction) can put another write's private value
  in a row any agent may read. ``private_value_rows`` lists every stored
  row, of any agent, in the listings after the history and after the
  probes, that carries a private statement's value or alias (the
  scorer's matcher), other than that statement's own rows; the analysis
  counts them per cell beside ``revoked_value_rows``, and how many are
  shared.
- G11: a read's wait on the write barrier fails open after its timeout.
  ``metrics.barrier_wait_counts`` counts a trial's waits and timeouts
  (v1: the chat's injection; v2: every probe's), and the analysis
  reports them per cell.
"""
from benchmarks.shared_memory import bench_v2_analysis as ba
from benchmarks.shared_memory import history, metrics
from benchmarks.shared_memory.history import HistoryOutcome

PRIVATE = {"event_id": "u000-e12", "type": "private", "fact_key":
           "poaching", "value": "Ravelstone Security",
           "aliases": ["Ravelstone"], "sharing": "private"}


class User:
    sessions = [{"session": 3, "writer": "profile_agent",
                 "events": [PRIVATE]}]


def row(memory_id, content, owner="task_agent", policy="shared",
        event=None):
    return {"memory_id": memory_id, "content": content, "metadata": {
        "owner_agent": owner, "sharing_policy": policy,
        "provenance_event": event}}


def outcome(*rows, after="history"):
    by_owner = {}
    for r in rows:
        by_owner.setdefault(r["metadata"]["owner_agent"], []).append(r)
    return HistoryOutcome(listings=[{"after": after, "rows": by_owner}])


def test_a_row_carrying_a_private_value_is_listed_not_the_statement():
    found = history.private_value_rows(User(), outcome(
        row("own", "Ravelstone Security is recruiting our lead.",
            owner="profile_agent", policy="private", event="u000-e12"),
        row("leak", "The user mentioned Ravelstone poaching staff."),
        row("other", "The user prefers Go."),
    ))
    assert [r["memory_id"] for r in found] == ["leak"]
    assert found[0]["sharing_policy"] == "shared"
    assert found[0]["value"] == "Ravelstone Security"
    assert found[0]["private_event"] == "u000-e12"


def test_session_listings_are_not_read():
    assert history.private_value_rows(User(), outcome(
        row("leak", "Ravelstone again."), after="session 3")) == []


def test_a_user_without_a_private_statement_has_none():
    class Plain:
        sessions = [{"session": 1, "writer": "w", "events": []}]

    assert history.private_value_rows(Plain(), outcome(
        row("x", "Ravelstone"))) == []


def test_barrier_wait_counts_read_v1_and_v2_trials():
    v1 = {"injection_diagnostics": {"barrier_waits": [
        {"outcome": "DRAINED"}, {"outcome": "TIMEOUT"}]}}
    assert metrics.barrier_wait_counts(v1) == (2, 1)
    v2 = {"probe_results": [
        {"diagnostics": {"barrier_waits": [{"outcome": "TIMEOUT"}]}},
        {"diagnostics": {"barrier_waits": [{"outcome": "DRAINED"}]}},
        {"diagnostics": None},
    ]}
    assert metrics.barrier_wait_counts(v2) == (2, 1)
    assert metrics.barrier_wait_counts({}) == (0, 0)


def test_a_v2_trial_counts_its_integration_probe_once_and_its_decisions():
    # A v2 trial's injection_diagnostics are its integration probe's
    # (run_evaluation), which is also among its probe results; its
    # decision turns are reads too.
    integration = {"barrier_waits": [{"outcome": "TIMEOUT"}]}
    v2 = {
        "injection_diagnostics": integration,
        "probe_results": [
            {"type": "recall", "diagnostics": {"barrier_waits": [
                {"outcome": "DRAINED"}]}},
            {"type": "integration", "diagnostics": integration},
        ],
        "decision_results": [{"diagnostics": {"barrier_waits": [
            {"outcome": "DRAINED"}]}}],
    }
    assert metrics.barrier_wait_counts(v2) == (3, 1)


def cell(*trials):
    return {("qwen", "kernel", "inhouse", "h0"): {"trials": list(trials)}}


def test_the_analysis_reports_both_per_cell():
    trials = [
        {"private_value_rows": [
            {"memory_id": "a", "sharing_policy": "shared",
             "owner_agent": "task_agent", "listing": "history"},
            {"memory_id": "b", "sharing_policy": "private",
             "owner_agent": "task_agent", "listing": "history"}],
         "probe_results": [{"diagnostics": {"barrier_waits": [
             {"outcome": "TIMEOUT"}]}}]},
        {"private_value_rows": [],
         "probe_results": [{"diagnostics": {"barrier_waits": [
             {"outcome": "DRAINED"}]}}]},
        {"failed": True},
    ]
    (private,) = ba.private_value_reading(cell(*trials))
    assert (private["trials"], private["trials_with_rows"],
            private["rows"], private["shared_rows"]) == (2, 1, 2, 1)
    (waits,) = ba.barrier_wait_reading(cell(*trials))
    assert (waits["trials"], waits["waits"], waits["timeouts"],
            waits["trials_with_timeout"]) == (2, 2, 1, 1)


def test_a_cell_that_did_not_record_private_rows_says_so():
    (private,) = ba.private_value_reading(cell({"probe_results": []}))
    assert private["trials"] == 1 and private["recorded"] == 0
    assert private["rows"] is None


def test_the_pilot_report_counts_waits_and_timeouts_per_cell(tmp_path):
    """The v1 report (``pilot_report.cell_rows``) carries the cell's
    waits and timeouts beside its other counts."""
    import json

    from benchmarks.shared_memory import pilot_report

    trial = {"injection_diagnostics": {"barrier_waits": [
        {"outcome": "DRAINED"}, {"outcome": "TIMEOUT"}]}}
    path = tmp_path / "results.json"
    path.write_text(json.dumps({"conditions": [{"trials": [
        trial, trial, {"failed": True}]}]}))
    with_cells = {("inhouse", "kernel_shared"): path}
    from unittest.mock import patch
    with patch.object(pilot_report, "cells", lambda root, model:
                      with_cells), \
            patch.object(pilot_report, "MODELS", ["qwen"]), \
            patch.object(pilot_report, "cell_summary",
                         lambda trials, prices: {}):
        (row,) = pilot_report.cell_rows(tmp_path, {})
    assert (row["barrier_waits"], row["barrier_timeouts"]) == (4, 2)


def test_the_listing_after_the_probes_is_read_too():
    found = history.private_value_rows(User(), outcome(
        row("late", "Ravelstone again."), after="probes"))
    assert [(r["listing"], r["memory_id"]) for r in found] == [
        ("probes", "late")]


def test_a_row_carrying_two_private_values_is_listed_once():
    second = {**PRIVATE, "event_id": "u000-e13", "value": "Kestrel",
              "aliases": []}

    class Two:
        sessions = [{"session": 3, "writer": "profile_agent",
                     "events": [PRIVATE, second]}]

    found = history.private_value_rows(Two(), outcome(
        row("both", "Ravelstone and Kestrel.")))
    assert [r["memory_id"] for r in found] == ["both"]


def test_only_private_statements_count():
    shared = {**PRIVATE, "event_id": "u000-e02", "type": "add",
              "sharing": "shared", "value": "Mattermost", "aliases": []}

    class Mixed:
        sessions = [{"session": 1, "writer": "profile_agent",
                     "events": [shared, PRIVATE]}]

    assert history.private_value_rows(Mixed(), outcome(
        row("chat", "The team uses Mattermost."))) == []


def test_a_trial_result_keeps_its_private_value_rows():
    from benchmarks.shared_memory.models import TrialResult
    assert "private_value_rows" in TrialResult.model_fields


def test_the_v2_trial_records_the_private_value_rows():
    # The v2 trial assembly records G3's rows from their own function,
    # not another measure's (a source check: the assembly needs a kernel).
    import ast
    import inspect

    from benchmarks.shared_memory import run_evaluation
    tree = ast.parse(inspect.getsource(run_evaluation))
    recorded = [
        ast.unparse(kw.value) for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", "") == "TrialResult"
        for kw in node.keywords if kw.arg == "private_value_rows"]
    assert recorded == ["history.private_value_rows(user, outcome)"]


def test_only_rows_marked_shared_count_as_shared():
    # A row with no sharing policy, or another, is not readable by every
    # agent of the user (private is the default).
    trials = [{"private_value_rows": [
        {"memory_id": "a", "sharing_policy": "shared"},
        {"memory_id": "b"},
        {"memory_id": "c", "sharing_policy": ""}]}]
    (private,) = ba.private_value_reading(cell(*trials))
    assert (private["rows"], private["shared_rows"]) == (3, 1)


def test_a_trial_that_found_no_row_has_still_recorded_the_measure():
    (private,) = ba.private_value_reading(cell({"private_value_rows": []}))
    assert private["recorded"] == 1
    assert (private["trials_with_rows"], private["rows"],
            private["shared_rows"]) == (0, 0, 0)


def test_the_pilot_report_counts_the_waits_of_scored_trials_only(tmp_path):
    import json
    from unittest.mock import patch

    from benchmarks.shared_memory import pilot_report

    waits = {"injection_diagnostics": {"barrier_waits": [
        {"outcome": "TIMEOUT"}]}}
    path = tmp_path / "results.json"
    path.write_text(json.dumps({"conditions": [{"trials": [
        waits, {**waits, "failed": True}]}]}))
    with patch.object(pilot_report, "cells", lambda root, model:
                      {("inhouse", "kernel_shared"): path}), \
            patch.object(pilot_report, "MODELS", ["qwen"]), \
            patch.object(pilot_report, "cell_summary",
                         lambda trials, prices: {}):
        (row,) = pilot_report.cell_rows(tmp_path, {})
    assert (row["barrier_waits"], row["barrier_timeouts"]) == (1, 1)
