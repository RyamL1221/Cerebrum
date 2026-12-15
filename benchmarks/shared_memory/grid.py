"""The full grid's cells (AIOS docs/FULL_GRID.md, "Decided", option (c);
Subtask 23a): 170 cells as data, their order, what each is expected to
take and cost, how each is run, and when a results file is that cell.

The driver, AIOS ``scripts/run_grid.py``, runs them; the analysis is
``grid_analysis.py`` and the judge window ``grid_judge.py``. No cell is
ever judged by the driver: every command built here holds ``--no-judge``.

    python -m benchmarks.shared_memory.grid list
    python -m benchmarks.shared_memory.grid statement [--ledger FILE]
    python -m benchmarks.shared_memory.grid plan --json
"""
import argparse
import hashlib
import json
import re
import sys
from collections import OrderedDict
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from benchmarks.shared_memory import cost, machine

LOCI = ("kernel", "replicated", "native")
# The assistant, as --assistant-model names it.
MODELS = {"qwen": "qwen2.5:7b:ollama", "gpt4o": "gpt-4o:azure",
          "llama": "llama3.1:8b:ollama"}
# memory.provider, by the backend's name in a method.
PROVIDERS = {"inhouse": "in-house", "mem0": "mem0", "graphiti": "graphiti",
             "amem": "amem"}
EXTRACTOR = "azure_openai/gpt-4o"
SNAPSHOT = "gpt-4o-2024-11-20"  # what azure/gpt-4o must answer as
SCHEDULES = {"v1": "users_v1_schedule.json", "v2": "users_v2_schedule.json"}
STAGES = ("v1", "core", "rest")
BLOCKS = ("v1", "v2", "stress", "ablation")


@dataclass(frozen=True)
class Cell:
    """One cell: the first ``users`` users of its dataset, one model, one
    backend, one locus, one condition."""

    block: str  # BLOCKS
    model: str
    backend: str
    locus: str
    users: int
    level: int = 0  # H
    condition: str = "h0"  # its name in this model, backend and block
    judged: bool = False
    stage: str = "rest"
    agents: int = 4
    concurrency: str = "sequential"
    fault: str = "none"
    control: Optional[str] = None
    ablate: Optional[str] = None
    variants: Optional[str] = None
    native_k: Optional[int] = None
    seconds: float = 0.0  # per user, expected

    @property
    def name(self) -> str:
        return "_".join((self.block, self.model, self.backend, self.locus,
                         self.condition))

    @property
    def method(self) -> str:
        return ("kernel_shared" if self.locus == "kernel"
                else f"{self.locus}_{self.backend}")

    @property
    def benchmark(self) -> str:
        return "v1" if self.block == "v1" else "v2"

    @property
    def dataset(self) -> str:
        return f"users_{self.benchmark}"

    @property
    def dataset_run(self) -> str:
        """The dataset's name in the results: the agent-count version."""
        return self.dataset if self.agents == 4 else f"agents_n{self.agents}"

    @property
    def paid(self) -> bool:
        """Whether any call of the cell goes to Azure."""
        return self.model == "gpt4o" or (
            self.backend != "inhouse" and self.control != "no_memory")

    @property
    def local_models(self) -> Tuple[str, ...]:
        """The Ollama models the cell may load."""
        chat = {"qwen": ("qwen2.5:7b",), "llama": ("llama3.1:8b",)}
        return (*chat.get(self.model, ()), "nomic-embed-text:latest")


