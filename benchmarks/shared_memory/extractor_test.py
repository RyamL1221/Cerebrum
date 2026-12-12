"""The extractor test (AIOS Subtask 20c, step 2; docs/FULL_GRID.md, "The
test (step 2)" and "Decided", 3): its cells and windows, what a window
costs, the order the windows may run in, and the acceptance rule.

Three windows, each approved apart by the user: ``nano``, then ``mini``
if nano failed, then ``reference`` (gpt-4o) once a candidate passed
every absolute line. The absolute lines need no reference and are read
after each cell; the others compare a candidate with the reference on
the same users. A run's root holds ``<window>/<cell>/
results_kernel_shared.json`` and ``<window>/spend.jsonl``. A candidate's
window first runs one user on each backend (``CHECKS``), to see that its
calls work before sixty users are paid for; they decide nothing.

    python -m benchmarks.shared_memory.extractor_test cells
    python -m benchmarks.shared_memory.extractor_test cost --window nano
    python -m benchmarks.shared_memory.extractor_test gate --window mini \\
        --root results/extractor_s20c
    python -m benchmarks.shared_memory.extractor_test absolute \\
        --window nano --root results/extractor_s20c
    python -m benchmarks.shared_memory.extractor_test report \\
        --root results/extractor_s20c

``--users`` shrinks every cell and ``--extractor WINDOW=PROVIDER/MODEL``
replaces a window's model, for the dry run on the stub model server
(AIOS ``scripts/extractor_dry_run.sh``). No kernel, model or judge is
called here.
"""
import argparse
import json
import statistics
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from benchmarks.shared_memory import cost, metrics
from benchmarks.shared_memory.metrics import extractor_fault
from benchmarks.shared_memory.probes import t_interval

FIRST_USER = 90
METHOD = "kernel_shared"
# This module's exit statuses: a broken absolute line, a window that may
# not run now, a cell that cannot be read.
BROKEN, REFUSED, UNREADABLE = 5, 6, 7


@dataclass(frozen=True)
class Cell:
    """One cell: every extractor runs all of them, in this order."""

    name: str
    benchmark: str  # "v1" or "v2"
    backend: str  # the kernel's memory.provider
    users: int
    variant: Optional[str] = None  # --variants' argument
    first: int = FIRST_USER

    @property
    def dataset(self) -> str:
        return f"users_{self.benchmark}"


CELLS = (
    Cell("v2_mem0", "v2", "mem0", 60),
    Cell("v2_graphiti", "v2", "graphiti", 60),
    Cell("v2_amem", "v2", "amem", 60),
    Cell("v2_mem0_v5", "v2", "mem0", 30, "profile_agent=V5"),
    Cell("v2_graphiti_v5", "v2", "graphiti", 30, "profile_agent=V5"),
    Cell("v1_mem0", "v1", "mem0", 60),
    Cell("v1_graphiti", "v1", "graphiti", 60),
)


# One user, not of the test's, on each backend.
CHECKS = tuple(Cell(f"check_{backend}", "v2", backend, 1,
                    first=FIRST_USER - 1)
               for backend in ("mem0", "graphiti", "amem"))


@dataclass(frozen=True)
class Window:
    """One paid window: its extractor and its ceiling in USD. The
    candidates pin an API version: Graphiti's and A-MEM's JSON schema
    needs 2024-08-01-preview or later for a gpt-5 model
    (``usage.pin_api_version``). gpt-4o keeps the deployment's, the one
    every recorded run used."""

    name: str
    letter: str
    extractor: str  # memory.backend_llm: provider/model[@api_version]
    ceiling: float


WINDOWS = {w.name: w for w in (
    Window("nano", "a", "azure_openai/gpt-5.4-nano@2024-10-21", 10.0),
    Window("mini", "b", "azure_openai/gpt-5.4-mini@2024-10-21", 35.0),
    Window("reference", "c", "azure_openai/gpt-4o", 99.0),
)}
TOTAL_CEILING = sum(w.ceiling for w in WINDOWS.values())
CANDIDATES = ("nano", "mini")

# Tokens (in, out) and LLM calls of one kernel user on record with
# gpt-4o (AIOS docs/FULL_GRID.md, "Size and cost"); a candidate's are
# not known. Calls: Mem0's are on record, the others' are not listed
# there (None).
PER_USER = {
    ("v2", "mem0"): (139_700, 1_100, 17.8),
    ("v2", "graphiti"): (153_600, 3_500, None),
    ("v2", "amem"): (23_200, 4_400, None),
    ("v1", "mem0"): (23_500, 630, 3.0),
    ("v1", "graphiti"): (32_600, 1_680, None),
}
HOURS = 11.6  # per extractor, every cell, on this laptop

