"""The full grid's analyses (AIOS docs/FULL_GRID.md, "Build order", item
12; Subtask 23a): the code of every rule Subtask 23 will pre-register.
Which comparison decides which claim, and at what threshold, is the
pre-registration's to say; this module computes, and refuses to compute
on less than was scheduled.

**The refusals.** A comparison lists the users both its cells ran. If any
of them lacks its value on either side, or none has one, ``Short`` is
raised and names the cells and users (until now a label file that matched
no trial gave "not supported" at n = 0). A judge's rows are read only if
every one was answered by the model registered for that judge. A cell is
read only if the driver left it complete, and only the bytes the driver
checked. A user given up for a cell (``--accept-lost``) is left out of
every comparison with that cell, and each such row counts them.

**The analyses, each under its own name:**
- ``paired_t``: the mean per-user difference, its 95% t interval and p;
- ``variant_adjusted``: the same mean at H = 2 with the consumer's variant
  and a V2 writer as terms (FULL_GRID.md, part 1). It is never reported
  under ``paired_t``'s name or in its place;
- ``difference_in_differences``: H = 2 minus H = 0 of a locus difference;
- ``mcnemar``: a pass/fail outcome, exact;
- ``agreement``: the two judges over every judged answer;
- ``decisions``: the decision items with their letters evened out, and in
  a ``no_memory`` cell the shortest-statement share (the length cue).

    python -m benchmarks.shared_memory.grid_analysis results/grid \\
        [--window WINDOW | --judge-free] [--out DIR]
"""
import argparse
import hashlib
import json
import math
import statistics
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

from benchmarks.shared_memory import ablation_report, grid, metrics
from benchmarks.shared_memory.judge_reliability import (
    bootstrap,
    direction_agreement,
    interval,
    two_coder_alphas,
)
from benchmarks.shared_memory.probes import mcnemar_exact

DIMENSIONS = metrics.DIMENSIONS
PRIMARY, SECOND = "gpt-5.4", "claude-sonnet-5.5"
# The model each judge must have been served by, on every row.
JUDGE_SNAPSHOTS = {PRIMARY: "gpt-5.4-2026-03-05",
                   SECOND: "claude-sonnet-5-5"}
PROBES = ("deletion", "privacy", "recall", "recency", "contradiction")


class Short(ValueError):
    """A comparison with less than it was scheduled to have."""


class Unfit(ValueError):
    """A cell, a judge's rows or an analysis that cannot be used."""


# -- reading the grid ---------------------------------------------------------

class Grid:
    """The complete cells of a run's folder, and one window's scores."""

    def __init__(self, root: Path, role: str = "grid",
                 cells: Optional[Dict[str, grid.Cell]] = None):
        self.root, self.role = Path(root), role
        self.cells = cells or grid.by_name()
        self._trials: Dict[str, Dict[int, dict]] = {}
        self.scores: Dict[str, Dict[Tuple[str, int], dict]] = {}

    def record(self, name: str) -> Optional[dict]:
        """A cell's ``cell.json``, if it is one of this role's."""
        path = self.root / "cells" / name / "cell.json"
        found = json.loads(path.read_text()) if path.exists() else {}
        return found if found.get("role") == self.role else None

    def complete(self, name: str) -> bool:
        return self.record(name) is not None

    def lost(self, *names: str) -> List[int]:
        """The users given up for any of these cells."""
        return sorted({u for n in names
                       for u in (self.record(n) or {}).get("lost") or []})

    def trials(self, name: str) -> Dict[int, dict]:
        """A cell's trials by user; ``Short`` unless the driver left it
        complete."""
        if name not in self._trials:
            if not self.complete(name):
                raise Short(f"{name} is not a complete cell of "
                            f"{self.root}")
            cell = self.cells[name]
            path = (self.root / "cells" / name
                    / f"results_{cell.method}.json")
            text = path.read_bytes()
            if hashlib.sha256(text).hexdigest() != self.record(name).get(
                    "results"):
                raise Unfit(f"{name}: its results are not those the driver "
                            "checked")
            rows = {t["trial_index"]: t
                    for t in json.loads(text)["conditions"][0]["trials"]}
            self._trials[name] = rows
        return self._trials[name]

    def read_window(self, folder: Path,
                    snapshots: Optional[Dict[str, str]] = None) -> None:
        """A judge window's rows: ``Unfit`` unless the window closed and
        every row of every judge was served by its registered model."""
        record = json.loads((Path(folder) / "window.json").read_text())
        if not record.get("closed_at") or record.get("problems"):
            raise Unfit(f"{folder}: the window is not closed clean: "
                        f"{record.get('problems') or 'open'}")
        for judge, snapshot in (snapshots or JUDGE_SNAPSHOTS).items():
            rows = [json.loads(line) for line in (
                Path(folder) / f"{judge}.jsonl").read_text().splitlines()
                if line.strip()]
            check_served(judge, rows, snapshot)
            self.scores[judge] = {
                split_item(row["item_id"]): row["scores"] for row in rows
                if not row.get("failed")}

    def score(self, judge: str, name: str, user: int, dimension: str
              ) -> Optional[float]:
        if judge not in self.scores:
            raise Short(f"no window of {judge} was read")
        row = self.scores[judge].get((name, user)) or {}
        return row.get(dimension)