# -- what a user takes and costs ----------------------------------------------
#
# Seconds per user and dollars per user, as docs/FULL_GRID.md's "Size and
# cost" measured or ruled them (Subtask 20), in the order of LOCI. They
# are the numbers the decided 255 hours and $1,130 were summed from.
V1_SECONDS = {
    ("qwen", "inhouse"): {0: (42.8, 31.9, 39.3), 1: (41.7, 29.5, 32.4),
                          2: (38.0, 30.8, 28.1)},
    ("qwen", "mem0"): {0: (44.8, 40.6, 34.6), 1: (43.2, 35.4, 35.4),
                       2: (42.8, 38.0, 32.2)},
    ("qwen", "graphiti"): {0: (56.4, 53.3, 53.9), 2: (57.1, 43.7, 43.9)},
    ("gpt4o", "inhouse"): {0: (7.4, 7.5, 7.1), 1: (7.6, 6.7, 6.5),
                           2: (7.0, 6.0, 5.8)},
    ("gpt4o", "mem0"): {0: (10.0, 12.3, 11.9), 1: (9.7, 10.8, 10.9),
                        2: (9.4, 9.9, 9.8)},
}
V1_SECONDS["llama", "inhouse"] = V1_SECONDS["qwen", "inhouse"]  # rule R1
V2_SECONDS = {
    ("qwen", "inhouse"): (94.8, 95.6, 68.9),
    ("qwen", "mem0"): (132.1, 98.6, 100.9),
    ("qwen", "graphiti"): (182.1, 184.4, 177.0),
    ("qwen", "amem"): (120.5, 118.8, 115.1),
    ("gpt4o", "inhouse"): (17.2, 15.5, 16.1),
    ("gpt4o", "mem0"): (48.6, 40.9, 42.8),
}
STRESS_SECONDS = {"qwen": (73.7, 64.4, 73.4), "gpt4o": (16.5, 15.9, 15.5)}
STRESS_OWN = {
    ("qwen", "n6conc"): (64.5, 80.3, 75.6),
    ("qwen", "n6flood10"): (83.1, 74.7, 69.5),
    ("qwen", "n6flood50"): (72.3, 79.7, 71.9),
    ("gpt4o", "n6flood10"): (16.9, 15.8, 15.5),
    ("gpt4o", "n6flood50"): (17.2, 18.6, 17.8),
}
ABLATION_SECONDS = {"qwen": 110.9, "gpt4o": 18.9}
NO_MEMORY_SECONDS = {"qwen": 31.2, "gpt4o": 12.5}
EXTRACTION_USD = {"v1": {"mem0": 0.065, "graphiti": 0.096},
                  "v2": {"mem0": 0.36, "graphiti": 0.42, "amem": 0.10}}
ASSISTANT_USD = {"v1": 0.0066, "v2": 0.019, "no_memory": 0.0085}
JUDGE_USD = {"gpt-5.4": 0.0058, "claude-sonnet-5.5": 0.0038}
ANCHORS = 330  # 165 pilot answers at each end of the window
ANCHORS_USD = 2.0
JUDGE_SECONDS = 0.85


def extraction_usd(cell: Cell) -> float:
    """Expected extraction dollars per user."""
    if cell.control == "no_memory":
        return 0.0
    return EXTRACTION_USD[cell.benchmark].get(cell.backend, 0.0)


def assistant_usd(cell: Cell) -> float:
    """Expected assistant (and v1 writer) dollars per user."""
    if cell.model != "gpt4o":
        return 0.0
    return ASSISTANT_USD[cell.control if cell.control == "no_memory"
                         else cell.benchmark]


# -- the cells ----------------------------------------------------------------

def _loci(make) -> List[Cell]:
    return [make(locus, i) for i, locus in enumerate(LOCI)]


def _v1() -> List[Cell]:
    out = []
    plan = [(m, b, (0, 1, 2)) for m in ("qwen", "gpt4o")
            for b in ("inhouse", "mem0")]
    plan += [("qwen", "graphiti", (0, 2)), ("llama", "inhouse", (0, 2))]
    for model, backend, levels in plan:
        for h in levels:
            out += _loci(lambda locus, i: Cell(
                "v1", model, backend, locus, 150, h, f"h{h}", judged=True,
                stage="v1", seconds=V1_SECONDS[model, backend][h][i]))
    return out