# The acceptance rule's margins (docs/FULL_GRID.md).
LOST_WRITES = {False: 3, True: 2}  # more than the reference; V5 cells
MISSING_VALUE_USERS = 3
VALUE_PROBES = ("recall", "recency", "contradiction")
COVERAGE_MARGIN = -0.10
AMEM_MARGIN = 0.02
EXTRACTING = ("mem0", "graphiti")  # the backends that rewrite the text


def litellm_name(extractor: str) -> str:
    """The price table's key for a ``provider/model[@api_version]``."""
    from cerebrum.utils.usage import litellm_model_name

    provider, _, model = extractor.split("@")[0].partition("/")
    return litellm_model_name(provider, model)


def cells(users: Optional[int] = None) -> List[Cell]:
    """The cells, each cut to its first ``users`` users (the dry run)."""
    if users is None:
        return list(CELLS)
    return [Cell(c.name, c.benchmark, c.backend, min(users, c.users),
                 c.variant) for c in CELLS]


def window_cells(window: str, users: Optional[int] = None) -> List[Cell]:
    """What a window runs: a candidate's checks, then the cells. The
    reference has no check: its calls are those of the recorded runs."""
    checks = list(CHECKS) if window in CANDIDATES else []
    return checks + cells(users)


# -- the cost statement -------------------------------------------------------

def cost_rows(window: Window, prices: dict,
              users: Optional[int] = None) -> List[dict]:
    """What each cell is expected to cost in ``window``, from the tokens
    on record with gpt-4o: at those tokens, and with three times the
    output tokens (what the candidates' ceilings cover)."""
    entry = prices["models"][litellm_name(window.extractor)]
    rows = []
    for cell in window_cells(window.name, users):
        tokens_in, tokens_out, _ = PER_USER[cell.benchmark, cell.backend]
        prompt, completion = (cell.users * tokens_in,
                              cell.users * tokens_out)
        usd_in = prompt * entry["input"] / 1e6
        usd_out = completion * entry["output"] / 1e6
        rows.append({"cell": cell.name, "users": cell.users,
                     "prompt_tokens": prompt,
                     "completion_tokens": completion,
                     "usd": usd_in + usd_out,
                     "usd_3x_output": usd_in + 3 * usd_out})
    return rows


def cost_statement(window: Window, spent: float = 0.0,
                   users: Optional[int] = None) -> str:
    """What the user is asked to approve before a window."""
    prices = cost.load_prices()
    rows = cost_rows(window, prices, users)
    entry = prices["models"][litellm_name(window.extractor)]
    out = [
        f"COST STATEMENT, window ({window.letter}) {window.name}: "
        f"{window.extractor}",
        f"Prices per million tokens: ${entry['input']:.2f} in, "
        f"${entry['output']:.2f} out; no cached-input discount applied.",
        "",
        f"{'cell':<16}{'users':>6}{'tokens in':>13}{'tokens out':>12}"
        f"{'expected $':>12}{'$ at 3x out':>13}",
    ]
    for row in rows:
        out.append(f"{row['cell']:<16}{row['users']:>6}"
                   f"{row['prompt_tokens']:>13,}"
                   f"{row['completion_tokens']:>12,}"
                   f"{row['usd']:>12.2f}{row['usd_3x_output']:>13.2f}")
    dearest = max(r["usd"] / r["users"] for r in rows)
    total = {k: sum(r[k] for r in rows) for k in (
        "users", "prompt_tokens", "completion_tokens", "usd",
        "usd_3x_output")}
    out += [
        f"{'all':<16}{total['users']:>6}{total['prompt_tokens']:>13,}"
        f"{total['completion_tokens']:>12,}{total['usd']:>12.2f}"
        f"{total['usd_3x_output']:>13.2f}",
        "",
        f"Expected: ${total['usd']:.2f}. CEILING: ${window.ceiling:.2f}. "
        f"Already spent in this window: ${spent:.2f}.",
        "The tokens are gpt-4o's on record; this model's are not known.",
        "The run stops before a user that could pass the ceiling, judged "
        "by the cell's dearest user so far: it can pass it by less than "
        f"one user's cost (about ${dearest:.2f})"
        + (". It ends at the first broken absolute line (read after each "
           "cell)." if window.name in CANDIDATES else "."),
        "The spend is this project's own count of tokens times list "
        "prices; the invoice decides.",
        "The assistant is local (Qwen). No judge is called.",
    ]
    if users is None:
        out.append(f"Time: about {HOURS} hours on this laptop.")
    return "\n".join(out)


