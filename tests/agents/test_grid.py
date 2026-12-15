"""The full grid's cell list (``grid.py``; AIOS Subtask 23a,
docs/FULL_GRID.md, "Decided" and part 3 (c)): the decided cells, their
order, cost and time, the commands they run by, and when a results file
is one of them."""
import copy
import json
from collections import Counter
from unittest.mock import patch

import pytest

from benchmarks.shared_memory import cost, grid, run_evaluation

CELLS = grid.cells()
NAMES = grid.by_name()


def chosen(**wanted):
    return [c for c in CELLS if all(getattr(c, k) in (
        v if isinstance(v, tuple) else (v,)) for k, v in wanted.items())]


# The table of FULL_GRID.md, part 3 (c), row by row: cells, users, hours,
# extraction, assistant.
ROWS = [
    (dict(block="v1", model=("qwen", "gpt4o"),
          backend=("inhouse", "mem0")), 36, 150, 34.1, 176, 18),
    (dict(block="v1", backend="graphiti"), 6, 150, 12.8, 86, 0),
    (dict(block="v1", model="llama"), 6, 150, 8.8, 0, 0),
    (dict(block="v2", backend="inhouse", condition=("h0", "h2")),
     12, 150, 25.7, 0, 17),
    (dict(block="v2", model="qwen", backend="mem0"), 6, 90, 16.6, 194, 0),
    (dict(block="v2", backend=("graphiti", "amem"),
          condition=("h0", "h2")), 12, 60, 29.9, 187, 0),
    (dict(block="v2", model="gpt4o", backend="mem0"), 6, 60, 4.4, 130, 7),
    (dict(block="v2", control="no_memory"), 2, 150, 1.8, 0, 1),
    (dict(block="v2", native_k=30), 1, 60, 3.0, 25, 0),
    (dict(block="stress", model="qwen", backend="inhouse", judged=True),
     18, 90, 32.7, 0, 0),
    (dict(block="stress", model="qwen", backend="inhouse", judged=False),
     15, 60, 17.6, 0, 0),
    (dict(block="stress", model="gpt4o"), 18, 60, 4.9, 0, 21),
    (dict(block="stress", backend="mem0"), 9, 30, 8.3, 97, 0),
    (dict(block="ablation", backend="inhouse", judged=False),
     13, 60, 24.0, 0, 0),
    (dict(block="ablation", model="qwen", judged=True), 5, 150, 23.1, 0, 0),
    (dict(block="ablation", model="gpt4o"), 3, 150, 2.4, 0, 9),
    (dict(block="ablation", backend=("graphiti", "amem")),
     2, 60, 5.0, 31, 0),
]


@pytest.mark.parametrize("wanted, n, users, hours, extraction, assistant",
                         ROWS)
def test_each_row_of_the_decided_table(wanted, n, users, hours, extraction,
                                       assistant):
    found = chosen(**wanted)
    t = grid.totals(found)
    assert (len(found), {c.users for c in found}) == (n, {users})
    assert t["hours"] == pytest.approx(hours, abs=0.06)
    assert round(t["extraction"]) == pytest.approx(extraction, abs=1)
    assert round(t["assistant"]) == pytest.approx(assistant, abs=1)


def test_the_whole_is_option_c():
    t = grid.totals(CELLS)
    assert (t["cells"], t["trials"], t["judgments"]) == (170, 16_950,
                                                         13_500)
    assert sum(row[1] for row in ROWS) == 170
    assert Counter(c.stage for c in CELLS) == {"v1": 48, "core": 63,
                                               "rest": 59}
    assert Counter(c.model for c in CELLS) == {"qwen": 112, "gpt4o": 52,
                                               "llama": 6}


def test_the_order_is_v1_then_options_bs_cells_then_the_rest():
    stages = [c.stage for c in CELLS]
    assert stages == sorted(stages, key=grid.STAGES.index)