def _v2() -> List[Cell]:
    out = []
    plan = [("qwen", "inhouse", 150, {0: "core", 2: "core"}),
            ("gpt4o", "inhouse", 150, {0: "core", 2: "core"}),
            ("qwen", "mem0", 90, {0: "core", 2: "rest"}),
            ("qwen", "graphiti", 60, {0: "core", 2: "rest"}),
            ("qwen", "amem", 60, {0: "core", 2: "rest"}),
            ("gpt4o", "mem0", 60, {0: "rest", 2: "rest"})]
    for model, backend, users, levels in plan:
        for h, stage in levels.items():
            out += _loci(lambda locus, i: Cell(
                "v2", model, backend, locus, users, h, f"h{h}", judged=True,
                stage=stage, seconds=V2_SECONDS[model, backend][i]))
    out += [Cell("v2", model, "inhouse", "kernel", 150,
                 condition="no_memory", control="no_memory", stage="core",
                 seconds=NO_MEMORY_SECONDS[model])
            for model in ("qwen", "gpt4o")]
    out.append(Cell("v2", "qwen", "graphiti", "native", 60,
                    condition="h0_k30", judged=True, stage="core",
                    native_k=30, seconds=V2_SECONDS["qwen", "graphiti"][2]))
    return out


# The six conditions of the scored stress cells, N = 6.
SIX = {"n6h0": {}, "n6conc": {"concurrency": "concurrent"},
       **{f"n6{fault}": {"fault": fault} for fault in (
           "wrong_user", "missing_metadata", "flood10", "flood50")}}


def _stress() -> List[Cell]:
    out = []

    def add(model, backend, users, condition, agents, level, judged, stage,
            **flags):
        seconds = STRESS_OWN.get((model, condition)) \
            if backend == "inhouse" else None
        seconds = seconds or (STRESS_SECONDS[model] if backend == "inhouse"
                              else V2_SECONDS[model, backend])
        out.extend(_loci(lambda locus, i: Cell(
            "stress", model, backend, locus, users, level, condition,
            judged=judged, stage=stage, agents=agents, seconds=seconds[i],
            **flags)))

    for condition, flags in SIX.items():
        add("qwen", "inhouse", 90, condition, 6, 0, True, "core", **flags)
    for agents, level in ((3, 0), (12, 0), (3, 2), (6, 2), (12, 2)):
        add("qwen", "inhouse", 60, f"n{agents}h{level}", agents, level,
            False, "rest")
    for condition, flags in SIX.items():
        add("gpt4o", "inhouse", 60, condition, 6, 0, False, "rest", **flags)
    for condition in ("n6h0", "n6conc", "n6wrong_user"):
        add("qwen", "mem0", 30, condition, 6, 0, False, "rest",
            **SIX[condition])
    return out


# A kernel switch, the condition its effect shows under (docs/ABLATION.md,
# "The conditions") and that condition's flags. The full kernel under the
# same condition is a stress cell, or one of the three references below.
ABLATED = (
    ("barrier", "n6conc", {"concurrency": "concurrent"}),
    ("identity", "n6wrong_user", {"fault": "wrong_user"}),
    ("identity", "n6v2", {"variants": "profile_agent=V2", "level": 1}),
    ("visibility", "n6v3", {"variants": "assistant_agent=V3", "level": 1}),
    ("supersession", "n6h0", {}),
    ("forget_scope", "n6h0", {}),
    ("quota", "n6flood10", {"fault": "flood10"}),
    ("quota", "n6flood50", {"fault": "flood50"}),
    ("consumer_config", "n6v4", {"variants": "assistant_agent=V4",
                                 "level": 1}),
)
JUDGED_SWITCHES = ("block_format", "block_order", "budget", "threshold")