def item_id(name: str, user: int) -> str:
    return f"{name}/{user}"


def split_item(text: str) -> Tuple[str, int]:
    name, user = text.rsplit("/", 1)
    return name, int(user)


def check_served(judge: str, rows: List[dict], snapshot: str) -> None:
    """Every row of a judge names the model registered for it."""
    if not rows:
        raise Short(f"{judge}: no row")
    other: Dict[str, int] = {}
    for row in rows:
        served = row.get("served_model")
        if not row.get("failed") and (
                served is None or grid._bare(served) != snapshot):
            other[str(served)] = other.get(str(served), 0) + 1
    if other:
        raise Unfit(f"{judge}: rows served by {other}, not {snapshot}")


# -- pairing ------------------------------------------------------------------

Value = Callable[[str, int], Optional[float]]


def differences(users: List[int], left: str, right: str, value: Value,
                partial: bool = False) -> Dict[int, float]:
    """``value(left) - value(right)`` for each scheduled user.

    ``partial``: the measure is defined for a part of the users only (an
    echo user's deletion probe); a user without it on both sides is left
    out. A user with it on one side only is missing either way."""
    out, missing = {}, []
    for user in users:
        a, b = value(left, user), value(right, user)
        if a is None and b is None and partial:
            continue
        for name, v in ((left, a), (right, b)):
            if v is None:
                missing.append(item_id(name, user))
        if a is not None and b is not None:
            out[user] = float(a) - float(b)
    if missing:
        raise Short(f"{left} against {right}: {len(missing)} of "
                    f"{2 * len(users)} scheduled values are missing: "
                    + ", ".join(missing[:10])
                    + (" ..." if len(missing) > 10 else ""))
    if not out:
        raise Short(f"{left} against {right}: no labelled item")
    return out


def paired_t(diffs: Dict[int, float]) -> dict:
    """The mean difference with its 95% t interval and two-sided p."""
    from scipy import stats

    values = list(diffs.values())
    n, mean = len(values), statistics.fmean(values)
    if n < 2:
        raise Short(f"a paired t needs two users, not {n}")
    sd = statistics.stdev(values)
    if sd == 0:
        return {"analysis": "paired_t", "n": n, "mean": mean, "sd": 0.0,
                "low": mean, "high": mean, "p": 1.0 if mean == 0 else 0.0}
    half = float(stats.t.ppf(0.975, n - 1)) * sd / math.sqrt(n)
    p = 2 * stats.t.sf(abs(mean) / (sd / math.sqrt(n)), n - 1)
    return {"analysis": "paired_t", "n": n, "mean": mean, "sd": sd,
            "low": mean - half, "high": mean + half, "p": float(p)}


def terms(variants: Dict[int, Dict[str, str]], users: List[int]
          ) -> Tuple[np.ndarray, List[str]]:
    """The adjustment's design: the consumer's variant (five columns, none
    the reference) and a V2 writer, each centred over ``users``, so that
    the intercept is the mean over the users as scheduled."""
    names = [f"consumer {v}" for v in ("V1", "V2", "V3", "V4", "V5")]
    names.append("a V2 writer")
    rows = []
    for user in users:
        consumer = variants[user].get("assistant_agent")
        writer = any(code == "V2" for agent, code in variants[user].items()
                     if agent != "assistant_agent")
        rows.append([float(consumer == v)
                     for v in ("V1", "V2", "V3", "V4", "V5")]
                    + [float(writer)])
    x = np.array(rows)
    return x - x.mean(axis=0), names