def test_the_statement_is_the_decided_cost_and_time():
    text = grid.statement()
    assert "TOTAL: $1,130 and 258.3 h = 10.8 days" in text
    assert "$1,280 and 12.4 days" in text
    assert "13,500 answers, gpt-5.4 $80, claude-sonnet-5.5 $51" in text


def test_the_statement_shows_what_was_spent_and_what_is_an_estimate(
        tmp_path):
    ledger = tmp_path / "spend.jsonl"
    name = "v1_gpt4o_mem0_kernel_h0"
    ledger.write_text("".join(json.dumps(row) + "\n" for row in (
        {"run_id": f"g1--{name}", "usd": 1.5, "priced": True},
        {"run_id": f"g2--{name}", "usd": 0.07, "priced": False})))
    assert grid.measured(ledger)[name] == {
        "usd": pytest.approx(1.57), "booked": 0.07, "trials": 2}
    assert "Spent so far: $1.57, of which $0.07 booked" in grid.statement(
        ledgers=(ledger,))


def test_a_free_cell_calls_no_azure_model():
    for cell in CELLS:
        args = grid.harness_args(cell)
        assert cell.paid == (
            grid.extraction_usd(cell) + grid.assistant_usd(cell) > 0)
        if not cell.paid:
            assert "azure" not in args[args.index("--assistant-model") + 1]
            assert cell.backend == "inhouse"


# -- the commands -------------------------------------------------------------

def test_no_command_can_judge():
    for cell in CELLS:
        args = grid.harness_args(cell)
        assert "--no-judge" in args
        assert not [a for a in args if a.startswith("--judge")]


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    """Every cell through the harness's own parser and constructor, at
    its full user count."""
    out = {}
    parser = run_evaluation.build_arg_parser()
    with patch.object(run_evaluation, "SyntheticDataGenerator") as gen, \
            patch.object(run_evaluation, "HybridJudge"):
        gen.return_value.run_id = "r"
        for cell in CELLS:
            args = parser.parse_args(grid.harness_args(cell))
            out[cell.name] = run_evaluation.EvaluationOrchestrator(
                trials=args.trials, output_dir="unused", write_csv=False,
                condition=None, method=args.method, dataset=args.dataset,
                assistant_llms=run_evaluation._parse_model_arg(
                    args.assistant_model),
                decoding=run_evaluation.decoding_from_args(args),
                judge=not args.no_judge, heterogeneity=args.heterogeneity,
                schedule=args.schedule, control=args.control,
                agents=args.agents, concurrency=args.concurrency,
                fault=args.fault, ablate=args.ablate,
                variants=args.variants, native_k=args.native_k)
    return out


def test_the_harness_accepts_every_cell(built):
    for cell in CELLS:
        o = built[cell.name]
        assert (o.dataset_name, o.trials, o.method) == (
            cell.dataset_run, cell.users, cell.method)
        assert o.heterogeneity == (1 if cell.variants else cell.level)
        assert (o.schedule is not None) == (
            cell.level > 0 and cell.agents == 4 and not cell.variants)


def test_a_comparisons_cells_give_a_user_the_same_variants(built):
    """Loci and backends pair by user, so user i deviates alike in each."""
    for cell in chosen(block=("v1", "v2"), level=(1, 2)):
        kernel = cell.name.replace(f"_{cell.locus}_", "_kernel_")
        for user in (0, 29, 59):
            assert built[cell.name].trial_variants(user) == \
                built[kernel].trial_variants(user)


def test_the_floods_and_only_they_run_with_the_quota_on():
    for cell in CELLS:
        mode = grid.mode_args(cell)
        on = mode[mode.index("--write-quota") + 1] == "on"
        assert on == ("flood" in cell.condition)
        assert mode[mode.index("--backend-llm") + 1] == \
            "azure_openai/gpt-4o"


# -- when a results file is the cell ------------------------------------------