def _ablation() -> List[Cell]:
    q = ABLATION_SECONDS["qwen"]
    out = [Cell("ablation", "qwen", "inhouse", "kernel", 60,
                condition=f"{condition}-{switch}", ablate=switch, agents=6,
                stage="core", seconds=q, **flags)
           for switch, condition, flags in ABLATED]
    for condition, variants in (("n6v2", "profile_agent=V2"),
                                ("n6v3", "assistant_agent=V3"),
                                ("n6v4", "assistant_agent=V4")):
        out.append(Cell("ablation", "qwen", "inhouse", "kernel", 60, 1,
                        condition, variants=variants, agents=6,
                        stage="core", seconds=q))
    out.append(Cell("ablation", "qwen", "inhouse", "replicated", 60, 1,
                    "n6v4", variants="assistant_agent=V4", agents=6,
                    stage="core", seconds=q))
    for model, switches in (("qwen", JUDGED_SWITCHES),
                            ("gpt4o", JUDGED_SWITCHES[:2])):
        for switch in (None, *switches):
            out.append(Cell(
                "ablation", model, "inhouse", "kernel", 150,
                condition=f"n6h0_judged-{switch or 'full'}", judged=True,
                ablate=switch, agents=6,
                stage="rest" if switch in ("budget", "threshold")
                else "core", seconds=ABLATION_SECONDS[model]))
    for backend in ("graphiti", "amem"):
        out.append(Cell(
            "ablation", "qwen", backend, "kernel", 60,
            condition="h0-forget_scope", ablate="forget_scope",
            stage="core", seconds=V2_SECONDS["qwen", backend][0]))
    return out


def cells() -> List[Cell]:
    """Option (c)'s 170 cells in the decided order: v1, then option (b)'s
    other cells (``core``), then the rest; a stage's cells in the order
    of the table, so that a comparison's cells run close together."""
    found = _v1() + _v2() + _stress() + _ablation()
    return sorted(found, key=lambda c: (STAGES.index(c.stage),
                                        BLOCKS.index(c.block)))


def by_name() -> Dict[str, Cell]:
    found = cells()
    out = {c.name: c for c in found}
    assert len(out) == len(found), "two cells share a name"
    return out


# -- how a cell is run --------------------------------------------------------

def mode_args(cell: Cell, extractor: str = EXTRACTOR) -> List[str]:
    """``set_memory_mode.py``'s arguments for the cell's kernel. v2's are
    the v2 drivers' (Amendments 1 to 6); v1's are the pilots', with the
    60 s barrier of the Graphiti pilot. An agent-managed locus runs on a
    kernel with memory off, whose settings a replicated agent copies."""
    v1 = cell.benchmark == "v1"
    kernel = cell.locus == "kernel"
    out = ["--provider", PROVIDERS[cell.backend],
           "--kernel-memory", "on" if kernel else "off"]
    if kernel:
        out += ["--extract", "on" if v1 else "off"]
    out += ["--recency", "off" if v1 else "session",
            "--barrier-timeout-ms", "60000",
            "--k", "10" if v1 else "30",
            "--budget", "2000" if v1 else "300",
            "--supersession", "off" if v1 else "exclude",
            "--write-quota", "on" if cell.fault.startswith("flood")
            else "off",
            "--ablate", cell.ablate or "none",
            "--backend-llm", extractor]
    return out


def harness_args(cell: Cell, users: Optional[int] = None,
                 model: Optional[str] = None,
                 extractor: str = EXTRACTOR) -> List[str]:
    """``run_evaluation.py``'s arguments for the cell, but for its run
    id, output and ledger. Never a judge."""
    out = ["--no-judge", "--kernel-sessions", "on", "--halt-on-failure",
           "--dataset", cell.dataset, "--trials", str(users or cell.users),
           "--method", cell.method,
           "--assistant-model", model or MODELS[cell.model],
           "--extractor", extractor]
    if cell.locus == "kernel":
        out += ["--provider", PROVIDERS[cell.backend]]
    if cell.agents != 4:
        out += ["--agents", str(cell.agents)]
    if cell.variants:
        out += ["--variants", cell.variants]
    else:
        out += ["--heterogeneity", str(cell.level)]
        if cell.agents == 4 and cell.level:
            out += ["--schedule", "benchmarks/shared_memory/data/"
                    + SCHEDULES[cell.benchmark]]
    if cell.concurrency != "sequential":
        out += ["--concurrency", cell.concurrency]
    if cell.fault != "none":
        out += ["--fault", cell.fault]
    if cell.control:
        out += ["--control", cell.control]
    if cell.ablate:
        out += ["--ablate", cell.ablate]
    if cell.native_k:
        out += ["--native-k", str(cell.native_k)]
    return out


