"""What the full grid needs of the harness (AIOS Subtask 23a,
docs/FULL_GRID.md, "Build order", items 1, 3, 5 and 6). No kernel, model
or judge is called."""
import json
from collections import Counter
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from benchmarks.shared_memory import (
    cost,
    machine,
    pilot_schedule,
    run_evaluation,
)
from benchmarks.shared_memory.models import TokenUsage, TrialResult
from cerebrum.utils import communication
from tests.agents.test_extractor_additions import (  # noqa: F401 (fixture)
    ledger_lines,
    orchestrator,
    v2_path,
)


# -- 1. v2's schedule ---------------------------------------------------------

def v2_schedule():
    return pilot_schedule.Schedule(str(pilot_schedule.V2_PATH))


def test_the_committed_v2_schedule_is_what_the_code_generates():
    assert pilot_schedule.V2_PATH.read_text() == pilot_schedule.dumps(
        pilot_schedule.generate_blocks())
    assert (v2_schedule().dataset, v2_schedule().data["users"]) == (
        "users_v2", 150)


@pytest.mark.parametrize("users", [30, 60, 90, 150])
def test_h2_is_balanced_over_the_first_users_of_every_cell_size(users):
    """Option (c) runs 60, 90 and 150 v2 users: each is balanced, as each
    block of 30 is."""
    schedule = v2_schedule()
    rows = [schedule.variants(2, i) for i in range(users)]
    assert all(len(r) == 2 for r in rows)
    blocks = users // 30
    consumers = Counter(r.get("assistant_agent") for r in rows)
    assert all(consumers[v] == 3 * blocks
               for v in ("V1", "V2", "V3", "V4", "V5"))
    assert consumers[None] == 15 * blocks
    writers = Counter(v for r in rows for a, v in r.items()
                      if a != "assistant_agent")
    assert set(writers.values()) == {9 * blocks}


def test_every_block_of_thirty_is_balanced_on_its_own():
    schedule = v2_schedule()
    for start in range(0, 150, 30):
        consumers = Counter(schedule.variants(2, i).get("assistant_agent")
                            for i in range(start, start + 30))
        assert consumers["V2"] + consumers["V4"] == 6


def test_v1s_schedule_is_not_balanced_over_a_part_of_its_users():
    """Why every v1 cell at H = 2 runs all 150 (FULL_GRID.md, part 1)."""
    schedule = pilot_schedule.Schedule(str(pilot_schedule.path_for(150)))
    blocks = [sum(schedule.variants(2, i).get("assistant_agent")
                  in ("V2", "V4") for i in range(s, s + 30))
              for s in range(0, 150, 30)]
    assert sorted(blocks) == [3, 6, 7, 7, 7]


def test_a_schedule_of_another_dataset_is_refused(tmp_path):
    with pytest.raises(ValueError, match="users_v2"):
        orchestrator(tmp_path, "users_v1", trials=1, heterogeneity=2,
                     schedule=str(pilot_schedule.V2_PATH))


def test_the_grids_v2_cells_run_the_schedule(tmp_path):
    o = orchestrator(tmp_path, "users_v2", trials=60, heterogeneity=2,
                     schedule=str(pilot_schedule.V2_PATH))
    assert o.trial_variants(59) == v2_schedule().variants(2, 59)


# -- 3. the native k ----------------------------------------------------------

@pytest.mark.parametrize("native_k, k", [(None, 10), (30, 30)])
def test_a_native_consumer_searches_with_its_k(native_k, k):
    """Amendment 7's cell: k 30 beside the 10 every native cell has."""
    from benchmarks.shared_memory import pipeline as module

    seen = []
    kwargs = {} if native_k is None else {"native_k": native_k}
    pipeline = module.MethodPipeline(method="native_graphiti", **kwargs)
    settings = module.native_backends.NativeSettings

    class Stop(Exception):
        pass

    def memory(backend, chosen):
        seen.append(chosen.k)
        raise Stop

    with patch.object(module.AgentPipeline, "_kernel_memory_config",
                      staticmethod(lambda: {})), \
            patch.object(settings, "from_kernel_config",
                         classmethod(lambda cls, config: cls(
                             k=30, embedding={}, backend_llm={}))), \
            patch.object(module, "NativeMemory", memory):
        with pytest.raises(Stop):
            pipeline._v2_agents("native", "graphiti", ["profile_agent"])
    assert seen == [k]


