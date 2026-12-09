"""LongMemEval, split across agents (NeurIPS Subtask 21; AIOS
docs/EXTERNAL_BENCHMARK.md, "Decisions (Subtask 21, step 1)").

An offline converter, with no model call, from LongMemEval's cleaned S
file (pinned by Hub revision and SHA-256) to the harness's own record
type, one record per question:

- **Questions** (decision 3, R1 to R3): of the four types, the sorted
  non-abstention question ids after one ``random.Random(SEED)`` shuffle
  per type, the types in ``TYPES`` order. Scored: all 30
  single-session-preference and the first 60 of each other type.
  Calibration: the next 4, 12 and 24 of single-session-user,
  knowledge-update and multi-session. Extension: the next 30
  multi-session.
- **What a writer stores** (decisions 4, 5): each user turn of the
  question's sessions, cut at its first 300 words; no assistant turn,
  and no user turn with no text (``empty_user_turns``).
- **The split** (decision 6): session j (1-based, the file's order) to
  ``WRITERS[(j - 1) % 3]``; the question at session S + 1.

The derived file is not committed (R4). ``MANIFEST.json`` beside
LongMemEval's licence notice holds the source's revision and SHA-256
and the derived file's SHA-256; ``build`` regenerates the file from
the pinned source and refuses a hash mismatch.

``python -m benchmarks.shared_memory.longmemeval fetch | build |
check``.
"""
import argparse
import hashlib
import json
import random
import re
import sys
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Tuple

DATA_DIR = Path(__file__).resolve().parent / "data" / "longmemeval"
MANIFEST = DATA_DIR / "MANIFEST.json"
SOURCE_DIR = DATA_DIR / "source"
DERIVED = DATA_DIR / "lme_v1.jsonl"

HUB_REPO = "xiaowu0162/longmemeval-cleaned"
REVISION = "98d7416c24c778c2fee6e6f3006e7a073259d48f"
SOURCE_FILE = "longmemeval_s_cleaned.json"
SOURCE_SHA256 = (
    "d6f21ea9d60a0d56f34a05b609c79c88a451d2ae03597821ea3d5a9678c3a442")
SOURCE_URL = (f"https://huggingface.co/datasets/{HUB_REPO}/resolve/"
              f"{REVISION}/{SOURCE_FILE}")

FORMAT = "lme-derived/1"
SEED = 20261120
SSU = "single-session-user"
SSP = "single-session-preference"
KU = "knowledge-update"
MS = "multi-session"
TYPES = (SSU, SSP, KU, MS)
# (role, type, start, stop) over each type's shuffle, in trial order.
ROLES = (
    ("scored", SSU, 0, 60), ("scored", SSP, 0, 30),
    ("scored", KU, 0, 60), ("scored", MS, 0, 60),
    ("calibration", SSU, 60, 64), ("calibration", KU, 60, 72),
    ("calibration", MS, 60, 84),
    ("extension", MS, 84, 114),
)
WRITERS = ("profile_agent", "task_agent", "calendar_agent")
MAX_WORDS = 300
MEMORY_TYPE = "history"

_WORD = re.compile(r"\S+")


class SourceError(RuntimeError):
    """The source or the derived file is not the pinned one."""


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def shuffles(data: List[dict]) -> Dict[str, List[str]]:
    """Each type's sorted non-abstention ids, shuffled by one generator,
    the types in ``TYPES`` order (the spec's rule)."""
    rng = random.Random(SEED)
    out = {}
    for t in TYPES:
        ids = sorted(q["question_id"] for q in data
                     if q["question_type"] == t
                     and not q["question_id"].endswith("_abs"))
        rng.shuffle(ids)
        out[t] = ids
    return out


def select(data: List[dict]) -> List[Tuple[str, str, str]]:
    """(role, type, question id) in trial order."""
    sh = shuffles(data)
    out = []
    for role, t, start, stop in ROLES:
        ids = sh[t][start:stop]
        if len(ids) != stop - start:
            raise SourceError(
                f"{t} has {len(sh[t])} questions; {role} needs "
                f"{start}:{stop}")
        out.extend((role, t, qid) for qid in ids)
    return out


def cut(text: str) -> Tuple[str, bool]:
    """The text up to the end of its 300th word, else unchanged."""
    words = list(_WORD.finditer(text))
    if len(words) <= MAX_WORDS:
        return text, False
    return text[:words[MAX_WORDS - 1].end()], True


def writer_of(session_number: int) -> str:
    return WRITERS[(session_number - 1) % len(WRITERS)]


def event_id(qid: str, session_number: int, turn_index: int) -> str:
    return f"{qid}:s{session_number:03d}:t{turn_index:03d}"