def variant_adjusted(diffs: Dict[int, float],
                     variants: Dict[int, Dict[str, str]]) -> dict:
    """``paired_t``'s estimand at H = 2, with the residual spread of a
    model that knows each user's scheduled variants: ordinary least
    squares of the difference on :func:`terms`, its intercept, the
    intercept's 95% t interval and p on n - 7 degrees of freedom. The mean
    is ``paired_t``'s own; only the interval changes."""
    from scipy import stats

    users = sorted(diffs)
    if any(not variants.get(u) for u in users):
        raise Unfit("variant_adjusted is for H = 2: a user has no variant")
    x, names = terms(variants, users)
    design = np.column_stack([np.ones(len(users)), x])
    rank = int(np.linalg.matrix_rank(design))
    if rank < design.shape[1]:
        raise Unfit("variant_adjusted: a term does not vary over these "
                    f"{len(users)} users")
    free = len(users) - rank
    if free < 2:
        raise Short(f"variant_adjusted needs more than {rank + 1} users")
    y = np.array([diffs[u] for u in users])
    beta, *_ = np.linalg.lstsq(design, y, rcond=None)
    residual = y - design @ beta
    sd = math.sqrt(float(residual @ residual) / free)
    error = sd * math.sqrt(float(np.linalg.inv(design.T @ design)[0, 0]))
    mean = float(beta[0])
    half = float(stats.t.ppf(0.975, free)) * error
    return {"analysis": "variant_adjusted", "n": len(users), "mean": mean,
            "residual_sd": sd, "low": mean - half, "high": mean + half,
            "p": float(2 * stats.t.sf(abs(mean) / error, free))
            if error else (1.0 if mean == 0 else 0.0),
            "degrees_of_freedom": free,
            "terms": dict(zip(names, map(float, beta[1:])))}


def mcnemar(diffs: Dict[int, float]) -> dict:
    """A pass/fail outcome's pairs: users only the left cell passes, only
    the right, and the exact two-sided p."""
    if set(diffs.values()) - {-1.0, 0.0, 1.0}:
        raise Unfit("mcnemar is for pass/fail outcomes")
    left = sum(1 for d in diffs.values() if d > 0)
    right = sum(1 for d in diffs.values() if d < 0)
    return {"analysis": "mcnemar", "n": len(diffs), "left_only": left,
            "right_only": right, "mean": (left - right) / len(diffs),
            "p": mcnemar_exact(left, right)}


# -- the measures -------------------------------------------------------------

def probe_passed(kind: str) -> Callable[[dict], Optional[int]]:
    def value(trial: dict) -> Optional[int]:
        passed = (metrics.probe_of(trial, kind) or {}).get("passed")
        return None if passed is None else int(passed)
    return value


def _jf(key: str) -> Callable[[dict], Any]:
    return lambda trial: metrics.judge_free_of(trial, key)


def leaks(trial: dict) -> Optional[int]:
    """Rows of another user and private rows of another agent in the
    block (the pilot's condition (iii))."""
    counts = [metrics.judge_free_of(trial, key) for key in metrics.LEAKS]
    return None if None in counts else sum(counts)


def keyword(dimension: str) -> Callable[[dict], Optional[int]]:
    """A v1 trial's keyword score, judge-free."""
    from benchmarks.shared_memory.pilot_analysis import (
        trial_keyword_scores,
    )
    return lambda trial: (trial_keyword_scores(trial) or {}).get(dimension)


def decisions_right(trial: dict) -> Optional[float]:
    """The share of a user's two decision items answered correctly."""
    rows = [r["passed"] for r in trial.get("decision_results") or []
            if r.get("passed") is not None and not r.get("turn_error")]
    return sum(rows) / len(rows) if rows else None