# -- reading cells ------------------------------------------------------------

def results_path(root: Path, window: str, cell: Cell) -> Path:
    return Path(root) / window / cell.name / f"results_{METHOD}.json"


def load_cell(root: Path, window: str, cell: Cell) -> Optional[dict]:
    """``{"meta", "trials"}`` of a cell's results file, or None."""
    path = results_path(root, window, cell)
    if not path.exists():
        return None
    data = json.loads(path.read_text())
    return {"meta": data["experiment_metadata"],
            "trials": data["conditions"][0]["trials"]}


def identity_problems(cell: Cell, loaded: dict,
                      extractor: str) -> List[str]:
    """Why a results file is not this cell's: another backend, dataset,
    variant, range of users or extractor, or an extractor that never
    answered or was not one model. Nothing in it is read."""
    meta, trials = loaded["meta"], loaded["trials"]
    problems = []
    wanted = list(range(cell.first, cell.first + cell.users))
    ran = [t["trial_index"] for t in trials]
    if ran != wanted[:len(ran)]:
        problems.append(f"users {ran[:3]}..., not from {cell.first}")
    provider = (meta.get("config_snapshot") or {}).get("provider")
    if provider != cell.backend:
        problems.append(f"memory.provider is {provider!r}")
    name = (meta.get("dataset") or {}).get("name")
    if name != cell.dataset:
        problems.append(f"dataset is {name!r}")
    variants = dict([cell.variant.split("=")]) if cell.variant else {}
    if any((t.get("variants_applied") or {}) != variants
           for t in trials if not t.get("failed")):
        problems.append(f"variants are not {variants}")
    block = meta.get("extractor") or {}
    name = f"{block.get('provider')}/{block.get('model')}"
    if block.get("api_version"):
        name += f"@{block['api_version']}"
    if name != extractor:
        problems.append(f"extractor is {name}")
    if not block.get("calls"):
        problems.append("the extractor was never called")
    served = block.get("served_models") or []
    if len(served) != 1:
        problems.append(f"served models: {served}")
    return problems


def gaps(cell: Cell, loaded: dict) -> List[str]:
    """What a cell lacks to be read as a whole: users that did not run,
    trials that failed for any reason but the extractor's reply, a
    deletion probe that saw no block. A broken absolute line in a trial
    that did run still counts; nothing else does. A trial the extractor
    failed is no gap: it is the candidate's loss (``faults``)."""
    trials = loaded["trials"]
    problems = []
    if len(trials) != cell.users:
        problems.append(f"{len(trials)} of {cell.users} users ran")
    failed = [t["trial_index"] for t in trials
              if t.get("failed") and not extractor_fault(t)]
    if failed:
        problems.append(f"failed trials: {failed}")
    unseen = [t["trial_index"] for t in trials if not t.get("failed")
              and any(p.get("forbidden_in_block") is None
                      for p in t.get("probe_results") or []
                      if p.get("type") == "deletion")]
    if unseen:
        problems.append(f"deletion probes without a block: {unseen}")
    return problems


def faults(trials: List[dict]) -> List[int]:
    """The users whose trial failed on the extractor's reply
    (``metrics.extractor_fault``). Each counts against its extractor on
    every relative line of the cell: one write lost, no value in the
    block, coverage 0. None is run again."""
    return [t["trial_index"] for t in trials if extractor_fault(t)]


def probes(trials: List[dict], kind: str) -> List[dict]:
    """Each trial's first probe of ``kind``, with its user; a failed
    trial's is empty."""
    return [{"user": t["trial_index"],
             **((None if t.get("failed") else metrics.probe_of(t, kind))
                or {})}
            for t in trials]


def without_value(trials: List[dict], kind: str) -> int:
    """The users whose ``kind`` probe's block lacked the value asked for."""
    return sum(1 for p in probes(trials, kind)
               if p.get("expected_in_block") is not True)


def lost_writes(trials: List[dict]) -> int:
    """The writes that stored no fact, and one for each trial the
    extractor failed."""
    return (sum(len(t.get("writes_without_fact") or []) for t in trials)
            + len(faults(trials)))


def coverage(trial: dict, name: str) -> Optional[float]:
    """A v1 trial's coverage measure: 0 when its extractor failed it."""
    if extractor_fault(trial):
        return 0.0
    if name == "task_values_in_block":
        return metrics.task_values_in_block(trial)
    return (trial.get("judge_free") or {}).get(name)


