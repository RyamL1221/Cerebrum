"""The LongMemEval run's analysis (NeurIPS Subtask 21; AIOS
docs/EXTERNAL_BENCHMARK.md, "Pre-registration", "Calibration", "The
functional check").

- ``paired``: kernel - replicated per question, the mean with its exact
  conditional 95% interval (Clopper-Pearson on b / m, scaled by m / n);
- ``power``: the rule's (b) power by exact enumeration;
- ``rule``: SUPPORTED, NOT SUPPORTED or MIXED, with every clause;
- ``calibration``: the evidence gain g, the share f of questions whose
  evidence reached the block, the threshold (STOP if g < 0.25 or
  f < 0.5) and the power recomputed with the gap s x g;
- ``functional_check``: FC1 to FC11 and FC13, judge-free (FC12 is the
  judge route's, ``lme_judge``);
- ``sensitivity``: beside the rule at 240, the H = 2 difference without
  the lid-closed questions and with their replicated answers counted
  all correct and all incorrect ("The extension's cells");
- ``merge_cells``: a cell's two results files as one (the extension's
  30 with the scored 210, "Extension (R3)"), refused unless both come
  from the same frozen run; ``read_labels``: one judge's labels from
  several files; ``agreement``: two judges over the distinct answers.

    python -m benchmarks.shared_memory.lme_analysis calibration ...
    python -m benchmarks.shared_memory.lme_analysis fc ...
    python -m benchmarks.shared_memory.lme_analysis rule \
        --cells A.json B.json ... --labels L1.jsonl L2.jsonl
    python -m benchmarks.shared_memory.lme_analysis agreement \
        --labels PRIMARY.jsonl ... --other OTHER.jsonl ...
    python -m benchmarks.shared_memory.lme_analysis sensitivity \
        --cells A.json B.json ... --labels L1.jsonl L2.jsonl \
        --trials 262,263 --pairs kernel_h0:replicated_h0:257
"""
import argparse
import json
import math
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from benchmarks.shared_memory import longmemeval as lme
from benchmarks.shared_memory import lme_judge
from benchmarks.shared_memory import lme_schedule

ALPHA = 0.05
MIN_DIFF = 0.05
GAIN_THRESHOLD = 0.25
REACH_THRESHOLD = 0.5
P01 = 0.06
NUM_CTX = 16384
# FC13: the spec's upper estimate for the eight cells at 210 questions.
UPPER_HOURS = 18.0


# -- statistics ---------------------------------------------------------------

def _beta_ppf(q: float, a: float, b: float) -> float:
    from scipy.stats import beta
    return float(beta.ppf(q, a, b))


def clopper_pearson(k: int, m: int, alpha: float = ALPHA
                    ) -> Tuple[float, float]:
    lo = 0.0 if k == 0 else _beta_ppf(alpha / 2, k, m - k + 1)
    hi = 1.0 if k == m else _beta_ppf(1 - alpha / 2, k + 1, m - k)
    return lo, hi


def exact_interval(b: int, c: int, n: int, alpha: float = ALPHA
                   ) -> Tuple[float, float]:
    """The exact conditional interval of (b - c) / n: m = b + c, the
    Clopper-Pearson interval (p_L, p_U) of b / m, scaled to
    ((m / n)(2 p_L - 1), (m / n)(2 p_U - 1)); [0, 0] at m = 0."""
    m = b + c
    if m == 0:
        return 0.0, 0.0
    lo, hi = clopper_pearson(b, m, alpha)
    return (m / n) * (2 * lo - 1), (m / n) * (2 * hi - 1)


def wilson(k: int, n: int, z: float = 1.959963984540054
           ) -> Tuple[float, float]:
    if n == 0:
        return 0.0, 0.0
    p = k / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return centre - half, centre + half