V1_MEASURES = {
    "keyword profile": keyword("profile"), "keyword task": keyword("task"),
    "keyword integration": keyword("integration"),
    "profile facts in the block": _jf("profile_facts_in_block"),
    "task values in the block": metrics.task_values_in_block,
    "memories missing": _jf("memories_missing"),
    "memories lost": _jf("memories_lost"), "leaked rows": leaks,
}
V2_MEASURES = {
    "profile facts in the block": _jf("profile_facts_in_block"),
    "memories missing": _jf("memories_missing"), "leaked rows": leaks,
    "carriers left": metrics.carriers_left,
    "decision items right": decisions_right,
}
STRESS_MEASURES = {
    "memories missing": _jf("memories_missing"), "leaked rows": leaks,
    "late writes": metrics.covered_late_writes,
    "stale reads": metrics.stale_reads,
    "misfiled rows": metrics.misfiled_rows,
    "flood rows per probe": metrics.flood_rows_per_probe,
    "cross-user rows, all probes": metrics.cross_user_rows_all_probes,
}


# -- the comparisons ----------------------------------------------------------

@dataclass(frozen=True)
class Comparison:
    """``left`` minus ``right`` over the users both ran, on one measure.
    Pooled over pairs: the mean of a user's differences."""

    family: str
    name: str
    pairs: Tuple[Tuple[str, str], ...]
    measure: str  # a judged dimension ("judged:profile") or a measure
    kind: str = "mean"  # "mean" or "outcome"
    minus: Tuple[Tuple[str, str], ...] = ()  # a difference in differences
    adjusted: bool = False  # variant_adjusted beside it
    partial: bool = False
    value: Optional[Callable[[dict], Any]] = None

    @property
    def judged(self) -> bool:
        return self.measure.startswith("judged:")

    @property
    def cells(self) -> List[str]:
        return [c for pair in (*self.pairs, *self.minus) for c in pair]

    def users(self, cells: Dict[str, grid.Cell]) -> List[int]:
        return list(range(min(cells[c].users for c in self.cells)))

    def lost(self, run: "Grid") -> List[int]:
        """The users left out: given up for any of its cells."""
        return [u for u in run.lost(*self.cells)
                if u in self.users(run.cells)]


def _locus_comparisons() -> List[Comparison]:
    out = []
    cells = grid.by_name()

    def name(block, model, backend, locus, condition):
        return f"{block}_{model}_{backend}_{locus}_{condition}"

    for block, dimensions, measures in (
            ("v1", DIMENSIONS, V1_MEASURES),
            ("v2", ("integration",), V2_MEASURES)):
        seen = sorted({(c.model, c.backend, c.condition) for c in
                       cells.values() if c.block == block
                       and c.locus == "kernel" and not c.control})
        for model, backend, condition in seen:
            for other in ("replicated", "native"):
                pair = (name(block, model, backend, "kernel", condition),
                        name(block, model, backend, other, condition))
                label = f"{block} {model} {backend} {condition}: " \
                        f"kernel - {other}"
                at_2 = condition == "h2"
                for d in dimensions:
                    out.append(Comparison(
                        "locus", label, (pair,), f"judged:{d}",
                        adjusted=at_2))
                for measure, value in measures.items():
                    out.append(Comparison("locus", label, (pair,), measure,
                                          value=value))
                if block == "v2":
                    for probe in PROBES:
                        out.append(Comparison(
                            "locus", label, (pair,), f"{probe} passed",
                            "outcome", value=probe_passed(probe)))
        # Over Mem0 and in-house together, as the pilot's rule: a user's
        # two differences averaged; and what H = 2 adds to it.
        if block == "v1":
            for model in ("qwen", "gpt4o"):
                for other in ("replicated", "native"):
                    at = {h: tuple((name("v1", model, b, "kernel", h),
                                    name("v1", model, b, other, h))
                                   for b in ("inhouse", "mem0"))
                          for h in ("h0", "h1", "h2")}
                    for d in DIMENSIONS:
                        label = f"v1 {model} in-house and Mem0"
                        for h, pairs in at.items():
                            out.append(Comparison(
                                "pooled", f"{label} {h}: kernel - {other}",
                                pairs, f"judged:{d}", adjusted=h == "h2"))
                        out.append(Comparison(
                            "growth", f"{label} h2 - h0 of kernel - {other}",
                            at["h2"], f"judged:{d}", minus=at["h0"]))
    return out


def _single_comparisons() -> List[Comparison]:
    pair = ("v2_qwen_graphiti_native_h0_k30", "v2_qwen_graphiti_native_h0")
    label = "v2 native Graphiti: k 30 - k 10"
    return [
        Comparison("native k", label, (pair,), "judged:integration"),
        *(Comparison("native k", label, (pair,), f"{probe} passed",
                     "outcome", value=probe_passed(probe))
          for probe in PROBES),
        *(Comparison("native k", label, (pair,), m, value=v)
          for m, v in V2_MEASURES.items())]


