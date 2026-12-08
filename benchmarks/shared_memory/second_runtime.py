"""The second runtime's analysis (NeurIPS Subtask 22; AIOS
docs/SECOND_RUNTIME.md, "Pre-registration: the six cells and the pass
rule").

Reads the six LangGraph cells, the six AIOS reference cells run the
same day and the November pilot cells (history), all on ``pilot_v1``'s
users, and applies the pre-registered rule to the LangGraph cells:

- the primary measure, per user, shared − replicated in the keyword
  score on Profile and Integration at H = 0 and H = 2, and the
  difference in differences, with 95% paired t-intervals;
- the judge-free invariants (leak rate, ``memories_missing`` rate, mean
  ``profile_facts_in_block``);
- the outcome, REPRODUCED, NOT REPRODUCED or MIXED, by conditions (a)
  to (g);
- reported beside it: shared − native, the cells' means, the H = 0
  blocks byte-identical between the loci, each user's misses against
  the AIOS cells, the LangGraph gap minus the AIOS gap (not tested),
  and a judge's LLM scores when a re-judged tree is given.

``--functional`` checks the functional check's criteria FC1 to FC11 on
the LangGraph cells instead (users 0 to 4), against the November cells.

    python -m benchmarks.shared_memory.second_runtime \\
        --langgraph results/s22_cells --aios results/s22_aios \\
        --november results/pilot_v1_hetero --markdown report.md
"""
import argparse
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from benchmarks.shared_memory.pilot_analysis import (
    t_interval,
    trial_keyword_scores,
)

DIMENSIONS = ("profile", "integration")
LEVELS = (0, 2)
LOCI = ("shared", "replicated", "native")
MARGIN = 0.25
MODEL = "qwen"
# Where each tree keeps a locus's cell: (phase, method).
LAYOUTS = {
    "langgraph": {"shared": ("lg", "lg_shared_inhouse"),
                  "replicated": ("lg", "lg_replicated_inhouse"),
                  "native": ("lg", "lg_native_inhouse")},
    "aios": {"shared": ("kinh", "kernel_shared"),
             "replicated": ("agent_inh", "replicated_inhouse"),
             "native": ("agent_inh", "native_inhouse")},
    "november": {"shared": ("kinh", "kernel_shared"),
                 "replicated": ("agent", "replicated_inhouse"),
                 "native": ("agent", "native_inhouse")},
}
Cells = Dict[Tuple[str, int], Dict[int, dict]]


def cell_path(root: Path, layout: str, locus: str, level: int) -> Path:
    phase, method = LAYOUTS[layout][locus]
    return (Path(root) / MODEL / phase / f"h{level}_{method}"
            / f"results_{method}.json")


def load(root: Optional[Path], layout: str) -> Tuple[Cells, dict]:
    """``(cells, metadata)`` keyed by ``(locus, H)``; trials by index."""
    cells: Cells = {}
    metadata: Dict[Tuple[str, int], dict] = {}
    if root is None:
        return cells, metadata
    for locus in LOCI:
        for level in LEVELS:
            path = cell_path(root, layout, locus, level)
            if not path.exists():
                continue
            data = json.loads(path.read_text())
            cells[(locus, level)] = {
                t["trial_index"]: t for t in data["conditions"][0]["trials"]}
            metadata[(locus, level)] = data["experiment_metadata"]
    return cells, metadata


class Incomplete(ValueError):
    """A tree lacks a cell or a user, or holds a failed trial: the rule
    is applied to complete cells only (a cell with a failed trial is run
    again whole, PILOT.md's procedure)."""


def check_complete(cells: Cells, users: int, name: str) -> None:
    for locus in LOCI:
        for level in LEVELS:
            trials = cells.get((locus, level))
            if trials is None:
                raise Incomplete(f"{name}: no {locus} cell at H = {level}")
            if sorted(trials) != list(range(users)):
                raise Incomplete(f"{name}: {locus} H = {level} holds "
                                 f"{len(trials)} users, not {users}")
            failed = [i for i, t in trials.items() if t.get("failed")
                      or errored(t)]
            if failed:
                raise Incomplete(f"{name}: {locus} H = {level} has failed "
                                 f"trials {failed}")


def errored(trial: dict) -> bool:
    """An agent's caught exception (``Error: ...``) returned as its
    result: the assistant's answer, or a LangGraph writer's output in the
    trial's runtime record. A failed trial here, though it completed."""
    texts = [trial.get("assistant_response")]
    texts += list(((trial.get("runtime") or {}).get("stored") or {})
                  .values())
    return any(str(t or "").startswith("Error: ") for t in texts)