def paired(first: Dict[int, Optional[bool]],
           second: Dict[int, Optional[bool]]) -> dict:
    """first - second over the trials both labelled."""
    trials = sorted(t for t in first if first[t] is not None
                    and second.get(t) is not None)
    b = sum(1 for t in trials if first[t] and not second[t])
    c = sum(1 for t in trials if second[t] and not first[t])
    n = len(trials)
    lo, hi = exact_interval(b, c, n) if n else (0.0, 0.0)
    return {"n": n, "b": b, "c": c, "mean": (b - c) / n if n else 0.0,
            "lo": lo, "hi": hi}


def power(n: int, p10: float, p01: float, minimum: float = MIN_DIFF
          ) -> float:
    """The probability that (b) passes: the exact interval above 0 and
    the mean at least ``minimum``, with m ~ Binomial(n, p10 + p01) and
    b | m ~ Binomial(m, p10 / (p10 + p01))."""
    from scipy.stats import binom

    total = 0.0
    q = p10 / (p10 + p01)
    for m in range(n + 1):
        pm = float(binom.pmf(m, n, p10 + p01))
        if pm < 1e-12:
            continue
        for b in range(m + 1):
            if (2 * b - m) / n < minimum:
                continue
            if b == 0 or _beta_ppf(ALPHA / 2, b, m - b + 1) <= 0.5:
                continue
            total += pm * float(binom.pmf(b, m, q))
    return total


def paired_t(values: List[float]) -> dict:
    from scipy.stats import t as student

    n = len(values)
    mean = sum(values) / n if n else 0.0
    if n < 2:
        return {"n": n, "mean": mean, "lo": None, "hi": None}
    sd = math.sqrt(sum((v - mean) ** 2 for v in values) / (n - 1))
    half = float(student.ppf(0.975, n - 1)) * sd / math.sqrt(n)
    return {"n": n, "mean": mean, "lo": mean - half, "hi": mean + half}


def kappa(a: List[bool], b: List[bool]) -> Optional[float]:
    n = len(a)
    if not n:
        return None
    po = sum(x == y for x, y in zip(a, b)) / n
    pa, pb = sum(a) / n, sum(b) / n
    pe = pa * pb + (1 - pa) * (1 - pb)
    return None if pe == 1 else (po - pe) / (1 - pe)


# -- cells --------------------------------------------------------------------

# A cell's files merge (the extension's 30 with the scored 210, R3) only
# when these agree: the same frozen code, data, schedule, settings,
# decoding and local models.
SAME_RUN = ("commits", "derived_sha256", "schedule", "settings",
            "decoding", "local_models", "num_ctx", "assistant_llms",
            "kernel_sessions")
# Only a scored file and an extension file merge (R3).
MERGEABLE = {"scored", "extension"}


def merge_cells(first: dict, second: dict) -> dict:
    """One cell from two of its results files: the results in trial
    order, refused when the files differ in ``SAME_RUN`` or share a
    trial; complete only if both are."""
    roles = [p.get("role") for p in first.get("parts") or [first]]
    roles.append(second.get("role"))
    if not set(roles) <= MERGEABLE:
        raise ValueError(f"{first['cell']}_h{first['h']}: only scored and "
                         f"extension files merge, not {roles}")
    for key in SAME_RUN:
        if first.get(key) != second.get(key):
            raise ValueError(f"{first['cell']}_h{first['h']}: the files "
                             f"differ in {key}")
    shared = ({r["trial"] for r in first["results"]}
              & {r["trial"] for r in second["results"]})
    if shared:
        raise ValueError(f"{first['cell']}_h{first['h']}: trials in both "
                         f"files: {sorted(shared)}")
    part = lambda b: {"role": b.get("role"), "run_id": b.get("run_id"),
                      "n": len(b["results"])}
    body = dict(first)
    body["parts"] = first.get("parts") or [part(first)]
    body["parts"] = body["parts"] + [part(second)]
    body["role"] = "+".join(p["role"] for p in body["parts"])
    body["results"] = sorted(first["results"] + second["results"],
                             key=lambda r: r["trial"])
    body["trials"] = sorted(list(first.get("trials") or [])
                            + list(second.get("trials") or []))
    body["failed_trials"] = (list(first.get("failed_trials") or [])
                             + list(second.get("failed_trials") or []))
    body["complete"] = bool(first.get("complete")
                            and second.get("complete"))
    body["wall_seconds"] = ((first.get("wall_seconds") or 0)
                            + (second.get("wall_seconds") or 0))
    return body