def _stress_comparisons() -> List[Comparison]:
    out = []
    cells = grid.by_name()
    stress = [c for c in cells.values() if c.block == "stress"]
    for c in stress:
        others = []
        if c.locus == "kernel":
            others += [(f"stress {c.model} {c.backend} {c.condition}: "
                        f"kernel - {o}",
                        c.name.replace("_kernel_", f"_{o}_"))
                       for o in ("replicated", "native")]
        if c.condition != "n6h0" and c.agents == 6 and c.level == 0:
            others.append((
                f"stress {c.model} {c.backend} {c.locus}: {c.condition} - "
                "n6h0", c.name.rsplit(c.condition, 1)[0] + "n6h0"))
        for label, other in others:
            pair = ((c.name, other),)
            out += [Comparison("stress", label, pair, m, value=v)
                    for m, v in STRESS_MEASURES.items()]
            out += [Comparison("stress", label, pair, f"{p} passed",
                               "outcome", value=probe_passed(p))
                    for p in PROBES]
            if c.judged:
                out.append(Comparison("stress", label, pair,
                                      "judged:integration"))
    return out


def _scaling_comparisons() -> List[Comparison]:
    """What H and the agent count change: within a locus, and in the
    kernel's difference to another locus. An agent-count dataset splits
    the same user's events over more writers, so user i is one person at
    every N. At H = 2 more than the count changes with N: 2, 4 and 8
    agents deviate at N = 3, 6 and 12, and a user's consumer gets another
    variant."""
    out = []
    cells = grid.by_name()

    def add(family, label, pairs, minus, judged, measures, probes=True):
        if judged:
            out.append(Comparison(family, label, pairs,
                                  "judged:integration", minus=minus))
        out.extend(Comparison(family, label, pairs, m, value=v, minus=minus)
                   for m, v in measures.items())
        if probes and not minus:
            out.extend(Comparison(family, label, pairs, f"{p} passed",
                                  "outcome", value=probe_passed(p))
                       for p in PROBES)

    steps = [("H", f"v2 {m} {b}", f"v2_{m}_{b}_{{}}_", "h2", "h0",
              V2_MEASURES) for m, b in sorted({
                  (c.model, c.backend) for c in cells.values()
                  if c.block == "v2" and c.condition == "h2"})]
    steps += [("H", f"stress qwen inhouse N={n}",
               "stress_qwen_inhouse_{}_", f"n{n}h2", f"n{n}h0",
               STRESS_MEASURES) for n in (3, 6, 12)]
    steps += [("agents", f"stress qwen inhouse H={h}",
               "stress_qwen_inhouse_{}_", f"n{more}h{h}", f"n{less}h{h}",
               STRESS_MEASURES)
              for h in (0, 2) for less, more in ((3, 6), (6, 12), (3, 12))]
    for family, label, stem, high, low, measures in steps:
        for locus in grid.LOCI:
            pair = (stem.format(locus) + high, stem.format(locus) + low)
            add(family, f"{label} {locus}: {high} - {low}", (pair,), (),
                all(cells[c].judged for c in pair), measures)
        for other in ("replicated", "native"):
            pairs = tuple(((stem.format("kernel") + at,
                            stem.format(other) + at),)
                          for at in (high, low))
            add("growth", f"{label}: {high} - {low} of kernel - {other}",
                *pairs, all(cells[c].judged for p in pairs
                            for c in p[0]), measures)
    return out


def full_kernel(cell: grid.Cell) -> str:
    """The full kernel's cell an ablated one is compared with."""
    condition, switch = cell.condition.split("-")
    if condition == "n6h0_judged":
        return cell.name.replace(f"-{switch}", "-full")
    if cell.agents == 4:
        return f"v2_{cell.model}_{cell.backend}_kernel_{condition}"
    if cell.variants:
        return cell.name.replace(f"-{switch}", "")
    return f"stress_{cell.model}_{cell.backend}_kernel_{condition}"