def ok(trial: Optional[dict]) -> bool:
    return bool(trial) and not trial.get("failed")


def keyword(trial: dict, dimension: str) -> float:
    return float(trial_keyword_scores(trial)[dimension])


def judge_free(trial: dict) -> dict:
    return trial.get("judge_free") or {}


# -- the primary measure ------------------------------------------------

def user_gaps(cells: Cells, a: str, b: str, level: int, dimension: str,
              score=keyword) -> Dict[int, float]:
    """Per user, ``a`` − ``b`` at ``level`` (both trials complete)."""
    one, two = cells.get((a, level), {}), cells.get((b, level), {})
    return {i: score(one[i], dimension) - score(two[i], dimension)
            for i in sorted(set(one) & set(two))
            if ok(one[i]) and ok(two[i])}


def gap(cells: Cells, a: str, b: str, level: int, dimension: str,
        score=keyword) -> dict:
    return t_interval(list(user_gaps(cells, a, b, level, dimension,
                                     score).values()))


def did(cells: Cells, a: str, b: str, dimension: str,
        score=keyword) -> dict:
    high = user_gaps(cells, a, b, 2, dimension, score)
    low = user_gaps(cells, a, b, 0, dimension, score)
    return t_interval([high[i] - low[i] for i in sorted(set(high) & set(low))])


def includes_zero(row: dict) -> bool:
    return row["n"] > 0 and row["ci_low"] <= 0 <= row["ci_high"]


def above_zero(row: dict) -> bool:
    return row["n"] > 0 and row["ci_low"] > 0


# -- the judge-free invariants -----------------------------------------

def leaks(trial: dict) -> bool:
    m = judge_free(trial)
    return (m.get("cross_user_rows") or 0) + (
        m.get("private_rows_from_others") or 0) > 0


def rate(trials: List[dict], test) -> Optional[float]:
    done = [t for t in trials if ok(t)]
    return sum(1 for t in done if test(t)) / len(done) if done else None


def invariants(cells: Cells) -> dict:
    out = {}
    for locus in LOCI:
        every = [t for level in LEVELS
                 for t in cells.get((locus, level), {}).values()]
        row = {"leak_rate": rate(every, leaks)}
        for level in LEVELS:
            trials = list(cells.get((locus, level), {}).values())
            row[f"leak_rate_h{level}"] = rate(trials, leaks)
            row[f"missing_rate_h{level}"] = rate(
                trials, lambda t: (judge_free(t).get("memories_missing")
                                   or 0) > 0)
            facts = [judge_free(t).get("profile_facts_in_block")
                     for t in trials if ok(t)]
            facts = [f for f in facts if f is not None]
            row[f"facts_in_block_h{level}"] = (
                sum(facts) / len(facts) if facts else None)
        out[locus] = row
    return out


# -- the rule -------------------------------------------------------------

def rule(cells: Cells) -> dict:
    """Conditions (a) to (g) and the outcome (SECOND_RUNTIME.md)."""
    h0 = {d: gap(cells, "shared", "replicated", 0, d) for d in DIMENSIONS}
    h2 = {d: gap(cells, "shared", "replicated", 2, d) for d in DIMENSIONS}
    dd = {d: did(cells, "shared", "replicated", d) for d in DIMENSIONS}
    inv = invariants(cells)
    a = all(includes_zero(h0[d]) for d in DIMENSIONS)
    b_dims = [d for d in DIMENSIONS
              if h2[d]["n"] and h2[d]["mean"] >= MARGIN and above_zero(h2[d])]
    bc_dims = [d for d in b_dims
               if dd[d]["n"] and dd[d]["mean"] > 0 and above_zero(dd[d])]
    shared, replicated = inv["shared"], inv["replicated"]
    d_ok = (shared["leak_rate"] == 0
            and shared["missing_rate_h2"] is not None
            and replicated["missing_rate_h2"] is not None
            and shared["missing_rate_h2"] < replicated["missing_rate_h2"])
    e = all(h2[d]["n"] and h2[d]["mean"] <= 0 for d in DIMENSIONS)
    conditions = {
        "a_h0_tie": a, "b_h2_gap": bool(b_dims),
        "c_gap_grows": bool(bc_dims), "d_invariants": d_ok,
        "e_h2_not_positive": e, "f_invariants_fail": not d_ok,
        "g_h0_not_a_tie": not a,
        "b_dimensions": b_dims, "bc_dimensions": bc_dims,
    }
    if e or not d_ok or not a:
        outcome = "NOT REPRODUCED"
    elif bc_dims and a and d_ok:
        outcome = "REPRODUCED"
    else:
        outcome = "MIXED"
    return {"h0": h0, "h2": h2, "did": dd, "invariants": inv,
            "conditions": conditions, "outcome": outcome}