def spec_sha256(cell: Cell, users: Optional[int] = None) -> str:
    """What makes a cell this cell: how it is run, not what it is
    expected to take."""
    spec = {"cell": {k: v for k, v in asdict(cell).items()
                     if k not in ("seconds", "stage")},
            "users": users or cell.users,
            "mode": mode_args(cell), "harness": harness_args(cell)}
    return hashlib.sha256(json.dumps(spec, sort_keys=True).encode()
                          ).hexdigest()


# -- when a results file is the cell ------------------------------------------

def _bare(name: str) -> str:
    """A served model's name without its LiteLLM provider."""
    return name.split("/", 1)[-1]


def problems(cell: Cell, data: dict, users: Optional[int] = None,
             model: Optional[str] = None, extractor: str = EXTRACTOR,
             snapshot: str = SNAPSHOT,
             lost: Tuple[int, ...] = ()) -> List[str]:
    """Why a results file is not this cell, finished; [] when it is.
    ``lost``: users given up for this cell, whose trials may have failed.

    A file is taken for a cell only on what it records: its dataset,
    users in order, method, condition and kernel settings; no failed
    trial; no trial under a sleep, on battery or with the lid closed; and
    every call answered by the model it was asked of."""
    meta = data.get("experiment_metadata") or {}
    run = meta.get("run_settings") or {}
    snap = meta.get("config_snapshot") or {}
    conditions = data.get("conditions") or []
    trials = conditions[0]["trials"] if len(conditions) == 1 else []
    n = users or cell.users
    found = []

    def want(what: str, value: Any, expected: Any) -> None:
        if value != expected:
            found.append(f"{what} is {value!r}, not {expected!r}")

    ran = [t["trial_index"] for t in trials]
    if ran != list(range(n)):
        found.append(f"{len(ran)} trials, not users 0 to {n - 1}")
    failed = [t["trial_index"] for t in trials if t.get("failed")
              and t["trial_index"] not in lost]
    if failed:
        found.append(f"failed trials: {failed[:5]}")
    want("dataset", (meta.get("dataset") or {}).get("name"),
         cell.dataset_run)
    want("method", (meta.get("methods_run") or [None])[0], cell.method)
    want("judged", meta.get("judged"), False)
    heterogeneity = meta.get("heterogeneity") or {}
    want("H", heterogeneity.get("level"),
         1 if cell.variants else cell.level)
    if cell.agents == 4 and cell.level and not cell.variants:
        want("schedule", heterogeneity.get("schedule"),
             SCHEDULES[cell.benchmark][:-len(".json")])
    if cell.benchmark == "v2":
        stress = run.get("stress") or {}
        want("agents", stress.get("agents"), cell.agents)
        want("concurrency", stress.get("concurrency"), cell.concurrency)
        want("fault", stress.get("fault"), cell.fault)
        want("control", run.get("control"), cell.control)
        want("ablation", sorted(run.get("ablation") or {}),
             [cell.ablate] if cell.ablate else [])
        if cell.locus == "native":
            want("native k", run.get("native_k"), cell.native_k or 10)
    if cell.variants:
        agent, code = cell.variants.split("=")
        if any(t.get("variants_applied") != {agent: code} for t in trials
               if not t.get("failed")):
            found.append(f"variants are not {cell.variants}")
    want("provider", snap.get("provider"), PROVIDERS[cell.backend])
    want("kernel memory", snap.get("auto_inject"), cell.locus == "kernel")
    pipeline = snap.get("pipeline") or {}
    flags = dict(zip(*[iter(mode_args(cell))] * 2))
    want("k", pipeline.get("max_injected_memories"), int(flags["--k"]))
    want("budget", pipeline.get("max_memory_tokens"),
         int(flags["--budget"]))
    want("supersession", pipeline.get("supersession"),
         flags["--supersession"])
    want("write quota", bool((pipeline.get("write_quota") or {}).get(
        "enabled")), flags["--write-quota"] == "on")
    block = meta.get("extractor") or {}
    want("extractor", f"{block.get('provider')}/{block.get('model')}",
         extractor)
    asleep = {t["trial_index"]: why for t in trials
              for why in [machine.problems(t.get("machine"))] if why}
    if asleep:
        index = min(asleep)
        found.append(f"{len(asleep)} trials not under running conditions "
                     f"(user {index}: {', '.join(asleep[index])})")
    found += served_problems(cell, meta, model, snapshot)
    return found


