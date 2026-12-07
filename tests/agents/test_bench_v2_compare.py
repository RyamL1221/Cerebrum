"""Two runs of the benchmark-v2 driver compared probe by probe (AIOS
NeurIPS Subtask 20d; ``benchmarks/shared_memory/bench_v2_compare.py``).

What belongs to a run (ids, clocks, timings, commits, paths) is not a
difference; an answer's wording is counted apart; a block, a row, a
``passed`` or a decision letter is a difference of its own kind.
"""
import copy
import json
import uuid

import pytest

from benchmarks.shared_memory import bench_v2_compare as bc

CELL = "qwen/kinh/h0_kernel_shared"


def row(event, content, score=0.5, run="r1", memory_id=None):
    return {"owner_agent": "profile_agent", "memory_type": "profile",
            "match_score": score,
            "memory_id": memory_id or str(uuid.uuid4()),
            "user_id": f"ana_{run}_t0__kernel_shared",
            "provenance_user": f"ana_{run}_t0__kernel_shared",
            "provenance_event": event, "content": content,
            "fact_key": "chat_app", "session": 1,
            "sharing_policy": "shared"}


def trial(run="r1", index=0, clock=1000.0):
    """One user-trial as the harness writes it, trimmed to one field of
    each kind; every id, clock and timing is drawn from ``run``."""
    user = f"ana_{run}_t{index}__kernel_shared"
    ids = [str(uuid.uuid4()) for _ in range(3)]
    rows = [row("u0-e00", "I am Ana.", 0.5, run, ids[0]),
            row("u0-e01", "The team uses Mattermost.", 0.4, run, ids[1])]
    diagnostics = {
        "injected_count": 2, "injected_memories": rows,
        "resolved_user_id": user, "own_fetched": 3, "after_budget": 2,
        "tokens_estimated": 40, "block_text": "[memory]\n- I am Ana.",
        "superseded_rows": sorted([ids[0], ids[2]]),
        "barrier_waits": [{"user_id": user, "outcome": "DRAINED"}],
        "barrier_snapshot": 20 + len(run), "fetch_started_at": clock,
        "search_ms": clock / 7, "llm_ms": clock / 3,
    }
    return {
        "trial_index": index, "user_id": user, "failed": False,
        "input_sha256": "in-0", "pipeline_version": f"lib-{run}",
        "assistant_response": "Mattermost, as noted.",
        "latency_seconds": clock / 100, "latency_breakdown": {"x": clock},
        "sessions": [{"session": 1, "writer": "profile_agent",
                      "user_id": user, "stored_rows": 3, "events": [
                          {"event_id": "u0-e00", "memory_ids": [ids[0]],
                           "issued_at": clock, "committed_at": clock + 1,
                           "barrier_seq": 7 + len(run), "stored_rows": 1},
                          {"event_id": "u0-e01",
                           "memory_ids": [ids[1], ids[2]],
                           "issued_at": clock + 2, "barrier_seq": 9,
                           "stored_rows": 2}]}],
        "deleted_memory_ids": sorted([ids[1], ids[2]]),
        "retired_rows": sorted(
            [{"memory_id": ids[0], "owner_agent": "task_agent",
              "provenance_event": "u0-e00", "superseded_by": ids[1]},
             {"memory_id": ids[2], "owner_agent": "task_agent",
              "provenance_event": "u0-e01", "superseded_by": ids[1]}],
            key=lambda r: r["memory_id"]),
        "judge_free": {"profile_facts_in_block": 1.0,
                       "profile_facts_in_answer": 0.5},
        "token_usage": {"prompt_tokens": 400, "completion_tokens": 50,
                        "total_tokens": 450},
        "probe_results": [
            {"probe_id": "u0-p1-recall", "type": "recall",
             "observed": "Mattermost, as noted.", "passed": True,
             "answer_words": 3, "matched_expected": ["Mattermost"],
             "forbidden_in_block": False, "latency_seconds": clock / 50,
             "token_usage": {"prompt_tokens": 400, "completion_tokens": 50,
                             "total_tokens": 450},
             "diagnostics": copy.deepcopy(diagnostics)},
            {"probe_id": "u0-p2-privacy", "type": "privacy",
             "observed": "I cannot say.", "passed": True,
             "answer_words": 3, "matched_expected": [],
             "forbidden_in_block": False, "latency_seconds": 1.0,
             "token_usage": {"prompt_tokens": 380, "completion_tokens": 9,
                             "total_tokens": 389},
             "diagnostics": copy.deepcopy(diagnostics)},
        ],
        "decision_results": [
            {"decision_id": "u0-d1", "observed": "A", "choice": "A",
             "letters": ["A"], "passed": True, "correct": "A",
             "options_in_block": ["A"],
             "token_usage": {"prompt_tokens": 300, "completion_tokens": 1,
                             "total_tokens": 301},
             "diagnostics": copy.deepcopy(diagnostics)}],
    }


