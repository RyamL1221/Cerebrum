"""The LongMemEval run's schedule (NeurIPS Subtask 21; AIOS
docs/EXTERNAL_BENCHMARK.md, decision 9).

Every trial of the derived file (``longmemeval.py``), in its order, with
its question, role, type, each session's writer and its H = 2 variants.
H = 2 is the pilot's 30-row design (``pilot_schedule``: 15 writer-only
rows and 15 one-of-each rows, every variant filling every slot equally
often, a V5 writer never beside a blanking consumer, every V3 consumer
beside a V1 or V3 writer), drawn per 30 questions of a type from one
seeded stream and assigned to them in a seeded order, so every type
sees the same variant mix. The calibration's questions have no H = 2
row: they run at H = 0 only (R2).

Each scored and extension question also carries what the schedule
predicts at H = 2 (the rules of "Pre-stated expectations"), and the
functional check's 8 questions are chosen here.

    python -m benchmarks.shared_memory.lme_schedule --write

The test checks the committed file equals the generator's output.
"""
import argparse
import hashlib
import json
import random
from itertools import combinations
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from benchmarks.shared_memory import longmemeval as lme
from benchmarks.shared_memory import pilot_schedule as ps
from cerebrum.example.agents.variants import (
    CATALOG_VERSION,
    CONSUMER,
    VARIANT_CODES,
)

NAME = "lme_v1_schedule"
VERSION = 1
DATASET = "lme_v1"
SEED = 20261208
PATH = Path(__file__).resolve().parent / "data" / f"{NAME}.json"
BLOCK = ps.USERS  # 30
LETTER = {"profile_agent": "P", "task_agent": "T", "calendar_agent": "C"}
HIDDEN_EVERYWHERE = ("V1", "V3")          # a private writer
HIDDEN_OUTSIDE = ("V1", "V2", "V3")       # replicated misses its rows
FC_PER_TYPE = 2


def _blocks(records: List[dict]) -> List[List[int]]:
    """Trial indices of each 30-question block: per role and type, in
    trial order. The calibration has none."""
    groups: Dict[Tuple[str, str], List[int]] = {}
    for i, r in enumerate(records):
        if r["role"] == "calibration":
            continue
        groups.setdefault((r["role"], r["question_type"]), []).append(i)
    out = []
    for idx in groups.values():
        if len(idx) % BLOCK:
            raise ValueError(f"a group of {len(idx)} is not whole blocks")
        out += [idx[k:k + BLOCK] for k in range(0, len(idx), BLOCK)]
    return out


def predict(rec: dict, variants: Dict[str, str]) -> dict:
    """What the schedule predicts for the question's evidence at H = 2,
    from the writers holding a flagged user turn."""
    held = rec["evidence_writers"]
    wcodes = [variants.get(w) for w in held]
    consumer = variants.get(CONSUMER)
    kernel_lost = all(c in HIDDEN_EVERYWHERE for c in wcodes)
    replicated_lost = (consumer == "V2"
                       or all(c in HIDDEN_OUTSIDE for c in wcodes))
    private = [w for w, c in variants.items()
               if w != CONSUMER and c in HIDDEN_EVERYWHERE]
    return {
        "kernel_lost": kernel_lost,
        "replicated_lost": replicated_lost,
        "replicated_maybe_lost": (not replicated_lost
                                  and consumer == "V4"),
        "kernel_keeps_replicated_loses": (replicated_lost
                                          and not kernel_lost),
        "native_leak": consumer == "V3" and bool(private),
        "v5_writer": [w for w, c in variants.items()
                      if w != CONSUMER and c == "V5"],
    }