def test_the_native_k_is_recorded_and_native_only(tmp_path):
    o = orchestrator(tmp_path, "users_v2", trials=1, native_k=30,
                     method="native_graphiti")
    assert o._run_settings()["native_k"] == 30
    assert orchestrator(tmp_path, "users_v2", trials=1,
                        method="native_graphiti")._run_settings()[
                            "native_k"] == 10
    assert "native_k" not in orchestrator(
        tmp_path, "users_v2", trials=1)._run_settings()
    with pytest.raises(ValueError, match="--native-k"):
        orchestrator(tmp_path, "users_v2", trials=1, native_k=30)
    with pytest.raises(ValueError, match="--native-k"):
        orchestrator(tmp_path, "users_v1", trials=1, native_k=30,
                     method="native_graphiti")


# -- 5. the ledger of everything a cell spends --------------------------------

def spent(tmp_path, v2_path, **trial):  # noqa: F811
    o = orchestrator(tmp_path, v2_path, trials=1, ledger_scope="all",
                     ledger_estimate=0.02,
                     backend_ledger=str(tmp_path / "l.jsonl"))
    o.spend = o._open_ledger()
    o._record_spend(TrialResult(trial_index=0, condition="c",
                                method="kernel_shared", **trial),
                    SimpleNamespace(method="kernel_shared"))
    return ledger_lines(tmp_path / "l.jsonl")[0], o


def test_the_grids_ledger_counts_the_assistant_and_the_writers(tmp_path,
                                                               v2_path):  # noqa: F811
    tokens = TokenUsage(calls=1, prompt_tokens=1_000_000,
                        models=["azure/gpt-4o"])
    line, _ = spent(tmp_path, v2_path, token_usage=tokens,
                    writer_tokens=tokens, backend_llm_tokens=tokens)
    assert line["usd"] == 7.5 and line["priced"] is True


def test_a_spend_nobody_can_read_is_booked_at_the_cells_rate(tmp_path,
                                                             v2_path):  # noqa: F811
    """Never at $0, and no lockout of an 11-day run: the line says it is
    an estimate."""
    line, o = spent(tmp_path, v2_path, failed=True, error_message="boom")
    assert line["usd"] == 0.02 and line["priced"] is False
    assert cost.ledger_usd(tmp_path / "l.jsonl") == 0.02
    unpriced = TokenUsage(calls=1, prompt_tokens=5, models=["azure/new"])
    line, _ = spent(tmp_path / "b", v2_path, token_usage=unpriced)
    assert line["usd"] == 0.02 and line["priced"] is False


def test_a_grid_cell_stops_at_its_first_failed_trial(tmp_path, v2_path):  # noqa: F811
    """A cell with a failed trial is not complete, so the rest of it is
    not run; the exit status says which stop it was."""
    ran = []

    def trial(index, condition, pipeline, method="", trial_data=None):
        ran.append(index)
        return TrialResult(trial_index=index, condition=condition,
                           method=method, failed=index == 1,
                           error_message="x" if index == 1 else None)

    o = orchestrator(tmp_path, v2_path, trials=4, halt_on_failure=True)
    with patch.object(run_evaluation, "MethodPipeline",
                      lambda **kwargs: SimpleNamespace()), \
            patch.object(o, "run_single_trial", trial), \
            patch.object(o, "judge", SimpleNamespace(
                temperature=None, seed=None, describe=lambda: {},
                name="none")), \
            patch("benchmarks.shared_memory.models._config_snapshot",
                  lambda: {}):
        o._run_method()
    assert ran == [0, 1]
    assert o.halted == "user 1 failed: x"
    # A user given up for the cell does not stop it.
    ran.clear()
    o = orchestrator(tmp_path, v2_path, trials=4, halt_on_failure=True,
                     may_fail=[1])
    with patch.object(run_evaluation, "MethodPipeline",
                      lambda **kwargs: SimpleNamespace()), \
            patch.object(o, "run_single_trial", trial), \
            patch.object(o, "judge", SimpleNamespace(
                temperature=None, seed=None, describe=lambda: {},
                name="none")), \
            patch("benchmarks.shared_memory.models._config_snapshot",
                  lambda: {}):
        o._run_method()
    assert ran == [0, 1, 2, 3] and o.halted is None


# -- 6. the machine and the served model --------------------------------------

def watch(awake, elapsed, power=("ac", "ac"), lid=(False, False)):
    streams = [iter(s) for s in (awake, elapsed, power, lid)]
    return machine.Watch(*(lambda s=s: next(s) for s in streams)).stop()


def test_a_sleep_is_the_difference_of_the_two_clocks():
    """The extension of Subtask 21: 453 s asleep inside a trial whose
    record said "ok"."""
    record = watch((10.0, 70.0), (1000.0, 1513.0))
    assert record["slept_seconds"] == 453.0
    assert machine.problems(record) == ["slept 453.0 s"]
    awake = watch((10.0, 70.0), (1000.0, 1060.01))
    assert awake["slept_seconds"] == 0.0 and machine.problems(awake) == []