def results(cell, users=None):
    """A finished results file of ``cell``."""
    n = users or cell.users
    variants = dict([cell.variants.split("=")]) if cell.variants else {}
    name, backend = grid.MODELS[cell.model].rsplit(":", 1)
    served = grid.SNAPSHOT if backend == "azure" else f"ollama/{name}"
    flags = dict(zip(*[iter(grid.mode_args(cell))] * 2))
    return {"experiment_metadata": {
        "dataset": {"name": cell.dataset_run}, "methods_run": [cell.method],
        "judged": False,
        "heterogeneity": {"level": 1 if cell.variants else cell.level,
                          "schedule": grid.SCHEDULES[cell.benchmark][:-5]
                          if cell.level and cell.agents == 4 else None},
        "run_settings": {
            "stress": {"agents": cell.agents, "fault": cell.fault,
                       "concurrency": cell.concurrency},
            "control": cell.control, "native_k": cell.native_k or 10,
            "ablation": {cell.ablate: "off"} if cell.ablate else {}},
        "config_snapshot": {
            "provider": grid.PROVIDERS[cell.backend],
            "auto_inject": cell.locus == "kernel",
            "pipeline": {
                "max_injected_memories": int(flags["--k"]),
                "max_memory_tokens": int(flags["--budget"]),
                "supersession": flags["--supersession"],
                "write_quota": {
                    "enabled": flags["--write-quota"] == "on"}}},
        "extractor": {"provider": "azure_openai", "model": "gpt-4o",
                      "served_models": [grid.SNAPSHOT]
                      if grid.extraction_usd(cell) else []},
        "served_models": {f"{backend}/{name}": {served: 5}}},
        "conditions": [{"trials": [{
            "trial_index": i, "failed": False, "variants_applied": variants,
            "machine": {"power": ["ac", "ac"], "lid_closed": [False, False],
                        "slept_seconds": 0.0}} for i in range(n)]}]}


@pytest.mark.parametrize("cell", CELLS, ids=lambda c: c.name)
def test_a_finished_file_is_its_cell(cell):
    assert grid.problems(cell, results(cell, 2), users=2) == []


def test_a_finished_file_is_no_other_cell():
    """Known issue 66: a complete file in the wrong place is refused.
    Over every pair that shares the users asked for."""
    files = {c.name: results(c, 2) for c in CELLS}
    for name, data in files.items():
        taken = [c.name for c in CELLS
                 if not grid.problems(c, data, users=2)]
        # A judged full cell of the ablations and a stress cell of the
        # same condition are run alike, for other users.
        same = {c.name for c in CELLS if grid.spec_sha256(c, 2) and
                grid.harness_args(c, 2) == grid.harness_args(
                    NAMES[name], 2)
                and grid.mode_args(c) == grid.mode_args(NAMES[name])}
        assert set(taken) == same, name


BREAK = {
    "a user missing": lambda m, t: t.pop(),
    "another user list": lambda m, t: t.reverse(),
    "a failed trial": lambda m, t: t[1].update(failed=True),
    "a sleep": lambda m, t: t[1]["machine"].update(slept_seconds=453.0),
    "battery": lambda m, t: t[1]["machine"].update(
        power=["ac", "battery"]),
    "a closed lid": lambda m, t: t[0]["machine"].update(
        lid_closed=[False, True]),
    "no machine record": lambda m, t: t[0].pop("machine"),
    "judged": lambda m, t: m.update(judged=True),
    "another snapshot": lambda m, t: m.update(
        served_models={"azure/gpt-4o": {"gpt-4o-2024-08-06": 5}}),
    "two snapshots": lambda m, t: m.update(served_models={
        "azure/gpt-4o": {grid.SNAPSHOT: 5, "gpt-4o-2024-08-06": 1}}),
    "no answer named": lambda m, t: m.update(served_models={}),
    "a judge's calls": lambda m, t: m["served_models"].update(
        {"azure/gpt-5.4": {"gpt-5.4": 1}}),
    "another extractor": lambda m, t: m["extractor"].update(
        model="gpt-5.4"),
    "another extractor's snapshot": lambda m, t: m["extractor"].update(
        served_models=["gpt-4o-2024-08-06"]),
    "another budget": lambda m, t: m["config_snapshot"]["pipeline"].update(
        max_memory_tokens=500),
    "another schedule": lambda m, t: m["heterogeneity"].update(
        schedule="pilot_v1_schedule"),
}