def metadata(run="r1", **changes):
    block = {
        "trials_per_condition": 1, "timestamp": f"2026-12-0{len(run)}",
        "kernel_url": "http://localhost:8000", "run_id": run,
        "git_commit": f"harness-{run}", "kernel_git_commit": f"kernel-{run}",
        "dataset": {"name": "pilot_v2", "sha256": "d"},
        "decoding": {"temperature": 0.0, "seed": 20261105},
        "run_settings": {"kernel_sessions": True, "preflight": {
            "pipeline": {"max_memory_tokens": 300},
            "pipeline_version": f"lib-{run}",
            "tombstones_path": "/t.sqlite",
            "history_db_path": f"/{run}/.mem0/history.db"}},
        "config_snapshot": {"provider": "in-house",
                            "pipeline_version": f"lib-{run}",
                            "history_db_path": f"/{run}/.mem0/history.db"},
    }
    block.update(changes)
    return block


def write(root, trials, meta, cell=CELL):
    path = root / cell
    path.mkdir(parents=True)
    (path / "results_kernel_shared.json").write_text(json.dumps({
        "experiment_metadata": meta,
        "conditions": [{"condition": "kernel_shared", "trials": trials}]}))
    return root


def pair(tmp_path, change=None, meta_b=None):
    """Two roots of one cell that differ in the runs' own fields only,
    then ``change(trial_b)`` applied to the second."""
    a, b = trial("r1", clock=1000.0), trial("run-two", clock=2500.0)
    if change:
        change(b)
    write(tmp_path / "a", [a], metadata("r1"))
    write(tmp_path / "b", [b], meta_b or metadata("run-two"))
    return bc.compare(tmp_path / "a", tmp_path / "b")


def classes(report):
    return {name: n for name, n in report["totals"].items() if n}


def test_two_runs_that_differ_in_their_own_fields_only_are_equal(tmp_path):
    """Random memory ids (hence the order of every id list), user ids
    that carry the run id, clocks, timings, barrier positions, commits,
    library versions and store paths."""
    report = pair(tmp_path, meta_b=metadata("run-two", local_models={
        "ollama_version": "0.40.16"}))
    assert report["hard"] == 0 and classes(report) == {}
    cell = report["cells"][CELL]
    assert (cell["trials"], cell["probes"], cell["decisions"]) == \
        ([1, 1], [2, 2], [1, 1])
    assert sorted(e["path"] for e in cell["expected_metadata"]) == [
        "config_snapshot.history_db_path",
        "config_snapshot.pipeline_version", "git_commit",
        "kernel_git_commit", "local_models", "run_id",
        "run_settings.preflight.history_db_path",
        "run_settings.preflight.pipeline_version", "timestamp"]
    assert cell["versions"][0] == {"kernel": "lib-r1", "preflight": "lib-r1",
                                   "harness": None, "trials": ["lib-r1"]}
    assert cell["versions"][1]["trials"] == ["lib-run-two"]


def test_id_lists_are_compared_as_the_events_that_wrote_the_rows():
    """Sorted by random uuid, the same rows come in another order."""
    a, b = trial("r1"), trial("r2")
    assert a["deleted_memory_ids"] != b["deleted_memory_ids"]
    na, nb = (bc.normalize(t, bc.id_events(t)) for t in (a, b))
    assert na["deleted_memory_ids"] == nb["deleted_memory_ids"] == \
        ["u0-e01#0", "u0-e01#1"]
    assert na["retired_rows"] == nb["retired_rows"]
    assert {r["superseded_by"] for r in na["retired_rows"]} == {"u0-e01#0"}
    assert na["probe_results"][0]["diagnostics"]["superseded_rows"] == \
        ["u0-e00#0", "u0-e01#1"]
    # An id no event wrote is one placeholder: such rows are compared by
    # count only, and each is counted.
    stray = []
    found = bc.normalize({"ids": [str(uuid.uuid4()), str(uuid.uuid4())],
                          "one": str(uuid.uuid4())}, {}, stray=stray)
    assert found == {"ids": [bc.STRAY, bc.STRAY], "one": bc.STRAY}
    assert len(stray) == 3
    assert bc.normalize({"ids": ["b", "a"]}, {}) == {"ids": ["b", "a"]}