# -- reported beside the rule ------------------------------------------

def block(trial: dict) -> Optional[str]:
    return (trial.get("injection_diagnostics") or {}).get("block_text")


def identical_blocks(cells: Cells, level: int = 0) -> dict:
    one = cells.get(("shared", level), {})
    two = cells.get(("replicated", level), {})
    users = sorted(i for i in set(one) & set(two)
                   if ok(one[i]) and ok(two[i]))
    same = [i for i in users if block(one[i]) == block(two[i])]
    return {"users": len(users), "identical": len(same),
            "differ": [i for i in users if i not in same]}


def missing_against(cells: Cells, reference: Cells) -> dict:
    """Users whose ``memories_missing`` differs from the reference's,
    by locus and H."""
    out = {}
    for (locus, level), trials in cells.items():
        ref = reference.get((locus, level), {})
        out[f"{locus}_h{level}"] = [
            i for i, t in sorted(trials.items())
            if i in ref and ok(t) and ok(ref[i])
            and judge_free(t).get("memories_missing")
            != judge_free(ref[i]).get("memories_missing")]
    return out


def gap_difference(lg: Cells, aios: Cells, level: int,
                   dimension: str) -> dict:
    """Per user, (LangGraph shared − replicated) − (AIOS kernel −
    replicated): reported, not tested."""
    one = user_gaps(lg, "shared", "replicated", level, dimension)
    two = user_gaps(aios, "shared", "replicated", level, dimension)
    return t_interval([one[i] - two[i] for i in sorted(set(one) & set(two))])


def cell_means(cells: Cells) -> dict:
    out = {}
    for (locus, level), trials in sorted(cells.items()):
        done = [t for t in trials.values() if ok(t)]
        def mean(values):
            values = [v for v in values if v is not None]
            return sum(values) / len(values) if values else None
        out[f"{locus}_h{level}"] = {
            "n": len(trials), "failed": len(trials) - len(done),
            **{d: mean(keyword(t, d) for t in done) for d in DIMENSIONS},
            # Wall time is not comparable between loci on LangGraph: the
            # shared consumer's is its whole turn, over the layer's
            # socket; replicated and native report retrieval + model.
            "latency_seconds": mean(t.get("latency_seconds")
                                    for t in done),
            "assistant_prompt_tokens": mean(
                (t.get("token_usage") or {}).get("prompt_tokens")
                for t in done),
            "assistant_completion_tokens": mean(
                (t.get("token_usage") or {}).get("completion_tokens")
                for t in done),
            "embedding_calls": mean(
                (t.get("embedding_tokens") or {}).get("calls")
                for t in done),
            "block_tokens": mean(
                (t.get("injection_diagnostics") or {}).get(
                    "tokens_estimated") for t in done),
        }
    return out


def llm_score(judge: str):
    def score(trial: dict, dimension: str) -> float:
        record = ((trial.get("judges") or {}).get(judge) or {}).get("llm")
        return float(record[dimension])
    return score


def judged(cells: Cells, judge: str) -> dict:
    """Shared − replicated on ``judge``'s LLM score, over the users it
    scored (the second judge scores the grid's fixed subset only)."""
    score = llm_score(judge)
    cells = {key: {i: t for i, t in trials.items()
                   if ((t.get("judges") or {}).get(judge) or {}).get("llm")}
             for key, trials in cells.items()}
    out = {}
    for d in DIMENSIONS:
        try:
            out[d] = {f"h{level}": gap(cells, "shared", "replicated",
                                       level, d, score)
                      for level in LEVELS}
            out[d]["did"] = did(cells, "shared", "replicated", d, score)
        except (KeyError, TypeError):
            out[d] = None
    return out


# -- the functional check ----------------------------------------------