def test_battery_and_a_closed_lid_are_named():
    record = watch((0.0, 1.0), (0.0, 1.0), power=("ac", "battery"),
                   lid=(False, True))
    assert machine.problems(record) == ["on battery", "lid closed"]
    assert machine.problems(None) == ["no machine record"]
    assert machine.problems({"slept_seconds": None}) == [
        "sleep not measured"]
    # On a Mac, what neither end could read is named; one end is enough.
    blind = {"platform": "darwin", "slept_seconds": 0.0,
             "power": [None, None], "lid_closed": [None, False]}
    assert machine.problems(blind) == ["power not read"]
    assert machine.problems({**blind, "platform": "linux"}) == []


def test_the_clocks_and_the_parsers_on_this_machine():
    assert machine.elapsed_seconds() is not None
    assert machine.awake_seconds() is not None
    ac = "Now drawing from 'AC Power'\n -InternalBattery-0 ..."
    assert machine.power_source(lambda *c: ac) == "ac"
    assert machine.power_source(
        lambda *c: ac.replace("AC", "Battery")) == "battery"
    assert machine.power_source(lambda *c: "") is None
    line = '  |   "AppleClamshellState" = %s\n'
    assert machine.lid_closed(lambda *c: line % "Yes") is True
    assert machine.lid_closed(lambda *c: line % "No") is False
    assert machine.lid_closed(lambda *c: "") is None


def test_every_trial_carries_its_machine_record(tmp_path, v2_path):  # noqa: F811
    from tests.agents.test_extractor_additions import ran

    o, trials = orchestrator(tmp_path, v2_path, trials=2), []
    keep = run_evaluation.ResultsWriter.compute_summary_statistics
    with patch.object(run_evaluation.ResultsWriter,
                      "compute_summary_statistics",
                      lambda self, rows: trials.extend(rows) or keep(
                          self, rows)):
        ran(o)
    assert [set(t.machine) for t in trials] == [
        {"platform", "power", "lid_closed", "slept_seconds"}] * 2


def test_the_model_that_answered_the_assistant_is_recorded():
    """The kernel's reply names the snapshot behind a deployment."""
    from cerebrum.llm.apis import LLMQuery

    communication.SERVED.clear()
    query = LLMQuery(messages=[{"role": "user", "content": "x"}],
                     llms=[{"name": "gpt-4o", "backend": "azure"}])
    for served in ("gpt-4o-2024-11-20", "gpt-4o-2024-11-20", None):
        with patch.object(communication, "post", lambda *a: {
                "response": {}, "served_model": served}):
            communication.send_request("assistant_agent", query)
    assert communication.served_models() == {
        "azure/gpt-4o": {"gpt-4o-2024-11-20": 2, "not named": 1}}
    # A call that failed was answered by no model: the writer asks again,
    # or the trial fails, and neither is another model's answer.
    for response in ({"error": "token repeat limit", "status_code": 503},
                     {"status_code": 500}):
        with patch.object(communication, "post", lambda *a: {
                "response": response, "served_model": None}):
            communication.send_request("assistant_agent", query)
    assert communication.served_models()["azure/gpt-4o"]["not named"] == 1
    communication.SERVED.clear()


def test_the_results_file_records_the_served_models(tmp_path, v2_path):  # noqa: F811
    from tests.agents.test_extractor_additions import ran

    communication.SERVED.clear()
    communication.SERVED[("azure/gpt-4o", "snap")] = 3
    _, metadata = ran(orchestrator(tmp_path, v2_path, trials=1))
    assert metadata.served_models == {"azure/gpt-4o": {"snap": 3}}
    communication.SERVED.clear()


def test_each_judgment_names_the_model_that_served_it():
    from benchmarks.shared_memory import judge
    from benchmarks.shared_memory.models import JudgeScores

    scores = JudgeScores(profile_usage_score=3, task_usage_score=3,
                         integration_score=3, model="azure/gpt-5.4",
                         served_model="gpt-5.4-2026-03-05")
    assert judge.judgment(1, scores, 1, [scores])["served_model"] == \
        "gpt-5.4-2026-03-05"
    reply = {"response": {"response_message": json.dumps({
        "profile_usage_score": 3, "task_usage_score": 3,
        "integration_score": 3})}, "served_model": "gpt-5.4-2026-03-05"}
    with patch.object(judge, "llm_chat_with_json_output",
                      lambda **kwargs: reply, create=True), \
            patch.object(judge, "llm_chat", lambda **kwargs: reply,
                         create=True):
        got = judge.LLMJudge(llms=[{"name": "gpt-5.4", "backend": "azure"}])
        user = run_evaluation.load_dataset("users_v1").trial_data(0, "r")
        scored = got.evaluate("q", "a", user.profile, user.task_context)
    assert scored.served_model == "gpt-5.4-2026-03-05"