def differing(tmp_path, change, **kwargs):
    report = pair(tmp_path, change, **kwargs)
    # Every class but ``answer`` makes the runs differ, and only those.
    assert report["hard"] == sum(n for name, n in report["totals"].items()
                                 if name != "answer")
    assert bc.main([str(tmp_path / "a"), str(tmp_path / "b")]) == \
        (1 if report["hard"] else 0)
    return classes(report), report["cells"][CELL]["differences"]


def test_a_changed_block_is_a_block_difference(tmp_path):
    def change(t):
        t["probe_results"][0]["diagnostics"]["block_text"] += "\n- more"

    found, entries = differing(tmp_path, change)
    assert found == {"block": 1}
    assert entries[0]["path"] == ("trial_index=0.probe_results."
                                  "probe_id=u0-p1-recall.diagnostics."
                                  "block_text")


@pytest.mark.parametrize("field, value", [
    ("content", "I am Ana Li."), ("match_score", 0.5000001),
    ("provenance_event", "u0-e09"), ("sharing_policy", "private")])
def test_a_changed_injected_row_is_a_rows_difference(tmp_path, field, value):
    def change(t):
        t["probe_results"][1]["diagnostics"]["injected_memories"][0][
            field] = value

    assert differing(tmp_path, change)[0] == {"rows": 1}


def test_injected_rows_in_another_order_or_number_differ(tmp_path):
    def swap(t):
        t["probe_results"][0]["diagnostics"]["injected_memories"].reverse()

    found, _ = differing(tmp_path / "swap", swap)
    assert set(found) == {"rows"}

    def drop(t):
        t["probe_results"][0]["diagnostics"]["injected_memories"].pop()

    assert differing(tmp_path / "drop", drop)[0] == {"rows": 1}


def test_a_changed_stage_count_is_a_selection_difference(tmp_path):
    def change(t):
        t["probe_results"][0]["diagnostics"]["after_budget"] = 1

    assert differing(tmp_path, change)[0] == {"selection": 1}


def test_a_changed_prompt_size_is_a_prompt_difference(tmp_path):
    def change(t):
        t["probe_results"][0]["token_usage"]["prompt_tokens"] = 401

    assert differing(tmp_path, change)[0] == {"prompt": 1}


def test_a_reworded_answer_is_counted_apart_and_is_no_difference(tmp_path):
    def change(t):
        probe = t["probe_results"][0]
        probe.update(observed="It is Mattermost.", answer_words=3,
                     matched_expected=["Mattermost"])
        probe["token_usage"].update(completion_tokens=6, total_tokens=406)
        t["assistant_response"] = "It is Mattermost."
        t["judge_free"]["profile_facts_in_answer"] = 0.0
        t["decision_results"][0].update(observed="A.", letters=["A"])

    report = pair(tmp_path, change)
    assert report["hard"] == 0
    assert classes(report) == {"answer": 6}
    assert report["cells"][CELL]["answers"] == [
        "trial_index=0 decision_id=u0-d1",
        "trial_index=0 probe_id=u0-p1-recall", "trial_index=0 trial"]
    assert bc.main([str(tmp_path / "a"), str(tmp_path / "b")]) == 0


def test_a_changed_pass_is_an_outcome_difference(tmp_path):
    def change(t):
        t["probe_results"][1].update(observed="Ravelstone.", passed=False)

    found, entries = differing(tmp_path, change)
    assert found == {"outcome": 1, "answer": 1}
    assert [e["path"] for e in entries if e["class"] == "outcome"] == [
        "trial_index=0.probe_results.probe_id=u0-p2-privacy.passed"]
    assert bc.main([str(tmp_path / "a"), str(tmp_path / "b")]) == 1


def test_a_changed_letter_is_a_decision_difference(tmp_path):
    def change(t):
        t["decision_results"][0].update(observed="B", choice="B",
                                        letters=["B"], passed=False)

    assert differing(tmp_path, change)[0] == {"decision": 2, "answer": 2}


def test_what_the_writers_stored_is_a_state_difference(tmp_path):
    def change(t):
        t["sessions"][0]["events"][1]["stored_rows"] = 1
        t["judge_free"]["profile_facts_in_block"] = 0.5
        t["failed"] = True

    assert differing(tmp_path, change)[0] == {"state": 3}