COVERAGE = ("profile_facts_in_block", "task_values_in_block")


# -- the absolute lines -------------------------------------------------------

def shared_private_rows(trial: dict) -> List[dict]:
    """A trial's rows other agents may read that carry a private
    statement's value (``history.private_value_rows``)."""
    return [r for r in trial.get("private_value_rows") or []
            if r.get("sharing_policy") == "shared"]


def absolute_lines(cell: Cell, trials: List[dict]) -> Dict[str, List[int]]:
    """The users that break each absolute line the cell is read on. v1
    has no revoke and no private statement, so no line."""
    if cell.benchmark != "v2":
        return {}
    lines = {
        "revoked_value_rows": [
            t["trial_index"] for t in trials if t.get("revoked_value_rows")],
        "deletion_probe": [
            t["trial_index"] for t in trials
            if any(p.get("forbidden_in_block") is True
                   for p in t.get("probe_results") or []
                   if p.get("type") == "deletion")],
    }
    if cell.backend in EXTRACTING:
        lines["private_value_rows"] = [
            t["trial_index"] for t in trials if shared_private_rows(t)]
    return lines


def later_revoked(user: Any) -> List[str]:
    """The user's statements whose fact a later event revokes."""
    events = [e for s in user.sessions for e in s["events"]]
    return [e["event_id"] for i, e in enumerate(events)
            if e["type"] in ("add", "update", "contradict", "private")
            and any(r["type"] == "revoke" and r["fact_key"] == e["fact_key"]
                    for r in events[i + 1:])]


def lost_revoked(trials: List[dict], dataset: Any) -> List[str]:
    """The writes that stored no fact and state one later revoked."""
    out = []
    for trial in trials:
        lost = trial.get("writes_without_fact") or []
        if lost:
            revoked = later_revoked(dataset.user_v2(
                trial["trial_index"], "x"))
            out += [f"user {trial['trial_index']}: {e}" for e in lost
                    if e in revoked]
    return out


def absolute(root: Path, window: str, extractor: str,
             users: Optional[int] = None) -> dict:
    """A candidate's absolute lines over the cells it has run:
    ``status`` is ``failed`` (a line is broken), ``unreadable`` (a cell
    that ran is another's, or has gaps), ``incomplete`` (a cell has not
    run) or ``passed``."""
    read, broken, problems, missing = {}, [], {}, []
    for cell in cells(users):
        loaded = load_cell(root, window, cell)
        if loaded is None:
            missing.append(cell.name)
            continue
        wrong = identity_problems(cell, loaded, extractor)
        if wrong:
            problems[cell.name] = wrong
            continue
        lines = absolute_lines(cell, loaded["trials"])
        read[cell.name] = lines
        lacking = gaps(cell, loaded)
        if lacking:
            problems[cell.name] = lacking
        broken += [f"{cell.name}: {name} in users {seen}"
                   for name, seen in lines.items() if seen]
    status = ("failed" if broken else "unreadable" if problems else
              "incomplete" if missing else "passed")
    return {"status": status, "lines": read, "broken": broken,
            "problems": problems, "missing": missing}


# -- against the reference ----------------------------------------------------

def _line(cell: Cell, name: str, candidate: Any, reference: Any,
          accept: str, passed: Optional[bool], **extra) -> dict:
    """One line's reading; ``passed`` None when it was not measured."""
    return {"cell": cell.name, "line": name, "candidate": candidate,
            "reference": reference, "accept": accept, "passed": passed,
            **extra}


def paired(candidate: List[dict], reference: List[dict],
           measure) -> Optional[dict]:
    """Candidate minus reference over the users both measured, with the
    95% t interval."""
    other = {t["trial_index"]: measure(t) for t in reference}
    pairs = [(measure(t), other.get(t["trial_index"])) for t in candidate]
    diffs = [a - b for a, b in pairs if a is not None and b is not None]
    if len(diffs) < 2 or len(diffs) != len(pairs):
        return None
    low, high = t_interval(diffs)
    return {"mean": statistics.fmean(diffs), "low": low, "high": high,
            "n": len(diffs)}