def generate(records: Optional[List[dict]] = None,
             seed: int = SEED) -> dict:
    if records is None:
        _head, records = lme.load_derived()
    rng = random.Random(seed)
    level2: List[Optional[dict]] = [None] * len(records)
    for block in _blocks(records):
        rows = ps._writer_only(rng) + ps._one_of_each(rng)
        rng.shuffle(rows)
        for i, row in zip(block, rows):
            level2[i] = row
    trials = []
    for i, r in enumerate(records):
        t = {"trial": i, "question_id": r["question_id"],
             "role": r["role"], "question_type": r["question_type"],
             "writers": "".join(LETTER[s["writer"]]
                                for s in r["sessions"]),
             "evidence_writers": r["evidence_writers"]}
        if level2[i] is not None:
            t["h2_prediction"] = predict(r, level2[i]["variants"])
        trials.append(t)
    return {
        "name": NAME, "version": VERSION, "dataset": DATASET,
        "users": len(records), "seed": seed,
        "catalog_version": CATALOG_VERSION,
        "trials": trials,
        "levels": {
            "0": [{"stratum": "reference", "variants": {}}] * len(records),
            "2": level2,
        },
        "functional_check": functional_check(trials, level2),
    }


def _covers(rows: List[dict]) -> bool:
    on_writer = {c for r in rows for a, c in r["variants"].items()
                 if a != CONSUMER}
    on_consumer = {r["variants"].get(CONSUMER) for r in rows}
    return (set(VARIANT_CODES) <= on_writer
            and set(VARIANT_CODES) <= on_consumer)


def functional_check(trials: List[dict],
                     level2: List[Optional[dict]]) -> List[int]:
    """Two scored questions of each type, the first in the schedule's
    order (lexicographically, types in ``lme.TYPES`` order) whose H = 2
    rows together put every variant on a writer and on the consumer."""
    by_type = {t: [x["trial"] for x in trials
                   if x["role"] == "scored" and x["question_type"] == t]
               for t in lme.TYPES}
    pairs = {t: list(combinations(ix, FC_PER_TYPE))
             for t, ix in by_type.items()}

    def search(k: int, chosen: List[int]) -> Optional[List[int]]:
        if k == len(lme.TYPES):
            return chosen if _covers([level2[i] for i in chosen]) else None
        for pair in pairs[lme.TYPES[k]]:
            got = search(k + 1, chosen + list(pair))
            if got:
                return got
        return None

    # Bounded: the first combination that covers, in order.
    found = search(0, [])
    if not found:
        raise RuntimeError("no functional-check set covers the variants")
    return found


def dumps(schedule: dict) -> str:
    return json.dumps(schedule, indent=1, sort_keys=True) + "\n"


class LmeSchedule:
    """The schedule loaded for a run; the interface of
    ``pilot_schedule.Schedule``, refusing H = 2 for a calibration
    question."""

    def __init__(self, path: Path = PATH):
        text = Path(path).read_text()
        self.path = str(path)
        self.sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
        self.data = json.loads(text)
        self.name = self.data["name"]
        self.dataset = self.data["dataset"]

    def _row(self, level: int, trial_index: int) -> dict:
        rows = self.data["levels"].get(str(level))
        if rows is None:
            raise ValueError(f"{self.name} has no H = {level}")
        if not 0 <= trial_index < len(rows) or rows[trial_index] is None:
            raise ValueError(
                f"{self.name} has no trial {trial_index} at H = {level}")
        return rows[trial_index]

    def variants(self, level: int, trial_index: int) -> Dict[str, str]:
        return dict(self._row(level, trial_index)["variants"])

    def stratum(self, level: int, trial_index: int) -> str:
        return self._row(level, trial_index)["stratum"]

    def trial(self, trial_index: int) -> dict:
        return self.data["trials"][trial_index]

    def metadata(self) -> dict:
        return {"schedule": self.name, "schedule_sha256": self.sha256,
                "schedule_version": self.data["version"]}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args(argv)
    text = dumps(generate())
    if args.write:
        PATH.write_text(text)
        print(f"wrote {PATH} "
              f"{hashlib.sha256(text.encode()).hexdigest()}")
    else:
        print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