def load_cells(paths: List[Path]) -> Dict[str, dict]:
    """The cells of ``paths``; two files of one cell are merged."""
    out: Dict[str, dict] = {}
    for p in paths:
        body = lme_judge.load_cell(p)
        name = f"{body['cell']}_h{body['h']}"
        out[name] = merge_cells(out[name], body) if name in out else body
    return out


def by_trial(body: dict) -> Dict[int, dict]:
    return {r["trial"]: r for r in body["results"]}


def complete(body: dict) -> bool:
    return bool(body.get("complete")) and not body.get("failed_trials")


def _m(r: dict, key: str) -> Any:
    return (r.get("measures") or {}).get(key)


# -- the rule -----------------------------------------------------------------

def block_tie(kernel: dict, replicated: dict) -> dict:
    """(a)'s block clause: per question, the blocks byte-identical, or
    different with different stored rows (traced); else untraced."""
    k, r = by_trial(kernel), by_trial(replicated)
    identical, traced, untraced = [], [], []
    for t in sorted(k):
        if _m(k[t], "block_sha256") == _m(r[t], "block_sha256"):
            identical.append(t)
        elif (k[t].get("stored") or {}).get("digest") != \
                (r[t].get("stored") or {}).get("digest"):
            traced.append(t)
        else:
            untraced.append(t)
    return {"identical": len(identical), "traced": traced,
            "untraced": untraced}


def rate(body: dict, key: str, trials: Optional[List[int]] = None
         ) -> Tuple[int, int]:
    rows = [r for r in body["results"]
            if trials is None or r["trial"] in trials]
    return sum(1 for r in rows if _m(r, key)), len(rows)


def rule(cells: Dict[str, dict], labels: Dict[str, Dict[int, Any]]
         ) -> dict:
    """The pre-registered rule on the primary judge's labels."""
    need = ("kernel_h0", "replicated_h0", "kernel_h2", "replicated_h2")
    for name in need:
        if name not in cells or not complete(cells[name]):
            raise ValueError(f"{name} is missing or incomplete")
    tie = block_tie(cells["kernel_h0"], cells["replicated_h0"])
    h0 = paired(labels["kernel_h0"], labels["replicated_h0"])
    h2 = paired(labels["kernel_h2"], labels["replicated_h2"])
    leaks = sum(rate(cells[c], "leak")[0] for c in ("kernel_h0",
                                                    "kernel_h2"))
    kernel_trials = sum(rate(cells[c], "leak")[1] for c in ("kernel_h0",
                                                            "kernel_h2"))
    lost_k = rate(cells["kernel_h2"], "evidence_lost")
    lost_r = rate(cells["replicated_h2"], "evidence_lost")
    a = not tie["untraced"] and h0["lo"] <= 0 <= h0["hi"]
    b = h2["mean"] >= MIN_DIFF and h2["lo"] > 0
    c = leaks == 0 and lost_k[0] / lost_k[1] < lost_r[0] / lost_r[1]
    d, e, f = h2["mean"] <= 0, not c, not a
    if a and b and c:
        outcome = "SUPPORTED"
    elif d or e or f:
        outcome = "NOT SUPPORTED"
    else:
        outcome = "MIXED"
    return {"outcome": outcome,
            "clauses": {"a": a, "b": b, "c": c, "d": d, "e": e, "f": f},
            "h0_block_tie": tie, "h0": h0, "h2": h2,
            "kernel_leaks": leaks, "kernel_trials": kernel_trials,
            "evidence_lost_h2": {"kernel": lost_k, "replicated": lost_r}}