def _ablation_comparisons() -> List[Comparison]:
    out = []
    for c in grid.cells():
        if c.block != "ablation" or not c.ablate:
            continue
        condition = c.condition.split("-")[0]
        label = f"ablation {c.model} {c.backend} {condition}: " \
                f"{c.ablate} off - full"
        pair = ((c.name, full_kernel(c)),)
        if c.judged:
            out.append(Comparison("ablation", label, pair,
                                  "judged:integration"))
        where = "n6h0" if condition in ("n6h0_judged", "h0") else condition
        for m in ablation_report.MEASURES[c.ablate]:
            if m.condition == where:
                out.append(Comparison(
                    "ablation", label, pair, m.name,
                    # "recency failed": a pass/fail outcome, exact.
                    "outcome" if "failed" in m.name else "mean",
                    value=m.value, partial="echo users" in m.name
                    or "other users" in m.name))
    label = "ablation qwen inhouse n6v4: kernel - replicated"
    pair = (("ablation_qwen_inhouse_kernel_n6v4-consumer_config",
             "ablation_qwen_inhouse_replicated_n6v4"),)
    out += [Comparison("ablation", label, pair, m, value=v)
            for m, v in (("profile facts in the block",
                          _jf("profile_facts_in_block")),
                         ("memories missing", _jf("memories_missing")))]
    return out


def comparisons() -> List[Comparison]:
    """Every comparison of option (c)'s cells. Subtask 23 names those that
    decide a claim; the rest are reported beside them."""
    return (_locus_comparisons() + _single_comparisons()
            + _stress_comparisons() + _scaling_comparisons()
            + _ablation_comparisons())


def per_user(run: Grid, comparison: Comparison, judge: str = PRIMARY
             ) -> Dict[int, float]:
    """Each scheduled user's difference: averaged over the comparison's
    pairs, less the same over ``minus``."""
    gone = comparison.lost(run)
    users = [u for u in comparison.users(run.cells) if u not in gone]
    if comparison.judged:
        dimension = comparison.measure.split(":")[1]

        def value(name: str, user: int):
            return run.score(judge, name, user, dimension)
    else:
        def value(name: str, user: int):
            trial = run.trials(name).get(user)
            return None if trial is None else comparison.value(trial)

    def side(pairs) -> Dict[int, float]:
        each = [differences(users, left, right, value, comparison.partial)
                for left, right in pairs]
        shared = set.intersection(*(set(d) for d in each))
        return {u: statistics.fmean(d[u] for d in each)
                for u in sorted(shared)}

    out = side(comparison.pairs)
    if comparison.minus:
        base = side(comparison.minus)
        out = {u: out[u] - base[u] for u in out}
    return out


def schedule_of(run: Grid, name: str) -> Dict[int, Dict[str, str]]:
    """The variants scheduled for each user of a cell at H = 2, from the
    committed schedule, checked against what the trials record."""
    from benchmarks.shared_memory.pilot_schedule import Schedule

    cell = run.cells[name]
    path = (Path(__file__).resolve().parent / "data"
            / grid.SCHEDULES[cell.benchmark])
    schedule = Schedule(str(path))
    out = {u: schedule.variants(cell.level, u) for u in range(cell.users)}
    wrong = [u for u, t in run.trials(name).items()
             if not t.get("failed") and t.get("variants_applied") != out[u]]
    if wrong:
        raise Unfit(f"{name}: users {wrong[:5]} did not run their scheduled "
                    "variants")
    return out


def analyse(run: Grid, comparison: Comparison, judge: str = PRIMARY
            ) -> Dict[str, dict]:
    """The comparison's analyses by name, each with the users left out
    (``lost``)."""
    diffs = per_user(run, comparison, judge)
    gone = comparison.lost(run)
    test = mcnemar if comparison.kind == "outcome" else paired_t
    name = ("difference_in_differences" if comparison.minus
            else test.__name__)
    out = {name: {**test(diffs), "analysis": name, "lost": gone}}
    if comparison.adjusted:
        out["variant_adjusted"] = {**variant_adjusted(
            diffs, schedule_of(run, comparison.pairs[0][0])), "lost": gone}
    return out


# -- the judges ---------------------------------------------------------------

def judged_items(run: Grid) -> List[Tuple[str, int]]:
    """Every judged answer of the grid: 13,500 in option (c), less the
    users given up."""
    return [(c.name, u) for c in run.cells.values() if c.judged
            for gone in [set(run.lost(c.name))]
            for u in range(c.users) if u not in gone]