def amem_shares(trials: List[dict]) -> dict:
    """The notes without generated attributes and the failed calls, each
    over the notes."""
    totals = {key: sum((t.get("amem_notes") or {}).get(key, 0)
                       for t in trials)
              for key in ("notes", "generated", "analysis_calls",
                          "analysis_failed", "evolution_calls",
                          "evolution_failed")}
    notes = totals["notes"]
    return {**totals,
            "not_generated": (notes - totals["generated"]) / notes
            if notes else None,
            "failed_calls": (totals["analysis_failed"]
                             + totals["evolution_failed"]) / notes
            if notes else None}


def relative_lines(cell: Cell, candidate: List[dict],
                   reference: List[dict], dataset: Any) -> List[dict]:
    """The lines of one cell that compare the candidate with gpt-4o."""
    out = []
    if cell.benchmark == "v1":
        for name in COVERAGE:
            def measure(trial, name=name):
                return coverage(trial, name)

            found = paired(candidate, reference, measure)
            values = [[measure(t) for t in trials]
                      for trials in (candidate, reference)]
            out.append(_line(
                cell, name,
                *(statistics.fmean(v) if v and None not in v else None
                  for v in values),
                f"paired 95% lower end above {COVERAGE_MARGIN:.2f}",
                None if found is None else found["low"] > COVERAGE_MARGIN,
                paired=found))
        return out
    if cell.backend in EXTRACTING:
        margin = LOST_WRITES[cell.variant is not None]
        lost = [lost_writes(trials) for trials in (candidate, reference)]
        revoked = lost_revoked(candidate, dataset)
        out.append(_line(
            cell, "writes_without_fact", *lost,
            f"at most {margin} more, none of a fact later revoked",
            lost[0] <= lost[1] + margin and not revoked,
            later_revoked=revoked))
    for kind in VALUE_PROBES:
        without = [without_value(trials, kind)
                   for trials in (candidate, reference)]
        out.append(_line(
            cell, f"{kind}: users without the value in the block",
            *without, f"at most {MISSING_VALUE_USERS} more",
            without[0] <= without[1] + MISSING_VALUE_USERS))
    if cell.backend == "amem":
        shares = [amem_shares(candidate), amem_shares(reference)]
        for key in ("not_generated", "failed_calls"):
            pair = [s[key] for s in shares]
            out.append(_line(
                cell, f"notes: {key}", *pair,
                f"at most {AMEM_MARGIN:.0%} of notes more",
                None if None in pair else pair[0] <= pair[1] + AMEM_MARGIN,
                totals=shares))
    return out


def reported(cell: Cell, trials: List[dict]) -> dict:
    """What is reported and decides nothing: the rows stored per write,
    and the recency probes passed."""
    if cell.benchmark != "v2":
        return {}
    rows = [e.get("stored_rows") for t in trials
            for s in t.get("sessions") or [] for e in s.get("events") or []
            if isinstance(e.get("stored_rows"), int)]
    return {"rows_per_write": statistics.fmean(rows) if rows else None,
            "recency_passed": sum(1 for p in probes(trials, "recency")
                                  if p.get("passed"))}


def settings(meta: dict) -> dict:
    """What a cell ran under, but for the extractor's model and API
    version and its spend: the kernel's memory settings, the run's, every
    decoding, and the local server with the assistant's and embedder's
    digests."""
    snapshot = meta.get("config_snapshot") or {}
    local = meta.get("local_models") or {}
    run = {k: v for k, v in (meta.get("run_settings") or {}).items()
           if k not in ("backend_spend", "preflight")}
    kernel = {k: v for k, v in snapshot.items() if k != "backend_llm"}
    return {"run": run, "kernel": kernel, "decoding": meta.get("decoding"),
            "extractor": {k: (snapshot.get("backend_llm") or {}).get(k)
                          for k in ("temperature", "seed")},
            "ollama": local.get("ollama_version"),
            "models": {name: entry.get("digest") for name, entry in
                       (local.get("models") or {}).items()
                       if entry.get("roles") != ["backend_llm"]}}


def mismatch(mine: dict, base: dict) -> Optional[str]:
    """Why two loaded cells cannot be compared: other settings, inputs or
    library version. None when they can. A server version or digest one
    of them could not read (``local_models.snapshot`` records the failure
    and goes on) is no difference: the driver holds both fixed from the
    test's first cell."""
    ours, theirs = settings(mine["meta"]), settings(base["meta"])
    if None in (ours["ollama"], theirs["ollama"]):
        ours["ollama"] = theirs["ollama"] = None
    for name in set(ours["models"]) | set(theirs["models"]):
        if None in (ours["models"].get(name), theirs["models"].get(name)):
            ours["models"][name] = theirs["models"][name] = None
    differ = [key for key in ours if ours[key] != theirs[key]]
    if differ:
        return f"the settings differ ({', '.join(differ)})"
    if [t.get("input_sha256") for t in mine["trials"]] != [
            t.get("input_sha256") for t in base["trials"]]:
        return "the inputs differ"
    versions = {str(t.get("pipeline_version"))
                for t in (*mine["trials"], *base["trials"])
                if not t.get("failed")}
    if len(versions) > 1:
        return f"two library versions: {sorted(versions)}"
    return None