def reported(cells: Dict[str, dict], labels: Dict[str, Dict[int, Any]],
             records: Dict[str, dict]) -> dict:
    """The pre-registration's "Reported, not in the rule"."""
    out: Dict[str, Any] = {"accuracy": {}, "by_evidence": {},
                           "blocks": {}}
    for name, body in cells.items():
        lab = labels.get(name) or {}
        per_type: Dict[str, List[bool]] = defaultdict(list)
        split: Dict[bool, List[bool]] = defaultdict(list)
        for r in body["results"]:
            v = lab.get(r["trial"])
            if v is None:
                continue
            per_type[r["question_type"]].append(v)
            if r.get("measures"):
                split[bool(_m(r, "evidence_in_block"))].append(v)
        allv = [v for vs in per_type.values() for v in vs]
        out["accuracy"][name] = {
            t: {"k": sum(vs), "n": len(vs), "acc": sum(vs) / len(vs),
                "wilson": wilson(sum(vs), len(vs))}
            for t, vs in list(per_type.items()) + [("all", allv)] if vs}
        out["by_evidence"][name] = {
            ("in_block" if k else "not_in_block"): {
                "k": sum(vs), "n": len(vs), "acc": sum(vs) / len(vs)}
            for k, vs in split.items() if vs}
        rows = [r for r in body["results"] if r.get("measures")]
        out["blocks"][name] = {
            "rows_mean": _mean(_m(r, "block_rows") for r in rows),
            "tokens_mean": _mean(_m(r, "tokens_estimated") for r in rows),
            "cap_bound": sum(1 for r in rows if _m(r, "cap_bound")),
            "budget_bound": sum(1 for r in rows if _m(r, "budget_bound")),
            "evidence_lost": sum(1 for r in rows
                                 if _m(r, "evidence_lost")),
            "leak": sum(1 for r in rows if _m(r, "leak")),
            "recall_all_session": sum(1 for r in rows
                                      if _m(r, "recall_all_session")),
            "wall_seconds": body.get("wall_seconds"), "n": len(rows)}
    for h in (0, 2):
        k, n = f"kernel_h{h}", f"native_h{h}"
        if k in labels and n in labels:
            out[f"kernel_minus_native_h{h}"] = paired(labels[k], labels[n])
        by_type = {}
        kk, rr = labels.get(f"kernel_h{h}"), labels.get(f"replicated_h{h}")
        if kk and rr:
            types = {r["trial"]: r["question_type"]
                     for r in cells[f"kernel_h{h}"]["results"]}
            for t in lme.TYPES:
                ts = [i for i in types if types[i] == t]
                by_type[t] = paired({i: kk.get(i) for i in ts},
                                    {i: rr.get(i) for i in ts})
            out[f"by_type_h{h}"] = by_type
    if all(f"{c}_h{h}" in labels for c in ("kernel", "replicated")
           for h in (0, 2)):
        did = []
        for t in labels["kernel_h2"]:
            vals = [labels[f"{c}_h{h}"].get(t) for c, h in (
                ("kernel", 2), ("replicated", 2), ("kernel", 0),
                ("replicated", 0))]
            if None not in vals:
                did.append((vals[0] - vals[1]) - (vals[2] - vals[3]))
        out["difference_in_differences"] = paired_t(did)
    if "single_writer_h0" in cells and "kernel_h0" in cells:
        out["single_writer_block_identity"] = block_identity(
            cells["single_writer_h0"], cells["kernel_h0"])
    return out


def _mean(values) -> Optional[float]:
    vs = [v for v in values if isinstance(v, (int, float))]
    return sum(vs) / len(vs) if vs else None


def block_identity(a: dict, b: dict) -> dict:
    ta, tb = by_trial(a), by_trial(b)
    same = [t for t in ta if t in tb and
            _m(ta[t], "block_sha256") == _m(tb[t], "block_sha256")]
    return {"identical": len(same), "n": len(ta),
            "different": sorted(set(ta) - set(same))}


def judge_agreement(primary: Dict[int, Any], other: Dict[int, Any]
                    ) -> dict:
    ts = [t for t in primary if primary[t] is not None
          and other.get(t) is not None]
    a, b = [primary[t] for t in ts], [other[t] for t in ts]
    return {"n": len(ts),
            "equal": sum(x == y for x, y in zip(a, b)) / len(ts)
            if ts else None, "kappa": kappa(a, b)}