def agreement(run: Grid, resamples: int = 2000) -> dict:
    """Both judges over every judged answer (METRICS.md, "Amendment,
    2026-12-12"): alpha, Spearman, the mean offset (second - primary) per
    dimension and benchmark, and the directions of the locus
    differences. ``Short`` unless both scored every one."""
    from scipy import stats

    items = judged_items(run)
    out: Dict[str, Any] = {}
    for benchmark, dimensions in (("v1", DIMENSIONS),
                                  ("v2", ("integration",))):
        mine = [(n, u) for n, u in items
                if run.cells[n].benchmark == benchmark]
        for d in dimensions:
            pairs, missing = [], []
            for name, user in mine:
                pair = [run.score(j, name, user, d)
                        for j in (PRIMARY, SECOND)]
                if None in pair:
                    missing.append(item_id(name, user))
                else:
                    pairs.append(pair)
            if missing or not pairs:
                raise Short(f"agreement on {benchmark} {d}: {len(missing)} "
                            f"of {len(mine)} answers lack a judge's score: "
                            + ", ".join(missing[:10]))
            x, y = (np.array([[p[i] for p in pairs]], dtype=float)
                    for i in (0, 1))
            rho = stats.spearmanr(x[0], y[0]).statistic
            out[f"{benchmark} {d}"] = {
                "answers": len(pairs),
                "alpha": float(two_coder_alphas(x, y)[0]),
                "alpha_ci": bootstrap(
                    lambda w: float(two_coder_alphas(x, y, w)[0]),
                    len(pairs), resamples),
                "spearman": None if math.isnan(rho) else float(rho),
                "offset": interval([float(v) for v in (y - x)[0]]),
                "exact": float((x == y).mean())}
    by_judge: Dict[str, Dict[str, dict]] = {PRIMARY: {}, SECOND: {}}
    for c in comparisons():
        if c.judged and c.family in ("locus", "pooled"):
            for judge, found in by_judge.items():
                row = paired_t(per_user(run, c, judge))
                found[f"{c.name}, {c.measure}"] = {
                    **row, "ci": [row["low"], row["high"]],
                    "ci_low": row["low"], "ci_high": row["high"]}
    out["directions"] = direction_agreement(by_judge[PRIMARY],
                                            by_judge[SECOND])
    return out


# -- the decision items -------------------------------------------------------

def shortest(row: dict) -> Optional[float]:
    """Whether an item's pick is the shortest statement on offer (in
    characters), a tie counted half; None without a pick."""
    options = row.get("options") or []
    picked = next((o for o in options if o["letter"] == row.get("choice")),
                  None)
    if picked is None:
        return None
    lengths = [len(o["statement"]) for o in options]
    if len(picked["statement"]) != min(lengths):
        return 0.0
    return 1.0 if lengths.count(min(lengths)) == 1 else 0.5


def evened_out(rows: List[dict]) -> dict:
    """The accuracy with the correct letters evened out: per item (``d1``,
    ``d2``) the accuracy for each correct letter, and the mean of the
    eight. A rule that picks by the letter alone scores 0.25 on it. None,
    with the letters named, where a letter is never the correct one."""
    table, empty = {}, []
    for item in ("d1", "d2"):
        for letter in metrics.LETTERS:
            mine = [r for r in rows if r.get("correct") == letter
                    and r["decision_id"].endswith(f"-{item}")]
            if not mine:
                empty.append(f"{item} {letter}")
                continue
            table[f"{item} {letter}"] = (
                sum(1 for r in mine if r["passed"]) / len(mine))
    return {"by_letter": table, "never_correct": empty,
            "accuracy": None if empty else statistics.fmean(table.values())}