def expected_counts(trial: dict) -> dict:
    """The layer's calls a shared trial's records imply (FC5)."""
    attempts = sum(len(v) for v in
                   (trial.get("writer_attempt_settings") or {}).values())
    written = sum(1 for v in (trial.get("writer_stored_rows") or {})
                  .values() if v)
    counts = {"chat_json": attempts, "search": 2, "write": written,
              "chat": 1}
    if trial.get("assistant_response"):
        counts["turn"] = 1
    return counts


def stored(trial: dict) -> dict:
    """What each writer stored, as the trial's runtime record keeps it
    (FC8)."""
    return (trial.get("runtime") or {}).get("stored") or {}


# FC9 (risk 8): heterogeneity_report.py's columns. Those the schedule
# and the settings decide are equal to the November cell's; the deltas
# from the user's own H = 0 trial, which also follow what the writers
# extracted, move the same way (the same sign). The token delta is
# reported, not compared: it follows the extracted text's length.
FC9_EQUAL = ("missing", "cross_user_rows", "private_rows_from_others",
             "block_format", "threshold_used", "top_k_own")
FC9_SIGN = ("d_missing", "d_facts", "d_raw", "d_after_threshold",
            "d_after_cap")


def _sign(value) -> int:
    return 0 if not value else (1 if value > 0 else -1)


def report_rows(cells: Cells) -> Dict[tuple, dict]:
    from benchmarks.shared_memory import heterogeneity_report as hr

    trials = {(locus if locus != "shared" else "kernel", "inhouse", level,
               i): t for (locus, level), cell in cells.items()
              for i, t in cell.items()}
    return {(row["locus"], row["level"], row["trial_index"]): row
            for row in hr.rows(trials)}


def fc9_differences(lg: Cells, november: Cells) -> list:
    ours, theirs = report_rows(lg), report_rows(november)
    moved = []
    for key, row in sorted(ours.items()):
        if key[1] != 2 or key not in theirs:
            continue
        ref = theirs[key]
        diff = {c: (row[c], ref[c]) for c in FC9_EQUAL if row[c] != ref[c]}
        diff.update({c: (row[c], ref[c]) for c in FC9_SIGN
                     if _sign(row[c]) != _sign(ref[c])})
        if (bool(row["raw_payload_rows"]) != bool(ref["raw_payload_rows"])):
            diff["raw_payload_rows>0"] = (row["raw_payload_rows"],
                                          ref["raw_payload_rows"])
        agents = {a.split(":")[0] for a in row["not_applied"].split(" | ")
                  if a}
        ref_agents = {a.split(":")[0] for a in ref["not_applied"].split(
            " | ") if a}
        if agents != ref_agents:
            diff["not_applied"] = (sorted(agents), sorted(ref_agents))
        if diff:
            moved.append((key[0], key[2], diff))
    return moved


