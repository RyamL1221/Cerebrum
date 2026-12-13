"""The full grid's judge window (AIOS docs/FULL_GRID.md, "The judge
window" and "Build order", item 11; Subtask 23a): every judged answer of
the grid, 13,500 in option (c), scored by both judges after the last cell
has run.

- **One pass**, the primary judge: the anchors (165 recorded answers),
  then user by user across every cell in a seeded cell order, then the
  anchors again. A judge that drifts during the pass then moves every
  cell alike.
- **Bounded**: the pass closes within 24 hours of opening. A stopped one
  resumes inside them; one that cannot is done again whole, in a new
  window.
- **The anchors decide**: if a score's mean difference, end minus start,
  has a 95% interval that excludes 0, the window is not used.
- **The second judge** scores the same answers in one batch after the
  pass.
- **Every row names the model that answered**, and the window does not
  close on another than the registered one.
- **Money**: it prints what it would cost and stops (exit 3) unless the
  user's yes for that judge is given with a ceiling, as
  ``--approve gpt-5.4:85``; the pass stops before its recorded tokens
  could pass it.

Run through AIOS ``scripts/run_grid_judge.py``, which starts the kernel the
primary judge's calls go through.

    python -m benchmarks.shared_memory.grid_judge ROOT --window w1 \\
        [--approve gpt-5.4:85] [--approve claude-sonnet-5.5:55]
    python -m benchmarks.shared_memory.grid_judge --write-anchors RESULTS
"""
import argparse
import hashlib
import json
import random
import statistics
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from benchmarks.shared_memory import grid, grid_analysis
from benchmarks.shared_memory.grid_analysis import (
    DIMENSIONS,
    JUDGE_SNAPSHOTS,
    PRIMARY,
    SECOND,
    Short,
    Unfit,
)
from benchmarks.shared_memory.judge import (
    JUDGE_PROMPT_VERSION,
    judge_prompt_sha256,
)
from benchmarks.shared_memory.judge_reliability import done_judgments, \
    judge_set

ANCHORS = Path(__file__).resolve().parent / "data" / "judge_anchors_v1.jsonl"
ORDER_SEED = 20261213
HOURS = 24.0
WORKERS = 8
CHUNK = 200  # judgments between two looks at the clock and the spend
# USD per million tokens, input / output: OpenAI's list for gpt-5.4, and
# the Message Batches price for Claude Sonnet 5.5 (docs/FULL_GRID.md,
# "Size and cost").
PRICES = {PRIMARY: (2.50, 15.00), SECOND: (1.00, 5.00)}
NOT_APPROVED, REFUSED = 3, 1


def now() -> datetime:
    return datetime.now(timezone.utc)


# -- what is judged -----------------------------------------------------------

def item_of(trial: dict, item_id: str) -> dict:
    """A trial's answer as the judges take it. A v2 trial carries its
    integration probe's question and answer in the same fields."""
    return {"item_id": item_id, "query": trial["follow_up_query"],
            "response": trial["assistant_response"],
            "profile": trial["synthetic_profile"],
            "task_context": trial["synthetic_task_context"]}


def items(run: grid_analysis.Grid, seed: int = ORDER_SEED) -> List[dict]:
    """Every judged answer, user i of every cell before user i + 1, the
    cells in one seeded order. ``Short`` unless every judged cell is
    complete."""
    cells = [c for c in run.cells.values() if c.judged]
    missing = [c.name for c in cells if not run.complete(c.name)]
    if missing:
        raise Short(f"{len(missing)} judged cells are not complete: no cell "
                    "is judged until the last has run: "
                    + ", ".join(missing[:5]))
    random.Random(seed).shuffle(cells)
    wanted = set(grid_analysis.judged_items(run))
    return [item_of(run.trials(c.name)[user],
                    grid_analysis.item_id(c.name, user))
            for user in range(max(c.users for c in cells))
            for c in cells if (c.name, user) in wanted]


def anchors(path: Path = ANCHORS) -> List[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()
            if line.strip()]