def served_problems(cell: Cell, meta: dict, model: Optional[str] = None,
                    snapshot: str = SNAPSHOT) -> List[str]:
    """Calls answered by a model other than the one registered: the
    assistant's, and the extractor's where the backend extracts."""
    name, backend = (model or MODELS[cell.model]).rsplit(":", 1)
    wanted = snapshot if backend == "azure" else name
    found = []
    served = meta.get("served_models") or {}
    answers = served.get(f"{backend}/{name}") or {}
    if not answers or {_bare(a) for a in answers} != {wanted}:
        found.append(f"the assistant was served by {sorted(answers)}, not "
                     f"{wanted}")
    if set(served) - {f"{backend}/{name}"}:
        found.append(f"other models were asked: {sorted(served)}")
    if extraction_usd(cell):
        block = meta.get("extractor") or {}
        got = {_bare(a) for a in block.get("served_models") or []}
        expected = snapshot if block.get("provider") == "azure_openai" \
            else str(block.get("model"))
        if got != {expected}:
            found.append(f"the extractor was served by {sorted(got)}, not "
                         f"{expected}")
    return found


# -- the cost and time statement ----------------------------------------------

def expected(cell: Cell) -> Dict[str, float]:
    """A cell's expected hours, dollars and judgments."""
    return {"trials": cell.users,
            "hours": cell.users * cell.seconds / 3600,
            "extraction": cell.users * extraction_usd(cell),
            "assistant": cell.users * assistant_usd(cell),
            "judgments": cell.users if cell.judged else 0}


def rate_usd(cell: Cell) -> float:
    """What a trial of unknown spend is booked at."""
    return round(extraction_usd(cell) + assistant_usd(cell), 6)


def totals(found: List[Cell]) -> Dict[str, float]:
    rows = [expected(c) for c in found]
    out = {key: sum(r[key] for r in rows) for key in (
        "trials", "hours", "extraction", "assistant", "judgments")}
    out["cells"] = len(found)
    out["run_usd"] = out["extraction"] + out["assistant"]
    for judge, usd in JUDGE_USD.items():
        out[judge] = out["judgments"] * usd
    return out


def measured(*ledgers: Path) -> Dict[str, dict]:
    """The ledgers by cell: ``{cell: {usd, booked, trials}}``, where
    ``booked`` is the part that is an estimate. A cell's line names it in
    ``run_id``, after the last ``--``."""
    out: Dict[str, dict] = {}
    for path in (Path(p) for p in ledgers if Path(p).exists()):
        for line in filter(str.strip, path.read_text().splitlines()):
            try:
                row = json.loads(line)
            except ValueError:
                # A job killed while it wrote: a trial of unknown spend, of
                # the cell its folder names (with a stamp once set aside).
                name = re.sub(r"_\d{8}T\d+$", "", path.parent.name)
                row = {"run_id": name, "usd": rate_usd(by_name()[name])}
            cell = out.setdefault(str(row["run_id"]).rsplit("--", 1)[-1],
                                  {"usd": 0.0, "booked": 0.0, "trials": 0})
            cell["usd"] += row["usd"]
            cell["trials"] += 1
            if not row.get("priced"):
                cell["booked"] += row["usd"]
    return out