# -- the calibration ------------------------------------------------------------

def s_share(schedule: dict, role: str = "scored") -> Tuple[int, int]:
    """s: the questions whose evidence the schedule hides from
    replicated and not from the kernel (definite losses only)."""
    ts = [t for t in schedule["trials"] if t["role"] == role]
    k = sum(1 for t in ts
            if t["h2_prediction"]["kernel_keeps_replicated_loses"])
    return k, len(ts)


def calibration(kernel: dict, no_memory: dict,
                labels_k: Dict[int, Any], labels_n: Dict[int, Any],
                s: float) -> dict:
    """g, f per type and over the 40, the threshold, the power."""
    for body in (kernel, no_memory):
        if not complete(body) or body["role"] != "calibration":
            raise ValueError("the calibration needs its two complete "
                             "calibration cells")
    k = by_trial(kernel)
    groups: Dict[str, List[int]] = defaultdict(list)
    for t, r in k.items():
        groups[r["question_type"]].append(t)
    groups["all"] = sorted(k)
    out: Dict[str, Any] = {}
    for name, ts in groups.items():
        ts = [t for t in ts if labels_k.get(t) is not None
              and labels_n.get(t) is not None]
        reach = [t for t in ts if _m(k[t], "evidence_in_block")]
        acc_m = sum(labels_k[t] for t in ts) / len(ts) if ts else None
        acc_n = sum(labels_n[t] for t in ts) / len(ts) if ts else None
        cond = ([labels_k[t] - labels_n[t] for t in reach])
        out[name] = {
            "n": len(ts), "acc_memory": acc_m, "acc_no_memory": acc_n,
            "g": acc_m - acc_n if ts else None,
            "f": len(reach) / len(ts) if ts else None,
            "g_given_reach": sum(cond) / len(cond) if cond else None,
            "n_reach": len(reach)}
    g, f = out["all"]["g"], out["all"]["f"]
    stop = g < GAIN_THRESHOLD or f < REACH_THRESHOLD
    gap = s * g
    p10 = gap + P01
    pw = {str(n): (power(n, p10, P01) if gap > 0 and p10 < 1 else 0.0)
          for n in (210, 240)}
    return {"by_type": out, "g": g, "f": f, "s": s, "gap": gap,
            "p01": P01, "power": pw,
            "threshold": {"g_min": GAIN_THRESHOLD,
                          "f_min": REACH_THRESHOLD},
            "decision": "STOP" if stop else "GO ON"}


# -- the functional check -----------------------------------------------------