@pytest.mark.parametrize("what", BREAK)
def test_each_condition_of_a_finished_cell(what):
    cell = NAMES["v2_gpt4o_mem0_kernel_h2"]
    data = copy.deepcopy(results(cell, 3))
    BREAK[what](data["experiment_metadata"], data["conditions"][0]["trials"])
    assert len(grid.problems(cell, data, users=3)) == 1


def test_a_user_given_up_may_have_failed_no_other():
    cell = NAMES["v2_qwen_inhouse_kernel_h0"]
    data = results(cell, 3)
    data["conditions"][0]["trials"][1]["failed"] = True
    assert grid.problems(cell, data, users=3)
    assert grid.problems(cell, data, users=3, lost=(1,)) == []
    assert grid.problems(cell, data, users=3, lost=(2,))


def test_the_spec_names_the_cell_not_its_estimate():
    from dataclasses import replace

    cell = NAMES["v2_qwen_mem0_kernel_h0"]
    assert grid.spec_sha256(cell) == grid.spec_sha256(
        replace(cell, seconds=1.0))
    assert grid.spec_sha256(cell) != grid.spec_sha256(cell, 2)
    assert len({grid.spec_sha256(c) for c in CELLS}) == 170


def test_a_ledger_line_cut_short_is_booked(tmp_path):
    """A job killed while it wrote: no statement printed after it."""
    name = "v1_gpt4o_mem0_kernel_h0"
    folder = tmp_path / "set_aside" / f"{name}_20261212T210000000000"
    folder.mkdir(parents=True)
    path = folder / "spend.jsonl"
    path.write_text(json.dumps({"run_id": f"g--{name}", "usd": 0.05,
                                "priced": True}) + '\n{"run_')
    found = grid.measured(path)[name]
    rate = grid.rate_usd(grid.by_name()[name])
    assert found["usd"] == pytest.approx(0.05 + rate) and rate > 0
    assert found["booked"] == rate and found["trials"] == 2


def test_another_agent_count_is_another_cell():
    cell = grid.by_name()["stress_qwen_inhouse_kernel_n6h0"]
    data = results(cell, 2)
    data["experiment_metadata"]["run_settings"]["stress"]["agents"] = 4
    assert grid.problems(cell, data, users=2) == ["agents is 4, not 6"]


def test_a_small_ceiling_leaves_room_for_the_first_user(tmp_path):
    """A cell's own ceiling can be well under a dollar."""
    spend = cost.SpendCeiling(str(tmp_path / "l"), 0.4, "r", estimate=0.1)
    assert spend.room()
    spend.add_trial(0, None)
    spend.add_trial(1, None)
    assert spend.room()  # 0.2, and one more like it
    spend.add_trial(2, None)
    spend.add_trial(3, None)
    assert not spend.room()


def test_the_cells_whose_timing_is_measured_run_alone():
    """Their late writes and stale reads are races a neighbour's load can
    move (AIOS docs/FULL_GRID.md, "On iLab: one job")."""
    rows = grid.plan(CELLS)
    alone = {r["name"] for r in rows if r["alone"]}
    assert alone == {c.name for c in CELLS if c.concurrency != "sequential"}
    assert len(alone) == 10
    assert all(r["alone"] is False for r in rows if r["name"] not in alone)


def test_the_plans_user_counts_are_the_cells():
    assert [r["users"] for r in grid.plan(CELLS)] == [c.users for c in CELLS]
    assert {r["users"] for r in grid.plan(CELLS, users=2)} == {2}