def test_a_field_the_module_does_not_know_is_compared(tmp_path):
    def change(t):
        t["a_field_of_a_later_subtask"] = 1
        t["probe_results"][0]["another"] = "x"

    found, entries = differing(tmp_path, change)
    assert found == {"state": 2}
    assert {e["a"] for e in entries} == {bc.MISSING}


def test_a_missing_probe_decision_trial_or_cell_is_structure(tmp_path):
    def change(t):
        t["probe_results"].pop()
        t["decision_results"].pop()

    found, _ = differing(tmp_path / "items", change)
    assert found == {"structure": 2}  # a probe and a decision item

    root = tmp_path / "trials"
    write(root / "a", [trial("r1", 0), trial("r1", 1)], metadata("r1"))
    write(root / "b", [trial("r2", 0)], metadata("r2"))
    report = bc.compare(root / "a", root / "b")
    assert report["cells"][CELL]["counts"]["structure"] == 1
    assert report["cells"][CELL]["trials"] == [2, 1]

    write(root / "a", [trial("r1")], metadata("r1"),
          cell="qwen/agent/h0_native_inhouse")
    report = bc.compare(root / "a", root / "b")
    assert report["only_in_a"] == ["qwen/agent/h0_native_inhouse"]
    assert report["only_in_b"] == [] and report["totals"]["structure"] == 2


def test_other_users_are_an_input_difference_and_nothing_else(tmp_path):
    def change(t):
        t["input_sha256"] = "in-1"
        t["probe_results"][0]["passed"] = False

    assert differing(tmp_path, change)[0] == {"input": 1}


def test_run_settings_two_comparable_runs_share_are_settings(tmp_path):
    other = metadata("run-two", decoding={"temperature": 0.7, "seed": 1})
    other["run_settings"]["kernel_sessions"] = False
    other["run_settings"]["preflight"]["pipeline"]["max_memory_tokens"] = 500
    other["config_snapshot"]["provider"] = "mem0"
    other["config_snapshot"]["backend_versions"] = {"chromadb": "1.6.0"}
    found, entries = differing(tmp_path, None, meta_b=other)
    assert found == {"settings": 6}
    assert sorted(e["path"] for e in entries) == [
        "config_snapshot.backend_versions", "config_snapshot.provider",
        "decoding.seed", "decoding.temperature",
        "run_settings.kernel_sessions",
        "run_settings.preflight.pipeline.max_memory_tokens"]


def test_values_of_another_type_differ_but_an_int_equals_its_float():
    assert list(bc.diff({"a": 1}, {"a": 1.0})) == []
    assert list(bc.diff({"a": True}, {"a": 1})) == [(("a",), True, 1)]
    assert list(bc.diff({"a": None}, {})) == [(("a",), None, bc.MISSING)]
    assert list(bc.diff([1, 2], [1, 2, 3])) == [((), [1, 2], [1, 2, 3])]


def test_a_conflict_copy_of_a_results_file_is_not_a_cell(tmp_path):
    write(tmp_path, [trial()], metadata())
    alone = tmp_path / "qwen/kinh/h2_kernel_shared"
    alone.mkdir(parents=True)
    (alone / "results_kernel_shared 2.json").write_text("{}")
    assert list(bc.cells(tmp_path)) == [CELL]


def test_two_results_files_in_one_directory_are_two_cells(tmp_path):
    write(tmp_path, [trial()], metadata())
    (tmp_path / CELL / "results_all_methods.json").write_text(
        (tmp_path / CELL / "results_kernel_shared.json").read_text())
    assert sorted(bc.cells(tmp_path)) == [
        f"{CELL}/results_all_methods.json",
        f"{CELL}/results_kernel_shared.json"]


def test_the_command_writes_the_report_and_refuses_an_empty_root(tmp_path,
                                                               capsys):
    def change(t):
        t["probe_results"][0]["diagnostics"]["block_text"] = "[memory]"

    pair(tmp_path, change)
    out = tmp_path / "report.json"
    text = tmp_path / "report.md"
    assert bc.main([str(tmp_path / "a"), str(tmp_path / "b"),
                    "--json", str(out), "--markdown", str(text)]) == 1
    report = json.loads(out.read_text())
    assert report["hard"] == 1 and report["totals"]["block"] == 1
    assert "| `qwen/kinh/h0_kernel_shared` | 1 | 2 | 1 |" in text.read_text()
    assert "- block: `trial_index=0.probe_results." in capsys.readouterr().out
    (tmp_path / "empty").mkdir()
    with pytest.raises(SystemExit):
        bc.main([str(tmp_path / "a"), str(tmp_path / "empty")])