def functional_check(cells: Dict[str, dict], records: Dict[str, dict],
                     schedule: dict) -> dict:
    """FC1 to FC11 and FC13 on the check's cells (FC12 is the judge
    route's). Each entry: {pass, detail}."""
    fc: Dict[str, Dict[str, Any]] = {}
    sched_trials = schedule["trials"]

    def put(name, ok, detail):
        fc[name] = {"pass": bool(ok), "detail": detail}

    failed = {n: b.get("failed_trials") for n, b in cells.items()
              if b.get("failed_trials") or not b.get("complete")}
    put("FC1", not failed, failed or "every trial completed")
    manifest = lme.load_manifest()
    bad = [n for n, b in cells.items()
           if b["source"]["sha256"] != lme.SOURCE_SHA256
           or b["derived_sha256"] != manifest["derived"]["sha256"]
           or not b["schedule"].get("schedule_sha256")]
    put("FC2", not bad, bad or "source, derived and schedule hashes "
        "recorded and pinned")
    problems = []
    for name, body in cells.items():
        if body["cell"] == "no_memory":
            continue
        for r in body["results"]:
            st = r.get("stored") or {}
            rec = records[r["question_id"]]
            want: Counter = Counter()
            for s in rec["sessions"]:
                w = "profile_agent" if body["cell"] == "single_writer" \
                    else s["writer"]
                want[w] += len(s["events"])
            got = Counter(st.get("per_writer") or {})
            if got != +want:
                problems.append(f"{name} {r['trial']}: rows {dict(got)} "
                                f"!= {dict(+want)}")
            if st.get("problem_count") or st.get("events_missing") or \
                    st.get("events_repeated"):
                problems.append(f"{name} {r['trial']}: {st.get('problems')}"
                                f" missing {st.get('events_missing')} "
                                f"repeated {st.get('events_repeated')}")
            if body["h"] == 0 and st.get("shared") != st.get("total"):
                problems.append(f"{name} {r['trial']}: not all shared")
    put("FC3", not problems, problems[:20] or "rows as the split gives")
    bad = []
    for name, body in cells.items():
        s = body.get("settings") or {}
        lm = body.get("local_models") or {}
        model = (lm.get("models") or {}).get("ollama/qwen2.5:7b") or {}
        if s.get("max_injected_memories") != 10 or \
                s.get("max_memory_tokens") != 2000 or \
                s.get("supersession") != "off" or \
                not lm.get("ollama_version") or not model.get("digest") or \
                body.get("num_ctx") != NUM_CTX or \
                (body.get("decoding") or {}).get("temperature") != 0.0:
            bad.append(name)
    digests = {((b.get("local_models") or {}).get("models") or {}).get(
        "ollama/qwen2.5:7b", {}).get("digest") for b in cells.values()}
    put("FC4", not bad and len(digests) == 1,
        {"bad": bad, "digests": sorted(map(str, digests))})
    if "kernel_h0" in cells and "replicated_h0" in cells:
        tie = block_tie(cells["kernel_h0"], cells["replicated_h0"])
        k, r = by_trial(cells["kernel_h0"]), by_trial(cells["replicated_h0"])
        tokens = [t for t in k if _m(k[t], "prompt_tokens")
                  != _m(r[t], "prompt_tokens")]
        put("FC5", tie["identical"] == len(k) and not tokens,
            {"tie": tie, "prompt_tokens_differ": tokens,
             "note": "prompts compared by Ollama's prompt token count "
                     "beside the block bytes"})
        put("FC6", *_native_rows(cells["kernel_h0"],
                                 cells.get("native_h0")))
    if "single_writer_h0" in cells and "kernel_h0" in cells:
        ident = block_identity(cells["single_writer_h0"],
                               cells["kernel_h0"])
        put("FC7", ident["identical"] == ident["n"], ident)
    if "no_memory_h0" in cells:
        bad = [r["trial"] for r in cells["no_memory_h0"]["results"]
               if r.get("writes") or _m(r, "block_rows")]
        put("FC8", not bad, bad or "nothing written, no block")
    put("FC9", *_h2_predictions(cells, sched_trials))
    leaks = []
    for name, body in cells.items():
        for r in body["results"]:
            if not _m(r, "leak"):
                continue
            pred = sched_trials[r["trial"]].get("h2_prediction") or {}
            if body["cell"] != "native" or body["h"] != 2 or \
                    not pred.get("native_leak"):
                leaks.append(f"{name} {r['trial']}")
    put("FC10", not leaks, leaks or "no unpredicted leak")
    over = [f"{n} {r['trial']}" for n, b in cells.items()
            for r in b["results"]
            if (_m(r, "prompt_tokens") or 0) >= NUM_CTX]
    put("FC11", not over, over or "every prompt under num_ctx")
    proj = {}
    for name, body in cells.items():
        walls = [r["wall_seconds"] for r in body["results"]]
        if walls:
            proj[name] = sum(walls) / len(walls) * 210 / 3600
    total = sum(proj.values())
    put("FC13", total <= 2 * UPPER_HOURS,
        {"hours_per_cell_at_210": proj, "total_hours": total,
         "limit_hours": 2 * UPPER_HOURS})
    fc["passed"] = all(v["pass"] for v in fc.values()
                       if isinstance(v, dict) and "pass" in v)
    return fc