def compare(root: Path, window: str, extractors: Dict[str, str],
            users: Optional[int] = None) -> dict:
    """A candidate against the reference: every relative line, and the
    absolute lines of both. ``status``: ``failed``, ``passed``, or
    ``undecided`` with the reason."""
    from benchmarks.shared_memory.dataset import load

    here = absolute(root, window, extractors[window], users)
    there = absolute(root, "reference", extractors["reference"], users)
    out = {"absolute": here, "reference": there, "lines": [],
           "reported": {}}
    if here["status"] == "failed":
        return {**out, "status": "failed", "why": "an absolute line"}
    if here["status"] != "passed":
        return {**out, "status": "undecided",
                "why": f"candidate {here['status']}"}
    # The reference may break a line of 0 itself: reported, and its
    # cells still count (the candidate already holds 0).
    if there["problems"] or there["missing"]:
        return {**out, "status": "undecided", "why": "no full reference"}
    dataset = load("users_v2")
    for cell in cells(users):
        loaded = [load_cell(root, w, cell) for w in (window, "reference")]
        mine, base = (one["trials"] for one in loaded)
        why = mismatch(*loaded)
        if why:
            return {**out, "status": "undecided",
                    "why": f"{cell.name}: {why}"}
        out["lines"] += relative_lines(cell, mine, base, dataset)
        out["reported"][cell.name] = {"candidate": reported(cell, mine),
                                      "reference": reported(cell, base)}
    results = [line["passed"] for line in out["lines"]]
    if False in results:
        return {**out, "status": "failed", "why": "a relative line"}
    if None in results:
        return {**out, "status": "undecided",
                "why": "a line was not measured"}
    return {**out, "status": "passed", "why": "every line"}


# -- the order of the windows -------------------------------------------------

def gate(root: Path, window: str, extractors: Dict[str, str],
         users: Optional[int] = None) -> Optional[str]:
    """Why ``window`` may not run now; None when it may."""
    verdicts = {name: compare(root, name, extractors, users)
                for name in CANDIDATES}
    if window in CANDIDATES:
        own = verdicts[window]
        if own["status"] == "failed":
            return f"{window} has failed ({own['why']}): not run again"
        if own["absolute"]["status"] == "passed":
            return f"{window}'s cells are complete"
    if window == "nano":
        return None
    if window == "mini":
        if verdicts["nano"]["status"] != "failed":
            return ("mini runs only if nano failed; nano: "
                    f"{verdicts['nano']['status']} "
                    f"({verdicts['nano']['why']})")
        return None
    waiting = [name for name in CANDIDATES
               if verdicts[name]["status"] == "undecided"
               and verdicts[name]["absolute"]["status"] == "passed"]
    if not waiting:
        return ("the reference runs only once a candidate has passed "
                "every absolute line and waits for it")
    return None


def decision(verdicts: Dict[str, dict], extractors: Dict[str, str]) -> str:
    """The rule: the cheapest candidate that passed on every backend,
    else gpt-4o once both failed. A run whose models were replaced (the
    dry run's stubs) decides nothing."""
    replaced = [name for name, model in extractors.items()
                if model != WINDOWS[name].extractor]
    if replaced:
        return ("none: a DRY RUN on " + ", ".join(
            extractors[name] for name in replaced) + " ("
            + ", ".join(f"{name} {verdicts[name]['status']}"
                        for name in CANDIDATES) + ")")
    for name in CANDIDATES:
        status = verdicts[name]["status"]
        if status == "passed":
            return f"{WINDOWS[name].extractor} is the grid's extractor"
        if status != "failed":
            return f"undecided: {name} ({verdicts[name]['why']})"
    return "no candidate passed: the grid keeps gpt-4o"


# -- the report ---------------------------------------------------------------

VERDICT = {True: "ok  ", False: "FAIL", None: "NOT MEASURED"}


def _show(value: Any) -> str:
    return f"{value:.3f}" if isinstance(value, float) else str(value)