def statement(found: Optional[List[Cell]] = None,
              ledgers: Tuple[Path, ...] = ()) -> str:
    """Expected dollars and hours per block and in total, by stage, and
    what has been spent so far."""
    found = cells() if found is None else found
    spent = measured(*ledgers)
    head = (f"{'':<22}{'cells':>6}{'trials':>8}{'hours':>8}"
            f"{'extraction':>12}{'assistant':>11}{'spent':>10}")
    out = ["COST AND TIME STATEMENT: the full grid, option (c)", "", head]

    def row(name: str, chosen: List[Cell]) -> None:
        t = totals(chosen)
        usd = sum(spent.get(c.name, {}).get("usd", 0.0) for c in chosen)
        out.append(f"{name:<22}{t['cells']:>6}{t['trials']:>8,}"
                   f"{t['hours']:>8.1f}{'$%.0f' % t['extraction']:>12}"
                   f"{'$%.0f' % t['assistant']:>11}{'$%.2f' % usd:>10}")

    for block in BLOCKS:
        row(block, [c for c in found if c.block == block])
    row("all cells", found)
    out.append("")
    for i, stage in enumerate(STAGES, 1):
        chosen = [c for c in found if c.stage == stage]
        row(f"stage {i}: {stage}", chosen)
        out.append(f"  of which paid: {sum(c.paid for c in chosen)} cells; "
                   f"free: {sum(not c.paid for c in chosen)}")
    t = totals(found)
    judge_hours = (t["judgments"] + ANCHORS) * JUDGE_SECONDS / 3600
    judges = {name: t[name] for name in JUDGE_USD}
    judges["gpt-5.4"] += ANCHORS_USD
    total = t["run_usd"] + sum(judges.values())
    hours = t["hours"] + judge_hours
    out += [
        "",
        f"The judge window, after the last cell, approved apart: "
        f"{int(t['judgments']):,} answers, "
        + ", ".join(f"{name} ${usd:.0f}" for name, usd in judges.items())
        + f", {judge_hours:.1f} h.",
        f"TOTAL: ${total:,.0f} and {hours:.1f} h = {hours / 24:.1f} days "
        "(serial, this laptop; about 8 to 15 days at its fastest and "
        "slowest recorded speeds). With a 15% re-run allowance: "
        f"${total + 0.15 * t['run_usd']:,.0f} and "
        f"{(hours + 0.15 * t['hours']) / 24:.1f} days.",
        "Prices are list prices, with no cached-input discount; the "
        "invoice decides. Hours leave out each cell's kernel start and "
        "model load, about a minute.",
    ]
    booked = sum(c["booked"] for c in spent.values())
    if spent:
        out.append(
            f"Spent so far: ${sum(c['usd'] for c in spent.values()):.2f}, "
            f"of which ${booked:.2f} booked at the expected rate (trials "
            "whose spend could not be read).")
    return "\n".join(out)


def plan(found: List[Cell], users: Optional[int] = None) -> List[dict]:
    """The cells as the driver takes them."""
    return [{
        "name": c.name, "stage": c.stage, "block": c.block,
        "paid": c.paid, "users": users or c.users, "method": c.method,
        "locus": c.locus, "model": c.model, "backend": c.backend,
        "local_models": list(c.local_models), "rate_usd": rate_usd(c),
        "seconds": c.seconds, "mode": mode_args(c),
        "harness": harness_args(c, users), "sha256": spec_sha256(c, users),
        # Its races are timed: no cell runs beside it.
        "alone": c.concurrency != "sequential",
    } for c in found]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=("list", "statement", "plan",
                                            "check"))
    parser.add_argument("--ledger", type=Path, action="append",
                        default=[])
    parser.add_argument("--users", type=int)
    parser.add_argument("--cell")
    parser.add_argument("--results", type=Path)
    parser.add_argument("--lost", type=int, action="append", default=[])
    parser.add_argument("--model")
    parser.add_argument("--extractor", default=EXTRACTOR)
    parser.add_argument("--snapshot", default=SNAPSHOT)
    args = parser.parse_args(argv)
    found = cells()
    if args.command == "statement":
        print(statement(found, tuple(args.ledger)))
    elif args.command == "plan":
        print(json.dumps(plan(found, args.users)))
    elif args.command == "check":
        why = problems(by_name()[args.cell],
                       json.loads(args.results.read_text()), args.users,
                       args.model, args.extractor, args.snapshot,
                       tuple(args.lost))
        print("\n".join(why) or "complete")
        return 1 if why else 0
    else:
        for i, c in enumerate(found, 1):
            e = expected(c)
            print(f"{i:>3} {c.stage:<5} {c.name:<58} {c.users:>4} "
                  f"{e['hours']:>5.1f} h "
                  f"${e['extraction'] + e['assistant']:>6.2f}"
                  f"{'  judged' if c.judged else ''}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