def convert_question(q: dict, role: str) -> dict:
    qid = q["question_id"]
    sessions = []
    evidence_events, evidence_sessions = [], []
    assistant_evidence = 0
    empty = 0
    triples = zip(q["haystack_session_ids"], q["haystack_dates"],
                  q["haystack_sessions"])
    for j, (sid, date, turns) in enumerate(triples, start=1):
        events = []
        for i, turn in enumerate(turns):
            if turn["role"] != "user":
                if turn.get("has_answer"):
                    assistant_evidence += 1
                continue
            if not turn["content"].strip():
                # A user turn with no text (5 in the scored 210): there is
                # nothing to store, and a writer refuses an empty row.
                if turn.get("has_answer"):
                    raise SourceError(f"{qid}: an empty user turn is "
                                      "flagged as evidence")
                empty += 1
                continue
            text, was_cut = cut(turn["content"])
            ev = {"event_id": event_id(qid, j, i), "turn_index": i,
                  "utterance": text, "cut": was_cut,
                  "has_answer": bool(turn.get("has_answer"))}
            if ev["has_answer"]:
                evidence_events.append(ev["event_id"])
                if j not in evidence_sessions:
                    evidence_sessions.append(j)
            events.append(ev)
        sessions.append({"number": j, "session_id": sid, "date": date,
                         "writer": writer_of(j), "events": events})
    return {
        "question_id": qid, "question_type": q["question_type"],
        "role": role, "question": q["question"], "answer": q["answer"],
        "question_date": q["question_date"],
        "answer_session_ids": list(q["answer_session_ids"]),
        "probe_session": len(sessions) + 1,
        "evidence_events": evidence_events,
        "evidence_sessions": evidence_sessions,
        "evidence_writers": sorted({writer_of(j)
                                    for j in evidence_sessions}),
        "assistant_evidence_turns": assistant_evidence,
        "empty_user_turns": empty,
        "sessions": sessions,
    }


def header(source_sha: str) -> dict:
    return {
        "format": FORMAT,
        "derived_from": {"hub_repo": HUB_REPO, "revision": REVISION,
                         "file": SOURCE_FILE, "sha256": source_sha},
        "rule": {"seed": SEED, "types": list(TYPES),
                 "roles": [list(r) for r in ROLES],
                 "writers": list(WRITERS), "max_words": MAX_WORDS,
                 "memory_type": MEMORY_TYPE,
                 "split": "session j -> writers[(j - 1) % 3]",
                 "stored": "user turns only"},
    }


def convert(data: List[dict], source_sha: str) -> List[dict]:
    """The header and one record per selected question, trial order."""
    by_id = {q["question_id"]: q for q in data}
    if len(by_id) != len(data):
        raise SourceError("the source repeats a question id")
    records = [header(source_sha)]
    for role, _t, qid in select(data):
        records.append(convert_question(by_id[qid], role))
    return records


def render(records: List[dict]) -> bytes:
    """Canonical bytes: one JSON object a line, keys sorted."""
    return "".join(json.dumps(r, sort_keys=True, ensure_ascii=False,
                              separators=(",", ":")) + "\n"
                   for r in records).encode("utf-8")


def load_manifest(path: Path = MANIFEST) -> dict:
    return json.loads(path.read_text())


def source_path() -> Path:
    return SOURCE_DIR / SOURCE_FILE


def verify_source(path: Path, expected: str = SOURCE_SHA256) -> str:
    if not path.exists():
        raise SourceError(f"no source file at {path}; run fetch")
    got = sha256_file(path)
    if got != expected:
        raise SourceError(f"source SHA-256 {got} is not {expected}")
    return got


def fetch(dest: Optional[Path] = None) -> Path:
    """Download the pinned source, keeping it only if its hash holds."""
    dest = dest or source_path()
    if dest.exists() and sha256_file(dest) == SOURCE_SHA256:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".part")
    with urllib.request.urlopen(SOURCE_URL, timeout=60) as r, \
            open(tmp, "wb") as f:
        for chunk in iter(lambda: r.read(1 << 20), b""):
            f.write(chunk)
    verify_source(tmp)
    tmp.replace(dest)
    return dest


def build(source: Optional[Path] = None, out: Path = DERIVED,
          manifest: Optional[dict] = None) -> str:
    """Regenerate the derived file from the pinned source; refuse a
    source or a result whose SHA-256 is not the manifest's."""
    manifest = manifest if manifest is not None else load_manifest()
    source = source or source_path()
    src_sha = verify_source(source, manifest["source"]["sha256"])
    data = json.loads(source.read_text())
    blob = render(convert(data, src_sha))
    got = hashlib.sha256(blob).hexdigest()
    want = manifest["derived"]["sha256"]
    if got != want:
        raise SourceError(f"derived SHA-256 {got} is not the "
                          f"manifest's {want}")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(blob)
    return got


def load_derived(path: Path = DERIVED,
                 manifest: Optional[dict] = None
                 ) -> Tuple[dict, List[dict]]:
    """The derived file's header and records, after its hash check."""
    manifest = manifest if manifest is not None else load_manifest()
    got = sha256_file(path)
    if got != manifest["derived"]["sha256"]:
        raise SourceError(f"{path}: SHA-256 {got} is not the manifest's")
    # Split on "\n" only: str.splitlines also breaks on the Unicode
    # line separators that the records keep raw inside strings.
    lines = path.read_bytes().decode("utf-8").rstrip("\n").split("\n")
    return json.loads(lines[0]), [json.loads(x) for x in lines[1:]]


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("command", choices=("fetch", "build", "check",
                                        "digest"))
    ap.add_argument("--source", type=Path, default=None)
    args = ap.parse_args(argv)
    if args.command == "fetch":
        print(fetch(args.source))
    elif args.command == "digest":
        # Prints the derived SHA-256 without the manifest check: used
        # once, to write the manifest.
        src = args.source or source_path()
        sha = verify_source(src)
        blob = render(convert(json.loads(src.read_text()), sha))
        print(hashlib.sha256(blob).hexdigest())
    elif args.command == "build":
        print(build(args.source))
    else:
        load_derived()
        print("ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