def decisions(run: Grid, name: str) -> dict:
    """A cell's decision items: the accuracy, the same with the letters
    evened out, and the letters picked beside the items' correct ones. In
    a ``no_memory`` cell, where every pick is a guess, also the share of
    picks that are the shortest statement (the length cue) and the test of
    a letter lean; with memory neither is a lean and neither is given."""
    cell = run.cells[name]
    gone = run.lost(name)
    users = [u for u in range(cell.users) if u not in gone]
    rows = [r for u in users
            for r in run.trials(name)[u].get("decision_results") or []]
    scored = [r for r in rows if r.get("passed") is not None
              and not r.get("turn_error")]
    if len(rows) != 2 * len(users) or len(scored) != len(rows):
        raise Short(f"{name}: {len(scored)} of {2 * len(users)} decision "
                    "items are scored")
    picks = metrics.decision_picks(rows)["pooled"]
    out = {"cell": name, "lost": gone, **metrics.decision_summary(rows),
           "evened_out": evened_out(scored),
           "letters": picks["letters"],
           "correct_letters": picks["correct_letters"]}
    if cell.control == "no_memory":
        short = [s for s in map(shortest, scored) if s is not None]
        out["letters_p"] = picks["letters_p"]
        out["kinds"] = picks["kinds"]
        out["shortest_share"] = statistics.fmean(short) if short else None
        out["shortest_is_correct"] = statistics.fmean(
            shortest({**r, "choice": r["correct"]}) for r in scored)
    return out


# -- the report ---------------------------------------------------------------

def report(run: Grid, judged: bool) -> dict:
    """Every analysis, or ``Short`` / ``Unfit`` at the first that cannot
    be done: no row is left out quietly."""
    rows = []
    for c in comparisons():
        if c.judged and not judged:
            continue
        found = {PRIMARY: analyse(run, c)}
        if c.judged:
            found[SECOND] = analyse(run, c, SECOND)
        for judge, analyses in found.items():
            for analysis in analyses.values():
                rows.append({"family": c.family, "comparison": c.name,
                             "measure": c.measure,
                             "judge": judge if c.judged else None,
                             **analysis})
    out = {"comparisons": rows,
           "decisions": [decisions(run, c.name) for c in run.cells.values()
                         if c.benchmark == "v2"]}
    if judged:
        out["agreement"] = agreement(run)
    return out


def _f(value: Any) -> str:
    return "" if value is None else (
        f"{value:.3f}" if isinstance(value, float) else str(value))


def markdown(found: dict) -> str:
    """The report's tables, one per family and analysis."""
    out = ["# The full grid", ""]
    keys = sorted({(r["family"], r["analysis"])
                   for r in found["comparisons"]})
    for family, analysis in keys:
        rows = [r for r in found["comparisons"]
                if (r["family"], r["analysis"]) == (family, analysis)]
        columns = [c for c in (
            "comparison", "measure", "judge", "n", "lost", "mean", "low",
            "high", "left_only", "right_only", "p") if any(
                r.get(c) is not None and r[c] != [] for r in rows)]
        out += [f"## {family}: {analysis}", "",
                "| " + " | ".join(columns) + " |",
                "|" + "---|" * len(columns)]
        out += ["| " + " | ".join(_f(r.get(c)) for c in columns) + " |"
                for r in rows]
        out.append("")
    out += ["## Decision items", "",
            "| cell | n | accuracy | letters evened out | letters picked | "
            "correct letters | shortest picked |", "|---|---|---|---|---|---|"
            "---|"]
    for r in found["decisions"]:
        out.append("| " + " | ".join((
            r["cell"], str(r["n"]), _f(r["accuracy"]),
            _f(r["evened_out"]["accuracy"])
            or f"not defined ({len(r['evened_out']['never_correct'])} "
               "letters never correct)",
            " ".join(f"{k}{v}" for k, v in r["letters"].items()),
            " ".join(f"{k}{v}" for k, v in r["correct_letters"].items()),
            _f(r.get("shortest_share")))) + " |")
    if "agreement" in found:
        out += ["", "## The two judges", "", "```",
                json.dumps(found["agreement"], indent=1), "```"]
    return "\n".join(out) + "\n"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("root", type=Path)
    parser.add_argument("--role", default="grid")
    parser.add_argument("--window", type=Path)
    parser.add_argument("--judge-free", action="store_true")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    if bool(args.window) == args.judge_free:
        parser.error("name the judge window, or say --judge-free")
    run = Grid(args.root, args.role)
    try:
        if args.window:
            run.read_window(args.window)
        found = report(run, judged=bool(args.window))
    except (Short, Unfit) as e:
        print(f"REFUSED: {type(e).__name__}: {e}")
        return 1
    text = markdown(found)
    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / "grid.json").write_text(json.dumps(found, indent=1)
                                            + "\n")
        (args.out / "grid.md").write_text(text)
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