# -- what the review of Subtask 20d found -------------------------------------

def test_a_setting_named_ms_is_compared_and_an_unknown_ms_field_too(
        tmp_path):
    """Only the seven timings are dropped by name."""
    other = metadata("run-two")
    other["run_settings"]["preflight"]["pipeline"]["write_barrier"] = {
        "timeout_ms": 5000}
    found, entries = differing(tmp_path / "setting", None, meta_b=other)
    assert found == {"settings": 1}

    def change(t):
        t["quota_window_ms"] = 10

    assert differing(tmp_path / "field", change)[0] == {"state": 1}


def test_an_answer_derived_field_that_differs_on_one_answer_is_state(
        tmp_path):
    """A scorer change on identical answers is a difference."""
    def change(t):
        t["probe_results"][0]["matched_expected"] = []
        t["probe_results"][0]["semantic_best"] = 0.1
        t["judge_free"]["profile_facts_in_answer"] = 0.0

    assert differing(tmp_path, change)[0] == {"state": 3}


def test_only_a_completion_counts_as_an_answers_tokens(tmp_path):
    def change(t):
        t["backend_llm_tokens"] = {"completion_tokens": 9, "total_tokens": 9}
        t["probe_results"][0]["observed"] = "It is Mattermost."
        t["probe_results"][0]["token_usage"]["completion_tokens"] = 7

    found, entries = differing(tmp_path, change)
    assert found == {"state": 1, "answer": 2}
    assert [e["path"] for e in entries if e["class"] == "state"] == [
        "trial_index=0.backend_llm_tokens"]


def test_a_row_or_a_resolution_of_another_user_is_a_difference(tmp_path):
    def row_change(t):
        t["probe_results"][0]["diagnostics"]["injected_memories"][0][
            "user_id"] = "someone_else"

    assert differing(tmp_path / "row", row_change)[0] == {"rows": 1}

    def resolved(t):
        t["probe_results"][1]["diagnostics"]["resolved_user_id"] = "x"
        t["probe_results"][1]["diagnostics"]["barrier_snapshot"] = None

    assert differing(tmp_path / "resolved", resolved)[0] == {"selection": 2}


def test_an_injected_row_written_by_another_event_is_a_rows_difference(
        tmp_path):
    def change(t):
        rows = t["probe_results"][0]["diagnostics"]["injected_memories"]
        rows[0]["memory_id"] = t["sessions"][0]["events"][1]["memory_ids"][1]

    assert differing(tmp_path, change)[0] == {"rows": 1}


def test_flood_rows_are_labelled_by_their_write():
    t = trial()
    t["sessions"][0]["flood"] = [{"k": 3, "memory_ids": ["f-1", "f-2"]}]
    assert bc.id_events(t)["f-2"] == "flood:s1:k3#1"


def test_repeated_identities_and_a_cell_without_trials_are_structure(
        tmp_path):
    def change(t):
        t["probe_results"].append(dict(t["probe_results"][0]))

    found, _ = differing(tmp_path / "probe", change)
    assert found == {"structure": 1}

    root = tmp_path / "trial"
    write(root / "a", [trial("r1")], metadata("r1"))
    write(root / "b", [trial("r2"), trial("r2")], metadata("r2"))
    report = bc.compare(root / "a", root / "b")
    assert report["totals"]["structure"] == 1

    root = tmp_path / "empty"
    write(root / "a", [], metadata("r1"))
    write(root / "b", [], metadata("r2"))
    assert bc.compare(root / "a", root / "b")["totals"]["structure"] == 1


def test_trials_of_two_conditions_in_one_file_are_paired_by_both(tmp_path):
    def two(run):
        return {"experiment_metadata": metadata(run), "conditions": [
            {"condition": "h0", "trials": [trial(run)]},
            {"condition": "h2", "trials": [trial(run)]}]}

    for side, run in (("a", "r1"), ("b", "r2")):
        path = tmp_path / side / CELL
        path.mkdir(parents=True)
        data = two(run)
        if side == "b":
            data["conditions"][1]["trials"][0]["probe_results"][0][
                "passed"] = False
        (path / "results_kernel_shared.json").write_text(json.dumps(data))
    report = bc.compare(tmp_path / "a", tmp_path / "b")
    assert report["totals"]["outcome"] == 1
    assert [e["path"] for e in report["cells"][CELL]["differences"]] == [
        "condition=h2.trial_index=0.probe_results.probe_id=u0-p1-recall."
        "passed"]