def _native_rows(kernel: dict, native: Optional[dict]) -> Tuple[bool, Any]:
    if native is None:
        return False, "no native_h0 cell"
    k, n = by_trial(kernel), by_trial(native)
    unexplained = []
    for t in k:
        ek = [m.get("provenance_event") for m in
              (k[t].get("diagnostics") or {}).get("injected_memories", [])]
        dn = (n[t].get("diagnostics") or {}).get("injected_memories", [])
        en = [m.get("provenance_event") for m in dn]
        if ek == en:
            continue
        texts = [m.get("content") for m in dn]
        dedupe = len(set(texts)) < len(texts)
        budget = bool(_m(k[t], "budget_bound"))
        if not (dedupe or budget):
            unexplained.append(t)
    return not unexplained, unexplained or "native's rows are the kernel's"


def _h2_predictions(cells: Dict[str, dict], trials: List[dict]
                    ) -> Tuple[bool, Any]:
    """FC9: each H = 2 evidence-lost status against the schedule's
    prediction; a difference is explained by a V4 consumer or a V5
    writer (rank or score), or by the evidence not reaching the
    kernel's H = 0 block (rank)."""
    h0 = by_trial(cells["kernel_h0"]) if "kernel_h0" in cells else {}
    bad = []
    for cell, key in (("kernel", "kernel_lost"),
                      ("replicated", "replicated_lost")):
        body = cells.get(f"{cell}_h2")
        if body is None:
            continue
        for r in body["results"]:
            pred = trials[r["trial"]]["h2_prediction"]
            lost = bool(_m(r, "evidence_lost"))
            if lost == pred[key]:
                continue
            variants = r.get("variants") or {}
            explained = (
                pred.get("replicated_maybe_lost") or pred.get("v5_writer")
                or "V1" == variants.get("assistant_agent")
                or (lost and h0.get(r["trial"]) is not None
                    and _m(h0[r["trial"]], "evidence_lost")))
            if not explained:
                bad.append({"cell": cell, "trial": r["trial"],
                            "predicted_lost": pred[key], "lost": lost,
                            "variants": variants})
    return not bad, bad or "every H = 2 status as predicted or explained"


# -- the CLI ------------------------------------------------------------------

def read_labels(paths: List[Path]) -> Dict[str, dict]:
    """One judge's labels from several files (the 210's window and the
    extension's); a key labelled differently in two files is refused."""
    done: Dict[str, dict] = {}
    for path in paths:
        if not Path(path).exists():  # else a window's trials drop out
            raise FileNotFoundError(f"no labels at {path}")
        for key, row in lme_judge._done(path).items():
            if key in done and done[key]["label"] != row["label"]:
                raise ValueError(f"{key} is labelled both ways")
            done[key] = row
    return done


def _labels(paths: List[Path], cells: Dict[str, dict]
            ) -> Dict[str, Dict[int, Any]]:
    done = read_labels(paths)
    return {name: lme_judge.labels(body, done)
            for name, body in cells.items()}


def agreement(primary: Dict[str, dict], other: Dict[str, dict]) -> dict:
    """Two judges over the distinct answers both labelled."""
    keys = sorted(k for k in primary if k in other)
    a = [bool(primary[k]["label"]) for k in keys]
    b = [bool(other[k]["label"]) for k in keys]
    return {"n": len(keys),
            "equal": sum(x == y for x, y in zip(a, b)) / len(keys)
            if keys else None,
            "kappa": kappa(a, b) if keys else None}