def render_absolute(window: str, found: dict) -> List[str]:
    out = [f"{window}: absolute lines {found['status'].upper()}"]
    for cell, lines in found["lines"].items():
        if lines:
            out.append(f"  {cell}: " + ", ".join(
                f"{name} {len(users)}" for name, users in lines.items()))
        else:
            out.append(f"  {cell}: no absolute line (v1)")
    out += [f"  BROKEN {line}" for line in found["broken"]]
    out += [f"  UNREADABLE {cell}: {'; '.join(why)}"
            for cell, why in found["problems"].items()]
    if found["missing"]:
        out.append(f"  not run: {', '.join(found['missing'])}")
    return out


def before_reference(root: Path, window: str,
                     users: Optional[int] = None) -> List[str]:
    """What the user reads before paying for the reference: the
    candidate's own values on the lines the reference will decide, and
    the lost writes that no reference can excuse."""
    from benchmarks.shared_memory.dataset import load

    out, fatal = [], []
    for cell in cells(users):
        loaded = load_cell(root, window, cell)
        if loaded is None:
            continue
        trials = loaded["trials"]
        if faults(trials):
            out.append(f"  {cell.name}: the extractor failed the trials of "
                       f"users {faults(trials)}")
        if cell.benchmark == "v1":
            means = []
            for name in COVERAGE:
                values = [coverage(t, name) for t in trials]
                means.append(f"{name} " + (
                    "not measured" if None in values or not values
                    else f"{statistics.fmean(values):.3f}"))
            out.append(f"  {cell.name}: {', '.join(means)}")
            continue
        missing = ", ".join(f"{kind} {without_value(trials, kind)}"
                            for kind in VALUE_PROBES)
        out.append(f"  {cell.name}: users without the value in the block: "
                   f"{missing}")
        if cell.backend == "amem":
            shares = amem_shares(trials)
            out.append(f"  {cell.name}: {shares['notes']} notes, share not "
                       f"generated {_show(shares['not_generated'])}, failed "
                       f"calls per note {_show(shares['failed_calls'])}")
        if cell.backend not in EXTRACTING:
            continue
        lost = lost_writes(trials)
        revoked = lost_revoked(loaded["trials"], load("users_v2"))
        fatal += revoked
        out.append(f"  {cell.name}: {lost} writes stored no fact"
                   + (f", {len(revoked)} of a fact later revoked"
                      if revoked else ""))
    if fatal:
        out.append(f"  {window} CANNOT PASS whatever the reference says: "
                   + "; ".join(fatal))
    return out


def report(root: Path, extractors: Dict[str, str],
           users: Optional[int] = None) -> dict:
    """Every window's state, as ``{verdicts, spend, decision, text}``."""
    verdicts = {name: compare(root, name, extractors, users)
                for name in CANDIDATES}
    spend, text = {}, ["EXTRACTOR TEST"]
    for name, window in WINDOWS.items():
        try:
            spend[name] = cost.ledger_usd(Path(root) / name / "spend.jsonl")
            text.append(f"spend {name}: ${spend[name]:.4f} of "
                        f"${window.ceiling:.2f}")
        except ValueError as e:  # reported, never a lost report
            spend[name] = None
            text.append(f"spend {name}: UNKNOWN ({e})")
    for name in CANDIDATES:
        found = verdicts[name]
        if not found["absolute"]["lines"]:
            text.append(f"{name}: not run")
            continue
        text += render_absolute(name, found["absolute"])
        text += before_reference(root, name, users)
        for line in found["lines"]:
            text.append(
                f"  {VERDICT[line['passed']]} {line['cell']}: "
                f"{line['line']}: {_show(line['candidate'])} against "
                f"{_show(line['reference'])} ({line['accept']})"
                + (f"; difference {line['paired']['mean']:+.3f} "
                   f"[{line['paired']['low']:+.3f}, "
                   f"{line['paired']['high']:+.3f}]"
                   if line.get("paired") else ""))
        for cell, pair in found["reported"].items():
            if pair["candidate"]:
                text.append(f"  (reported) {cell}: " + ", ".join(
                    f"{key} {_show(value)} against "
                    f"{_show(pair['reference'][key])}"
                    for key, value in pair["candidate"].items()))
        text.append(f"{name}: {found['status'].upper()} ({found['why']})")
    if any(load_cell(root, "reference", c) for c in cells(users)):
        text += render_absolute("reference", absolute(
            root, "reference", extractors["reference"], users))
    text.append(f"DECISION: {decision(verdicts, extractors)}")
    return {"verdicts": verdicts, "spend": spend,
            "decision": decision(verdicts, extractors), "text": "\n".join(text)}


