"""Re-measure the missing-fact judge's reliability on SAVED trials.

The Subtask-11 live estimate (15% decoy false-relevance) rested on 20
decoys, and single-user runs reused one fixed decoy persona, so the same
two decoys were judged on every trial. This script re-judges already
collected trials — no assistant calls, no new harness run — with decoys
drawn from the persona pool in ``facts.py``:

* the QUERY and the REAL fact list come from a run's
  ``missing_fact_audit.jsonl``;
* the RESPONSE comes from the run's episode log
  (``logs/episodes/<run_id>.jsonl`` ``response`` events, in trial order);
* each trial is judged ``--replicates`` times, each time with the real
  facts plus ``N_DECOYS`` decoys from a DIFFERENT pool persona — the same
  list shape the live harness sends, so the judge sees what it sees live.

With ``--decoys-from-dataset <pm_v1.json>`` (Subtask 15) the decoys
come instead from OTHER users of the dataset's ``--split`` (their
profile plus the task context of one of their interactions): decoys
that look like the trial's own data, so the rate measures the judge on
the benchmark it is used on.

It reports the decoy false-relevance rate (overall and by the decoy's own
fact type), the rate real facts are marked relevant, how often the
replicates agree on a real fact, and a seeded sample of judgments with
the judge's reasons. Everything is written under ``--output``:
``missing_fact_audit.jsonl`` (one row per judge call, reasons included)
and ``summary.json``.

Needs a running kernel (the judge call goes through it), like the harness.

Usage::

    python -m benchmarks.shared_memory.rejudge_missing_facts \\
        --audit results/s11_gatesoff2/missing_fact_audit.jsonl \\
        --audit results/s11_tuned/missing_fact_audit.jsonl \\
        --episode-dir ../AIOS/logs/episodes \\
        --judge-model gpt-5.4:azure --output results/s11_rejudge

    # Recompute the summary from an existing output, no judge calls:
    python -m benchmarks.shared_memory.rejudge_missing_facts \\
        --output results/s11_rejudge --summarize-only
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import random
import sys
from collections import defaultdict
from typing import Any, Dict, List

_project_root = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", ".."))
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

from benchmarks.shared_memory.facts import (  # noqa: E402
    DECOY_PERSONAS,
    FactRecord,
    N_DECOYS,
    build_decoy_facts,
    decoy_persona_at,
)

logger = logging.getLogger(__name__)

AUDIT_NAME = "missing_fact_audit.jsonl"


def _read_jsonl(path: str) -> List[dict]:
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def load_trials(audit_path: str, episode_dir: str,
                dataset_path: str = None) -> List[dict]:
    """One dict per saved trial: run id, trial ordinal, query, response
    (from the episode log), and the real facts as ``FactRecord``s.

    A row with no facts (the live judge call failed, so the harness
    recorded none) gets its real facts rebuilt from ``dataset_path``:
    the user's profile and the task context of that user's n-th
    interaction (rows are in trial order).
    """
    rebuild = None
    if dataset_path:
        with open(dataset_path, encoding="utf-8") as fh:
            ds = json.load(fh)
        rebuild = {u["user_key"]: u for u in ds["users"]}
    seen_per_user: Dict[str, int] = defaultdict(int)
    rows = _read_jsonl(audit_path)
    if not rows:
        return []
    run_id = rows[0]["run_id"]
    events = _read_jsonl(os.path.join(episode_dir, f"{run_id}.jsonl"))
    responses = [e["response_text"] for e in events
                 if e.get("event") == "response"]
    if len(responses) != len(rows):
        raise SystemExit(
            f"{run_id}: {len(rows)} audit rows but {len(responses)} "
            "response events — cannot align trials")
    trials = []
    for i, (row, response) in enumerate(zip(rows, responses)):
        if row.get("response") != response:
            raise SystemExit(
                f"{run_id} trial {i}: audit response differs from the "
                "episode-log response — trials are misaligned")
        reals = [
            FactRecord(fact_id=f["fact_id"], text=f["text"],
                       category=f["category"],
                       source_user_id=row.get("user_id", ""),
                       source_category=f["category"])
            for f in row["facts"] if not f["is_decoy"]
        ]
        uid = row.get("user_id", "")
        n_user = seen_per_user[uid]
        seen_per_user[uid] += 1
        if not reals and rebuild is not None:
            reals = _rebuilt_reals(rebuild, uid, n_user)
        trials.append({
            "run_id": run_id, "trial": i, "user_id": row.get("user_id", ""),
            "query": row["query"], "response": response, "reals": reals,
            "original": {f["fact_id"]: f for f in row["facts"]
                         if not f["is_decoy"]},
        })
    return trials


def _rebuilt_reals(users: dict, user_id: str, interaction: int):
    """Real facts of ``user_id``'s ``interaction``-th trial, from the
    dataset (the same inventory the live harness builds)."""
    from benchmarks.shared_memory.facts import build_real_facts
    from benchmarks.shared_memory.models import (
        SyntheticProfile, SyntheticTaskContext, SyntheticTrialData,
    )

    key = dataset_user_key(user_id, users)
    if not key:
        return []
    u = users[key]
    it = u["interactions"][interaction]
    return build_real_facts(SyntheticTrialData(
        profile=SyntheticProfile(**u["profile"]),
        task_context=SyntheticTaskContext(**it["task_context"]),
        follow_up_query=it["follow_up_query"], user_id=user_id))


def decoys_for(trial: dict, replicate: int, persona_idx: int,
               n: int = N_DECOYS, source=None) -> List[FactRecord]:
    """``n`` seeded decoys from pool persona ``persona_idx`` (or from
    ``source``, another user's trial data), skipping any whose value
    occurs in one of the trial's real facts."""
    real_text = " ".join(f.text for f in trial["reals"]).casefold()
    pool = build_decoy_facts(
        source if source is not None else decoy_persona_at(persona_idx),
        trial["user_id"], n=10 ** 6,
        seed=f"{trial['run_id']}|{trial['trial']}|{replicate}")
    return [d for d in pool if d.value.casefold() not in real_text][:n]


def dataset_user_key(user_id: str, keys) -> str:
    """The dataset user key a run-scoped user id starts with."""
    for key in sorted(keys, key=len, reverse=True):
        if user_id.startswith(key + "_") or user_id == key:
            return key
    return ""


def dataset_decoy_sources(dataset_path: str, split: str):
    """``{user_key: [SyntheticTrialData per interaction]}`` for the
    split's users: candidate decoy sources (Subtask 15)."""
    from benchmarks.shared_memory.models import (
        SyntheticProfile, SyntheticTaskContext, SyntheticTrialData,
    )

    with open(dataset_path, encoding="utf-8") as fh:
        ds = json.load(fh)
    users = {u["user_key"]: u for u in ds["users"]}
    out = {}
    for key in ds["splits"][split]:
        u = users[key]
        out[key] = [
            SyntheticTrialData(
                profile=SyntheticProfile(**u["profile"]),
                task_context=SyntheticTaskContext(**it["task_context"]),
                follow_up_query="(decoy source)",
                user_id=f"decoy_{key}", session_id=f"decoy_{key}",
            )
            for it in u["interactions"]
        ]
    return out


def pick_dataset_source(trial: dict, replicate: int, sources):
    """A seeded (other user, interaction) decoy source; replicate r of a
    trial uses the r-th user of a seeded order of the OTHER users."""
    own = dataset_user_key(trial["user_id"], sources)
    others = sorted(k for k in sources if k != own)
    key = f"{trial['run_id']}|{trial['trial']}"
    order = random.Random(f"dsusers:{key}").sample(others, len(others))
    user = order[replicate % len(order)]
    inter = random.Random(f"dsinter:{key}|{replicate}").randrange(
        len(sources[user]))
    return user, sources[user][inter]


def rejudge(trials: List[dict], judge, replicates: int,
            out_path: str, sources=None) -> None:
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as fh:
        for trial in trials:
            key = f"{trial['run_id']}|{trial['trial']}"
            personas = random.Random(f"personas:{key}").sample(
                range(len(DECOY_PERSONAS)), replicates)
            for rep, persona_idx in enumerate(personas):
                decoy_user = None
                if sources is not None:
                    decoy_user, src = pick_dataset_source(trial, rep,
                                                          sources)
                    facts = trial["reals"] + decoys_for(
                        trial, rep, persona_idx, source=src)
                else:
                    facts = trial["reals"] + decoys_for(
                        trial, rep, persona_idx)
                random.Random(f"order:{key}|{rep}").shuffle(facts)
                verdicts = judge.evaluate(
                    trial["query"], trial["response"], facts)
                if not verdicts:  # one retry on a failed/malformed call
                    verdicts = judge.evaluate(
                        trial["query"], trial["response"], facts)
                fh.write(json.dumps({
                    "run_id": trial["run_id"], "trial": trial["trial"],
                    "replicate": rep,
                    "decoy_persona": (None if decoy_user else persona_idx),
                    "decoy_user": decoy_user,
                    "user_id": trial["user_id"], "query": trial["query"],
                    "response": trial["response"],
                    "judge_failed": not verdicts,
                    "facts": [{
                        "fact_id": f.fact_id, "text": f.text,
                        "category": f.category,
                        "source_category": f.source_category,
                        "is_decoy": f.is_decoy,
                        **(verdicts.get(f.fact_id) or {}),
                    } for f in facts],
                }, ensure_ascii=False) + "\n")
                fh.flush()
                print(f"  {key} replicate {rep}: "
                      f"{len(verdicts)}/{len(facts)} verdicts", flush=True)


def _rate(num: int, den: int) -> Dict[str, Any]:
    return {"n": den, "k": num, "rate": (num / den) if den else None}


def summarize(rows: List[dict], originals: Dict[tuple, dict],
              sample_n: int = 20, seed: int = 11) -> dict:
    judged = []  # (row, fact) for every fact that got a verdict
    for row in rows:
        for f in row["facts"]:
            if "relevant" in f:
                judged.append((row, f))
    decoys = [(r, f) for r, f in judged if f["is_decoy"]]
    reals = [(r, f) for r, f in judged if not f["is_decoy"]]

    by_cat: Dict[str, List[dict]] = defaultdict(list)
    for _, f in decoys:
        by_cat[f["source_category"]].append(f)
    by_run: Dict[str, List[dict]] = defaultdict(list)
    for r, f in decoys:
        by_run[r["run_id"]].append(f)

    # Test-retest: per real fact, do all replicates agree?
    per_fact: Dict[tuple, List[dict]] = defaultdict(list)
    for r, f in reals:
        per_fact[(r["run_id"], r["trial"], f["fact_id"])].append(f)
    multi = [v for v in per_fact.values() if len(v) > 1]
    rel_unanimous = sum(
        1 for v in multi if len({x["relevant"] for x in v}) == 1)
    miss_unanimous = sum(
        1 for v in multi
        if len({x["relevant"] and not x["reflected"] for x in v}) == 1)

    # Agreement of the per-fact MAJORITY with the original live verdict.
    agree_rel = agree_n = 0
    for key, v in per_fact.items():
        orig = originals.get(key)
        if orig is None:
            continue
        maj = sum(1 for x in v if x["relevant"]) * 2 > len(v)
        agree_n += 1
        agree_rel += int(maj == bool(orig["relevant"]))

    rng = random.Random(seed)
    sample = rng.sample(judged, min(sample_n, len(judged)))
    return {
        "judge_calls": len(rows),
        "judge_calls_failed": sum(1 for r in rows if r.get("judge_failed")),
        "decoy_false_relevance": _rate(
            sum(1 for _, f in decoys if f["relevant"]), len(decoys)),
        "decoy_marked_missing": _rate(
            sum(1 for _, f in decoys
                if f["relevant"] and not f["reflected"]), len(decoys)),
        "decoy_false_relevance_by_fact_type": {
            cat: _rate(sum(1 for f in fs if f["relevant"]), len(fs))
            for cat, fs in sorted(by_cat.items())},
        "decoy_false_relevance_by_run": {
            run: _rate(sum(1 for f in fs if f["relevant"]), len(fs))
            for run, fs in sorted(by_run.items())},
        "distinct_decoy_texts": len({f["text"] for _, f in decoys}),
        "real_marked_relevant": _rate(
            sum(1 for _, f in reals if f["relevant"]), len(reals)),
        "real_marked_missing": _rate(
            sum(1 for _, f in reals
                if f["relevant"] and not f["reflected"]), len(reals)),
        "real_relevant_unanimous_across_replicates": _rate(
            rel_unanimous, len(multi)),
        "real_missing_unanimous_across_replicates": _rate(
            miss_unanimous, len(multi)),
        "real_relevant_majority_agrees_with_original": _rate(
            agree_rel, agree_n),
        "sample": [{
            "run_id": r["run_id"], "trial": r["trial"],
            "replicate": r["replicate"], "query": r["query"],
            "fact": f["text"], "is_decoy": f["is_decoy"],
            "fact_type": f["source_category"],
            "relevant": f["relevant"], "reflected": f["reflected"],
            "reason": f.get("reason", ""),
        } for r, f in sample],
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--audit", action="append", default=[],
                    help="a saved run's missing_fact_audit.jsonl "
                         "(repeatable)")
    ap.add_argument("--episode-dir", default="../AIOS/logs/episodes")
    ap.add_argument("--judge-model", default="gpt-5.4:azure")
    ap.add_argument("--replicates", type=int, default=6,
                    help="judge calls per trial, each with decoys from a "
                         "different pool persona")
    ap.add_argument("--output", required=True)
    ap.add_argument("--summarize-only", action="store_true")
    ap.add_argument("--decoys-from-dataset", default=None,
                    help="draw decoys from OTHER users of this dataset's "
                         "--split instead of the persona pool")
    ap.add_argument("--split", default="dev")
    args = ap.parse_args(argv)
    sources = None
    if args.decoys_from_dataset:
        sources = dataset_decoy_sources(args.decoys_from_dataset,
                                        args.split)
        if args.replicates > len(sources) - 1:
            ap.error(f"--replicates must be <= {len(sources) - 1}")
    elif args.replicates > len(DECOY_PERSONAS):
        ap.error(f"--replicates must be <= {len(DECOY_PERSONAS)}")

    out_path = os.path.join(args.output, AUDIT_NAME)
    trials: List[dict] = []
    for audit in args.audit:
        trials += load_trials(audit, args.episode_dir,
                              dataset_path=args.decoys_from_dataset)

    if not args.summarize_only:
        if not trials:
            ap.error("--audit is required unless --summarize-only")
        from benchmarks.shared_memory.judge import MissingFactJudge
        from benchmarks.shared_memory.run_evaluation import _parse_model_arg
        judge = MissingFactJudge(llms=_parse_model_arg(args.judge_model))
        print(f"Re-judging {len(trials)} trials x {args.replicates} "
              f"replicates with {args.judge_model}")
        rejudge(trials, judge, args.replicates, out_path, sources=sources)

    originals = {(t["run_id"], t["trial"], fid): f
                 for t in trials for fid, f in t["original"].items()}
    summary = summarize(_read_jsonl(out_path), originals)
    with open(os.path.join(args.output, "summary.json"), "w",
              encoding="utf-8") as fh:
        json.dump(summary, fh, indent=2, ensure_ascii=False)
    print(json.dumps({k: v for k, v in summary.items() if k != "sample"},
                     indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