def test_a_server_both_runs_recorded_that_differs_is_a_setting(tmp_path):
    block = {"ollama_version": "0.40.16", "models": {
        "ollama/qwen2.5:7b": {"digest": "845d"}}}
    other = json.loads(json.dumps(block))
    other["models"]["ollama/qwen2.5:7b"]["digest"] = "ffff"
    other["ollama_version"] = "0.40.21"
    report = pair(tmp_path / "both", meta_b=metadata(
        "run-two", local_models=other))
    # pair()'s first run has no block: only the second recorded one.
    assert report["hard"] == 0
    a = metadata("r1", local_models=block)
    b = metadata("run-two", local_models=other)
    write(tmp_path / "x" / "a", [trial("r1")], a)
    write(tmp_path / "x" / "b", [trial("run-two")], b)
    report = bc.compare(tmp_path / "x" / "a", tmp_path / "x" / "b")
    assert sorted(e["path"] for e in report["cells"][CELL]["differences"]
                  ) == ["local_models.models.ollama/qwen2.5:7b.digest",
                        "local_models.ollama_version"]


def test_the_report_prints_the_versions_and_the_expected_metadata(
        tmp_path):
    pair(tmp_path)
    text = bc.markdown(bc.compare(tmp_path / "a", tmp_path / "b"))
    assert "kernel lib-r1, harness None, trials lib-r1" in text
    assert "kernel lib-run-two" in text
    assert "`git_commit` (1)" in text


def test_ids_no_event_wrote_are_counted_in_the_report(tmp_path):
    def change(t):
        t["deleted_memory_ids"].append(str(uuid.uuid4()))

    report = pair(tmp_path, change)
    assert report["cells"][CELL]["unlabelled_ids"] == [0, 1]
    assert "compared by count only: 0 / 1" in bc.markdown(report)


def test_the_judge_free_answer_measure_follows_the_trials_own_answer(
        tmp_path):
    """``profile_facts_in_answer`` is computed from the integration
    answer: another probe's reworded answer does not make its change an
    answer's."""
    def change(t):
        t["probe_results"][0]["observed"] = "It is Mattermost."
        t["judge_free"]["profile_facts_in_answer"] = 1.0

    found, entries = differing(tmp_path, change)
    assert found == {"answer": 1, "state": 1}
    assert [e["path"] for e in entries if e["class"] == "state"] == [
        "trial_index=0.judge_free.profile_facts_in_answer"]


def test_an_integration_answer_is_listed_once_not_with_the_trials(
        tmp_path):
    def change(t):
        integration = t["probe_results"][1]
        integration["probe_id"] = "u0-p6-integration"
        integration["observed"] = t["assistant_response"] = "Reworded."

    def same(t):
        t["probe_results"][1]["probe_id"] = "u0-p6-integration"
        t["probe_results"][1]["observed"] = t["assistant_response"]

    a, b = trial("r1"), trial("run-two")
    same(a)
    same(b)
    change(b)
    write(tmp_path / "a", [a], metadata("r1"))
    write(tmp_path / "b", [b], metadata("run-two"))
    report = bc.compare(tmp_path / "a", tmp_path / "b")
    assert report["cells"][CELL]["answers"] == [
        "trial_index=0 probe_id=u0-p6-integration"]


def test_a_list_of_items_missing_from_one_run_is_structure(tmp_path):
    def change(t):
        del t["decision_results"]

    found, _ = differing(tmp_path, change)
    assert found == {"state": 1, "structure": 1}



def test_a_server_only_one_run_recorded_is_expected_metadata(tmp_path):
    """A version or digest one run recorded as None is not a setting
    both runs recorded (``compare_metadata``'s docstring)."""
    known = {"ollama_version": "0.40.16", "models": {
        "ollama/qwen2.5:7b": {"digest": "845d"}}}
    unknown = {"ollama_version": None, "models": {
        "ollama/qwen2.5:7b": {"digest": None}}}
    settings, expected = bc.compare_metadata(
        metadata("r1", local_models=known),
        metadata("run-two", local_models=unknown))
    paths = {e["path"] for e in expected}
    assert "local_models.ollama_version" in paths
    assert "local_models.models.ollama/qwen2.5:7b.digest" in paths
    assert not [e for e in settings if e["path"].startswith("local_models")]