def sensitivity(labels: Dict[str, Dict[int, Any]], lid_closed: List[int],
                same_prompt: List[Tuple[str, str, int]]) -> dict:
    """Beside the rule at 240, never in it (AIOS
    docs/EXTERNAL_BENCHMARK.md, "The extension's cells"; defined before
    any label of an extension answer). ``lid_closed``: the questions
    whose replicated answer at H = 2 exists only from a generation made
    with the lid closed. The H = 2 paired difference kernel - replicated
    as judged, without those questions, and with those replicated
    answers all counted correct and all counted incorrect, each with
    whether the rule's (b) would hold on it; and the two labels of each
    same-prompt pair of ``same_prompt`` (first cell, second cell,
    trial)."""
    k2, r2 = labels["kernel_h2"], labels["replicated_h2"]
    closed = sorted(lid_closed)
    for t in closed:
        if k2.get(t) is None or r2.get(t) is None:
            raise ValueError(f"trial {t} is not labelled in both H = 2 "
                             "cells")

    def stats(first: dict, second: dict) -> dict:
        p = paired(first, second)
        p["clause_b"] = p["mean"] >= MIN_DIFF and p["lo"] > 0
        return p

    drop = set(closed)
    out: Dict[str, Any] = {
        "lid_closed": closed,
        "as_judged": stats(k2, r2),
        "without": stats({t: v for t, v in k2.items() if t not in drop},
                         {t: v for t, v in r2.items() if t not in drop}),
        "all_correct": stats(k2, {**r2, **{t: True for t in closed}}),
        "all_incorrect": stats(k2, {**r2, **{t: False for t in closed}}),
        "same_prompt_pairs": []}
    for first, second, t in same_prompt:
        a, b = labels[first].get(t), labels[second].get(t)
        if a is None or b is None:
            raise ValueError(f"trial {t} is not labelled in {first} and "
                             f"{second}")
        out["same_prompt_pairs"].append({
            "first": first, "second": second, "trial": t,
            "labels": [a, b], "split": a != b})
    return out


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("command", choices=("calibration", "fc", "rule",
                                        "power", "s", "agreement",
                                        "sensitivity"))
    ap.add_argument("--cells", nargs="*", type=Path, default=[])
    ap.add_argument("--labels", nargs="+", type=Path,
                    help="the judge's label files (merged)")
    ap.add_argument("--other", nargs="+", type=Path,
                    help="agreement: the other judge's label files")
    ap.add_argument("--trials", default="",
                    help="sensitivity: the lid-closed trials, 262,263,...")
    ap.add_argument("--pairs", default="",
                    help="sensitivity: same-prompt pairs, "
                         "kernel_h0:replicated_h0:257,...")
    ap.add_argument("--out", type=Path)
    args = ap.parse_args(argv)
    schedule = json.loads(lme_schedule.PATH.read_text())
    if args.command == "s":
        k, n = s_share(schedule)
        print(json.dumps({"s": k / n, "k": k, "n": n}))
        return 0
    if args.command == "agreement":
        result = agreement(read_labels(args.labels),
                           read_labels(args.other))
        text = json.dumps(result, indent=1, sort_keys=True)
        if args.out:
            args.out.write_text(text + "\n")
        print(text)
        return 0
    cells = load_cells(args.cells)
    if args.command == "sensitivity":
        pairs = [(a, b, int(t)) for a, b, t in (
            x.split(":") for x in args.pairs.split(",") if x)]
        result = sensitivity(
            _labels(args.labels, cells),
            [int(t) for t in args.trials.split(",") if t], pairs)
        text = json.dumps(result, indent=1, sort_keys=True)
        if args.out:
            args.out.write_text(text + "\n")
        print(text)
        return 0
    if args.command == "fc":
        _h, recs = lme.load_derived()
        result = functional_check(cells, {r["question_id"]: r
                                          for r in recs}, schedule)
    elif args.command == "calibration":
        labels = _labels(args.labels, cells)
        k, n = s_share(schedule)
        result = calibration(cells["kernel_h0"], cells["no_memory_h0"],
                             labels["kernel_h0"], labels["no_memory_h0"],
                             k / n)
    else:
        _h, recs = lme.load_derived()
        labels = _labels(args.labels, cells)
        result = {"rule": rule(cells, labels),
                  "reported": reported(cells, labels,
                                       {r["question_id"]: r for r in recs})}
    text = json.dumps(result, indent=1, sort_keys=True, default=str)
    if args.out:
        args.out.write_text(text + "\n")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