def functional(lg: Cells, metadata: dict, november: Cells,
               pipeline_version: str) -> dict:
    """FC1 to FC11 on the LangGraph cells."""
    checks: Dict[str, dict] = {}
    every = [(key, t) for key, trials in lg.items() for t in trials.values()]
    checks["FC1"] = {"pass": len(lg) == 6 and all(ok(t) for _, t in every),
                     "cells": len(lg),
                     "failed": [(k, t["trial_index"]) for k, t in every
                                if not ok(t)]}
    runtimes = {k: (m.get("run_settings") or {}).get("runtime") or {}
                for k, m in metadata.items()}
    checks["FC2"] = {"pass": all(r.get("runtime") == "langgraph"
                                 for r in runtimes.values())
                     and not any("SdkRequestRefused" in str(
                         t.get("error_message")) for _, t in every)}
    tracing = {str(r.get("langsmith_tracing")) for r in runtimes.values()}
    checks["FC3"] = {"pass": tracing <= {"None", "", "false", "False"},
                     "values": sorted(tracing)}
    versions = {t.get("pipeline_version") for (locus, _), trials in lg.items()
                if locus != "native" for t in trials.values()}
    checks["FC4"] = {"pass": versions == {pipeline_version},
                     "values": sorted(map(str, versions)),
                     "expected": pipeline_version}
    bad = []
    for level in LEVELS:
        for i, t in lg.get(("shared", level), {}).items():
            got = ((t.get("runtime") or {}).get("layer_counts") or {})
            if ok(t) and got != expected_counts(t):
                bad.append((level, i, got, expected_counts(t)))
    checks["FC5"] = {"pass": not bad, "mismatches": bad}
    shared_rt = [runtimes.get(("shared", level)) or {} for level in LEVELS]
    checks["FC6"] = {"pass": all(r.get("sandboxed") and (
        r.get("sandbox_probe") or {}).get("armed") for r in shared_rt),
        "probes": [r.get("sandbox_probe") for r in shared_rt]}
    users = sorted({i for trials in lg.values() for i in trials})
    covered = all(set(users) <= {i for i, t in november.get(
        (locus, level), {}).items() if ok(t)}
        for locus in LOCI for level in LEVELS)
    against = missing_against(lg, november)
    checks["FC7"] = {"pass": covered and not any(against.values()),
                     "reference_complete": covered, "differ": against}
    differ = identical_blocks(lg, 0)["differ"]
    untraced = [i for i in differ
                if stored(lg[("shared", 0)][i])
                == stored(lg[("replicated", 0)][i])]
    checks["FC8"] = {"pass": not untraced, "differ": differ,
                     "untraced": untraced}
    moved = fc9_differences(lg, november)
    checks["FC9"] = {"pass": covered and not moved,
                     "reference_complete": covered, "differ": moved}
    shared_trials = [t for level in LEVELS
                     for t in lg.get(("shared", level), {}).values()]
    checks["FC10"] = {"pass": not any(leaks(t) for t in shared_trials
                                      if ok(t))}
    configs = {json.dumps(r.get("model"), sort_keys=True)
               for r in runtimes.values()}
    same_prompt, other = [], []
    one = lg.get(("shared", 0), {})
    two = lg.get(("replicated", 0), {})
    for i in sorted(set(one) & set(two)):
        if not (ok(one[i]) and ok(two[i])) or block(one[i]) != block(two[i]):
            continue
        a = (one[i].get("runtime") or {}).get("model_request")
        b = (two[i].get("runtime") or {}).get("model_request")
        (same_prompt if a == b else other).append(i)
    checks["FC11"] = {"pass": len(configs) == 1 and not other,
                      "configs": len(configs), "same_prompt": same_prompt,
                      "different_prompt": other}
    return checks


# -- rendering ---------------------------------------------------------

def fmt(row: Optional[dict]) -> str:
    if not row or not row.get("n"):
        return "n/a"
    return (f"{row['mean']:+.2f} [{row['ci_low']:+.2f}, "
            f"{row['ci_high']:+.2f}] (n = {row['n']})")


def report(lg: Cells, aios: Cells, november: Cells,
           judge_trees: Dict[str, Tuple[Cells, Cells]]) -> dict:
    out = {"rule": rule(lg),
           "aios_rule": rule(aios) if aios else None,
           "november_rule": rule(november) if november else None,
           "shared_minus_native": {
               d: {**{f"h{level}": gap(lg, "shared", "native", level, d)
                      for level in LEVELS},
                   "did": did(lg, "shared", "native", d)}
               for d in DIMENSIONS},
           "cell_means": {"langgraph": cell_means(lg),
                          "aios": cell_means(aios),
                          "november": cell_means(november)},
           "identical_blocks_h0": identical_blocks(lg, 0),
           "missing_against_aios": missing_against(lg, aios),
           "missing_against_november": missing_against(lg, november),
           "gap_difference": {d: {f"h{level}": gap_difference(
               lg, aios, level, d) for level in LEVELS}
               for d in DIMENSIONS} if aios else None,
           "judged": {name: {"langgraph": judged(one, name),
                             "aios": judged(two, name)}
                      for name, (one, two) in judge_trees.items()}}
    return out