def write_anchors(results: Path, out: Path = ANCHORS) -> int:
    """The 165 answers of Subtask 17's test-retest: pilot_v1's A-MEM
    trials whose answer is the in-house trial's, word for word."""
    rows = []
    for level in (0, 2):
        for locus in ("kernel", "replicated", "native"):
            def load(run: str, phase: str, backend: str) -> Dict[int, dict]:
                method = ("kernel_shared" if locus == "kernel"
                          else f"{locus}_{backend}")
                path = (results / run / "qwen" / phase
                        / f"h{level}_{method}" / f"results_{method}.json")
                data = json.loads(path.read_text())
                return {t["trial_index"]: t
                        for t in data["conditions"][0]["trials"]}

            kernel = locus == "kernel"
            amem = load("pilot_v1_amem", "kamem" if kernel
                        else "agent_amem", "amem")
            inhouse = load("pilot_v1_hetero", "kinh" if kernel
                           else "agent", "inhouse")
            rows += [item_of(amem[u], f"anchor_{locus}_h{level}/{u}")
                     for u in sorted(amem) if amem[u]["assistant_response"]
                     == inhouse[u]["assistant_response"]]
    out.write_text("".join(json.dumps(r, sort_keys=True) + "\n"
                           for r in rows))
    return len(rows)


# -- cost ---------------------------------------------------------------------

def expected_usd(judge: str, answers: int) -> float:
    usd = answers * grid.JUDGE_USD[judge]
    return usd + (grid.ANCHORS_USD if judge == PRIMARY else 0.0)


def spent_usd(judge: str, *paths: Path) -> float:
    """A judge's recorded tokens at its list price, over every row ever
    written: a failed judgment's too, whose row holds no tokens, at the
    expected price of each call it took."""
    usd_in, usd_out = PRICES[judge]
    total = 0.0
    for path in paths:
        for line in (path.read_text().splitlines() if path.exists()
                     else ()):
            if not line.strip():
                continue
            row = json.loads(line)
            usage = row.get("token_usage")
            total += ((usage.get("prompt_tokens") or 0) * usd_in / 1e6
                      + (usage.get("completion_tokens") or 0) * usd_out
                      / 1e6) if usage else (
                grid.JUDGE_USD[judge] * (row.get("attempts") or 1))
    return total


def statement(answers: int, folder: Optional[Path] = None) -> str:
    out = [f"THE JUDGE WINDOW: {answers:,} answers, each scored once by "
           "each judge."]
    for judge in (PRIMARY, SECOND):
        spent = spent_usd(judge, *_files(folder, judge)) if folder else 0.0
        usd_in, usd_out = PRICES[judge]
        out.append(f"  {judge}: expected ${expected_usd(judge, answers):.0f}"
                   f" at ${usd_in:.2f} / ${usd_out:.2f} per million tokens; "
                   f"spent ${spent:.2f}")
    hours = (answers + grid.ANCHORS) * grid.JUDGE_SECONDS / 3600
    out.append(f"  the primary pass: about {hours:.1f} h at {WORKERS} "
               f"workers; it must close within {HOURS:.0f} h")
    return "\n".join(out)


def approvals(texts: List[str]) -> Dict[str, float]:
    """``JUDGE:DOLLARS`` each; anything else is refused."""
    out = {}
    for text in texts:
        judge, _, usd = text.rpartition(":")
        try:
            value = float(usd)
        except ValueError:
            value = 0.0
        if judge not in PRICES or not value > 0:
            raise Unfit(f"--approve {text!r} is not JUDGE:DOLLARS")
        out[judge] = value
    return out


# -- the window ---------------------------------------------------------------

def _files(folder: Path, judge: str) -> List[Path]:
    if judge == SECOND:
        return [folder / f"{SECOND}.jsonl"]
    return [folder / "anchors_start.jsonl", folder / f"{PRIMARY}.jsonl",
            folder / "anchors_end.jsonl"]


def _digest(rows: List[dict]) -> str:
    return hashlib.sha256(json.dumps(
        rows, sort_keys=True).encode()).hexdigest()