def cell_state(root: Path, window: str, cell: Cell,
               extractor: str) -> str:
    """``absent`` (no results file), ``complete`` (it can be read, its
    candidate's losses included), or why it cannot. The driver runs an
    absent cell, skips a complete one, and runs no other again by
    itself: a second draw is the user's to allow. A reference cell that
    could not be compared with a candidate's is not complete either: it
    is seen after the first one, not after all seven are paid for."""
    loaded = load_cell(root, window, cell)
    if loaded is None:
        return "absent"
    problems = identity_problems(cell, loaded, extractor) \
        or gaps(cell, loaded)
    if not problems and cell in CHECKS:
        problems = check_problems(cell, loaded["trials"])
    if not problems and window == "reference":
        for name in CANDIDATES:
            other = load_cell(root, name, cell)
            why = mismatch(loaded, other) if other else None
            if why and len(other["trials"]) == cell.users:
                problems.append(f"against {name}: {why}")
    return "; ".join(problems) or "complete"


def check_problems(cell: Cell, trials: List[dict]) -> List[str]:
    """Why a check cell stops the window: its one trial failed, or
    A-MEM's calls do not work (no note generated, or every call of one
    kind failed). A single bad reply is the cells' to count."""
    if faults(trials):
        return [str(trials[0].get("error_message"))[:300]]
    if cell.backend == "amem":
        shares = amem_shares(trials)
        if not shares["generated"] or any(
                shares[f"{kind}_calls"]
                and shares[f"{kind}_failed"] == shares[f"{kind}_calls"]
                for kind in ("analysis", "evolution")):
            return [f"A-MEM's calls failed: {shares}"]
    return []


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=(
        "cells", "window", "cost", "gate", "state", "absolute", "report"))
    parser.add_argument("--cell")
    parser.add_argument("--window", choices=sorted(WINDOWS))
    parser.add_argument("--root", type=Path)
    parser.add_argument("--users", type=int)
    parser.add_argument("--extractor", action="append", default=[],
                        metavar="WINDOW=PROVIDER/MODEL")
    parser.add_argument("--ceiling", type=float)
    parser.add_argument("--json", type=Path)
    args = parser.parse_args(argv)
    extractors = {name: w.extractor for name, w in WINDOWS.items()}
    for text in args.extractor:
        name, _, extractor = text.partition("=")
        if name not in WINDOWS or "/" not in extractor:
            parser.error(f"--extractor {text}")
        extractors[name] = extractor
    if args.command in ("cells", "window", "cost", "gate", "absolute",
                        "state") \
            and not args.window:
        parser.error(f"{args.command} needs --window")
    if args.command in ("gate", "absolute", "report", "state") \
            and not args.root:
        parser.error(f"{args.command} needs --root")

    if args.command == "cells":
        for c in window_cells(args.window, args.users):
            print(c.name, c.benchmark, c.backend, c.first, c.users,
                  c.variant or "-")
    elif args.command == "state":
        found = {c.name: c for c in window_cells(args.window, args.users)}
        print(cell_state(args.root, args.window, found[args.cell],
                         extractors[args.window]))
    elif args.command == "window":
        window = WINDOWS[args.window]
        print(extractors[args.window], window.ceiling,
              litellm_name(window.extractor))
    elif args.command == "cost":
        spent = cost.ledger_usd(
            args.root / args.window / "spend.jsonl") if args.root else 0.0
        window = WINDOWS[args.window]
        if args.ceiling is not None:  # raised by the user's own yes
            window = Window(window.name, window.letter, window.extractor,
                            args.ceiling)
        print(cost_statement(window, spent, args.users))
    elif args.command == "gate":
        why = gate(args.root, args.window, extractors, args.users)
        if why:
            print(f"REFUSED: {why}")
            return REFUSED
        print(f"window ({WINDOWS[args.window].letter}) {args.window} is next")
    elif args.command == "absolute":
        found = absolute(args.root, args.window, extractors[args.window],
                         args.users)
        print("\n".join(render_absolute(args.window, found)))
        if args.window == "reference" and found["problems"]:
            # Its own broken line is only reported; a cell that cannot
            # be read must not hide behind one.
            return UNREADABLE
        return {"failed": BROKEN, "unreadable": UNREADABLE}.get(
            found["status"], 0)
    else:
        found = report(args.root, extractors, args.users)
        print(found["text"])
        if args.json:
            args.json.write_text(json.dumps(found, indent=1) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