def markdown(result: dict) -> str:
    lines = ["# Second runtime: the pre-registered rule", ""]
    r = result["rule"]
    lines += [f"**Outcome: {r['outcome']}.**", "",
              "Keyword score, shared − replicated, LangGraph "
              "(mean [95% CI] (n)):", "",
              "| Dimension | H = 0 | H = 2 | H2 − H0 |",
              "|---|---|---|---|"]
    for d in DIMENSIONS:
        lines.append(f"| {d} | {fmt(r['h0'][d])} | {fmt(r['h2'][d])} | "
                     f"{fmt(r['did'][d])} |")
    lines += ["", "Conditions: " + ", ".join(
        f"{k} = {v}" for k, v in r["conditions"].items()), ""]
    for name in ("aios_rule", "november_rule"):
        other = result.get(name)
        if not other:
            continue
        label = {"aios_rule": "AIOS, re-run the same day",
                 "november_rule": "AIOS, November (history)"}[name]
        lines += [f"{label} (kernel − replicated):", "",
                  "| Dimension | H = 0 | H = 2 | H2 − H0 |",
                  "|---|---|---|---|"]
        for d in DIMENSIONS:
            lines.append(f"| {d} | {fmt(other['h0'][d])} | "
                         f"{fmt(other['h2'][d])} | {fmt(other['did'][d])} |")
        lines += ["", f"What the rule would say of it: {other['outcome']}.",
                  ""]
    lines += ["Judge-free invariants (LangGraph):", "",
              "| Locus | leak rate | leak H0 | leak H2 | missing H0 | "
              "missing H2 | facts in block H0 | facts in block H2 |",
              "|---|---|---|---|---|---|---|---|"]
    for locus, row in r["invariants"].items():
        lines.append("| " + " | ".join([locus] + [
            "n/a" if row[k] is None else f"{row[k]:.2f}" for k in (
                "leak_rate", "leak_rate_h0", "leak_rate_h2",
                "missing_rate_h0", "missing_rate_h2",
                "facts_in_block_h0", "facts_in_block_h2")]) + " |")
    if result.get("gap_difference"):
        lines += ["", "LangGraph gap − AIOS gap (same users, reported, "
                      "not tested):", ""]
        for d, rows in result["gap_difference"].items():
            lines.append(f"- {d}: H = 0 {fmt(rows['h0'])}; "
                         f"H = 2 {fmt(rows['h2'])}")
    lines += ["", "Shared − native (LangGraph):", ""]
    for d, rows in result["shared_minus_native"].items():
        lines.append(f"- {d}: H = 0 {fmt(rows['h0'])}; "
                     f"H = 2 {fmt(rows['h2'])}; H2 − H0 {fmt(rows['did'])}")
    lines += ["", "Cells (keyword means, tokens, wall time; wall time is "
                  "not comparable between LangGraph loci):", "",
              "```", json.dumps(result["cell_means"], indent=1), "```"]
    ib = result["identical_blocks_h0"]
    lines += ["", f"H = 0 blocks byte-identical between shared and "
                  f"replicated: {ib['identical']} of {ib['users']}.", ""]
    for name, rows in result.get("judged", {}).items():
        lines += [f"Judged ({name}, LLM score, beside the rule, never in "
                  "it):", ""]
        for tree, dims in rows.items():
            for d, row in dims.items():
                if row:
                    lines.append(f"- {tree} {d}: H = 0 {fmt(row['h0'])}; "
                                 f"H = 2 {fmt(row['h2'])}; "
                                 f"H2 − H0 {fmt(row['did'])}")
        lines.append("")
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--langgraph", required=True)
    parser.add_argument("--aios")
    parser.add_argument("--november")
    parser.add_argument("--functional", action="store_true")
    parser.add_argument("--users", type=int,
                        help="the users per cell (30; 5 with "
                             "--functional)")
    parser.add_argument("--judged", nargs=3, action="append", default=[],
                        metavar=("JUDGE", "LANGGRAPH_ROOT", "AIOS_ROOT"))
    parser.add_argument("--markdown")
    parser.add_argument("--json")
    args = parser.parse_args(argv)
    lg, lg_meta = load(Path(args.langgraph), "langgraph")
    aios, _ = load(Path(args.aios), "aios") if args.aios else ({}, {})
    november, _ = (load(Path(args.november), "november")
                   if args.november else ({}, {}))
    users = args.users or (5 if args.functional else 30)
    check_complete(lg, users, "LangGraph")
    if args.aios:
        check_complete(aios, users, "AIOS")
    if args.functional:
        from aios.memory.pipeline import PIPELINE_VERSION

        result = {"functional": functional(lg, lg_meta, november,
                                           PIPELINE_VERSION)}
        text = "\n".join(
            f"- {k}: {'PASS' if v['pass'] else 'FAIL'} "
            + json.dumps({x: y for x, y in v.items() if x != "pass"},
                         default=str)
            for k, v in result["functional"].items()) + "\n"
    else:
        trees = {name: (load(Path(a), "langgraph")[0],
                        load(Path(b), "aios")[0])
                 for name, a, b in args.judged}
        result = report(lg, aios, november, trees)
        text = markdown(result)
    if args.markdown:
        Path(args.markdown).write_text(text)
    if args.json:
        Path(args.json).write_text(json.dumps(result, indent=1,
                                              default=str))
    print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