class Window:
    """One window's folder: its record and its rows."""

    def __init__(self, folder: Path, answers: List[dict],
                 anchor_set: List[dict], clock: Callable[[], datetime] = now,
                 snapshots: Optional[Dict[str, str]] = None):
        self.folder, self.answers = Path(folder), answers
        self.anchor_set, self.clock = anchor_set, clock
        self.snapshots = snapshots or JUDGE_SNAPSHOTS
        self.path = self.folder / "window.json"
        bound = {"answers": len(answers), "answers_sha256": _digest(answers),
                 "anchors": len(anchor_set),
                 "anchors_sha256": _digest(anchor_set),
                 "order_seed": ORDER_SEED,
                 "judge_prompt_version": JUDGE_PROMPT_VERSION,
                 "judge_prompt_sha256": judge_prompt_sha256()}
        if self.path.exists():
            self.record = json.loads(self.path.read_text())
            other = [k for k, v in bound.items() if self.record[k] != v]
            if other:
                raise Unfit(f"{self.folder} is another window's: "
                            f"{', '.join(other)} differ")
        else:
            self.record = {"window": self.folder.name, **bound,
                           "opened_at": None, "pass_closed_at": None,
                           "closed_at": None, "problems": []}

    def save(self) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.record, indent=1) + "\n")

    def in_time(self) -> None:
        """``Unfit`` once the pass is past its 24 hours: what it has is
        not completed in another window."""
        opened = datetime.fromisoformat(self.record["opened_at"])
        if self.clock() - opened > timedelta(hours=HOURS):
            self.record["problems"] = [
                f"the pass did not close within {HOURS:.0f} hours"]
            self.save()
            raise Unfit(f"{self.folder.name}: {self.record['problems'][0]}: "
                        "judge again whole, in a new window")

    def primary(self, ceiling: float, judge=judge_set) -> None:
        """The primary judge's pass, or the rest of it."""
        if self.record["pass_closed_at"]:
            return
        if self.record["problems"]:
            raise Unfit(f"{self.folder.name} is spoiled: "
                        f"{self.record['problems']}")
        if not self.record["opened_at"]:
            self.record["opened_at"] = self.clock().isoformat()
            self.save()
        files = _files(self.folder, PRIMARY)
        for path in files:
            self.same_model([r for r in done_judgments(path).values()
                             if not r.get("failed")])
        for path, todo in zip(files, (self.anchor_set, self.answers,
                                      self.anchor_set)):
            for start in range(0, len(todo), CHUNK):
                part = todo[start:start + CHUNK]
                done = done_judgments(path)
                left = [i for i in part
                        if (i["item_id"], 1) not in done
                        or done[i["item_id"], 1].get("failed")]
                if not left:
                    continue
                self.in_time()
                spent = spent_usd(PRIMARY, *files)
                if spent + len(left) * grid.JUDGE_USD[PRIMARY] > ceiling:
                    raise Unfit(f"stopped at the ceiling: ${spent:.2f} of "
                                f"${ceiling:.2f} spent: ask")
                judge(left, PRIMARY, 1, path, workers=WORKERS)
                rows = done_judgments(path)
                # Now, not once 13,500 more are paid for.
                self.same_model([rows[i["item_id"], 1] for i in left])
                failed = [i["item_id"] for i in left
                          if rows[i["item_id"], 1].get("failed")]
                if len(failed) == len(left) > 1:
                    raise Unfit(f"every judgment of a chunk failed: "
                                f"{failed[:3]}")
        self.in_time()
        self.close_pass(files)

    def same_model(self, rows: List[dict]) -> None:
        """Every row is the registered model's, or the window is spoiled:
        its other rows would be paid for and never used."""
        if not rows:
            return
        try:
            grid_analysis.check_served(PRIMARY, rows,
                                       self.snapshots[PRIMARY])
        except Unfit as e:
            self.record["problems"] = [str(e)]
            self.save()
            raise Unfit(f"{e}: judge again whole, in a new window")

    def close_pass(self, files: List[Path]) -> None:
        """Every answer scored by the registered model, and the anchors'
        verdict."""
        for path, wanted in zip(files, (self.anchor_set, self.answers,
                                        self.anchor_set)):
            self.check(PRIMARY, path, wanted)
        self.record["anchor_drift"] = drift(files[0], files[2])
        moved = [d for d, row in self.record["anchor_drift"].items()
                 if row["moved"]]
        if moved:
            self.record["problems"] = [
                f"the judge moved on {', '.join(moved)} between the anchors"]
        self.record["pass_closed_at"] = self.clock().isoformat()
        self.save()
        if moved:
            raise Unfit(f"{self.folder.name}: {self.record['problems'][0]}: "
                        "judge again whole, in a new window")

    def check(self, judge: str, path: Path, wanted: List[dict]) -> None:
        rows = done_judgments(path)
        lacking = [i["item_id"] for i in wanted
                   if rows.get((i["item_id"], 1), {"failed": True}).get(
                       "failed")]
        if lacking:
            raise Short(f"{judge}: {len(lacking)} of {len(wanted)} answers "
                        f"are not scored: {', '.join(lacking[:5])}; run it "
                        "again inside the window")
        grid_analysis.check_served(
            judge, [rows[i["item_id"], 1] for i in wanted],
            self.snapshots[judge])

    def second(self, ceiling: float, judge=judge_set,
               batch_id: Optional[str] = None) -> None:
        """The second judge's batch, after the pass."""
        if not self.record["pass_closed_at"] or self.record["problems"]:
            raise Unfit("the second judge follows a pass that closed clean")
        path, = _files(self.folder, SECOND)
        done = done_judgments(path)
        left = sum(1 for i in self.answers
                   if done.get((i["item_id"], 1), {"failed": True}).get(
                       "failed"))
        batches = path.with_name(path.name + ".batches")
        if left and not done and batch_id is None and batches.exists():
            # A batch was submitted and its answers never collected: it
            # is paid for. Collect it, do not submit another.
            batch_id = batches.read_text().split()[-1]
        if batch_id is None and spent_usd(SECOND, path) \
                + left * grid.JUDGE_USD[SECOND] > ceiling:
            raise Unfit(f"the batch's {left} answers could pass "
                        f"${ceiling:.2f}: ask")
        if left:
            judge(self.answers, SECOND, 1, path, batch_id=batch_id)
        self.check(SECOND, path, self.answers)
        self.record["closed_at"] = self.clock().isoformat()
        self.save()


def drift(start: Path, end: Path) -> Dict[str, dict]:
    """The anchors judged at both ends: per score the share unchanged and
    the paired mean difference, end minus start; ``moved`` when its 95%
    interval excludes 0."""
    a, b = done_judgments(start), done_judgments(end)
    if set(a) != set(b) or not a:
        raise Short("the anchors at the two ends are not the same")
    out = {}
    for d in DIMENSIONS:
        diffs = {i: b[key]["scores"][d] - a[key]["scores"][d]
                 for i, key in enumerate(sorted(a))}
        row = grid_analysis.paired_t(diffs)
        out[d] = {"same": statistics.fmean(v == 0 for v in diffs.values()),
                  "mean": row["mean"], "low": row["low"],
                  "high": row["high"], "n": row["n"],
                  "moved": row["low"] > 0 or row["high"] < 0}
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("root", type=Path, nargs="?")
    parser.add_argument("--role", default="grid")
    parser.add_argument("--window")
    parser.add_argument("--approve", action="append", default=[],
                        metavar="JUDGE:DOLLARS")
    parser.add_argument("--batch-id")
    parser.add_argument("--write-anchors", type=Path, metavar="RESULTS")
    args = parser.parse_args(argv)
    if args.write_anchors:
        print(f"{write_anchors(args.write_anchors)} anchors")
        return 0
    if not (args.root and args.window):
        parser.error("name the grid's folder and the window")
    try:
        approved = approvals(args.approve)
        answers = items(grid_analysis.Grid(args.root, args.role))
        folder = args.root / "judge" / args.window
        print(statement(len(answers), folder))
        window = Window(folder, answers, anchors())
        if not window.record["pass_closed_at"]:
            if PRIMARY not in approved:
                print(f"NOT APPROVED: {PRIMARY}: no call was made. After "
                      "the user's yes: --approve "
                      f"{PRIMARY}:<dollars>")
                return NOT_APPROVED
            window.primary(approved[PRIMARY])
            print(f"{PRIMARY}: the pass is closed")
        if not window.record["closed_at"]:
            if SECOND not in approved:
                print(f"NOT APPROVED: {SECOND}: no call was made. After "
                      f"the user's yes: --approve {SECOND}:<dollars>")
                return NOT_APPROVED
            window.second(approved[SECOND], batch_id=args.batch_id)
        print(f"window {args.window} is closed")
        return 0
    except (Short, Unfit) as e:
        print(f"REFUSED: {type(e).__name__}: {e}")
        return REFUSED


if __name__ == "__main__":
    sys.exit(main())
