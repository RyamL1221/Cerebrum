"""Compare two runs of the benchmark-v2 driver cell by cell, user by
user, probe by probe (AIOS NeurIPS Subtask 20d).

``bench_v2_analysis.py`` reads one run. This reads two, such as a
functional check before and after a change, and says where they differ
and in what kind of thing:

    python -m benchmarks.shared_memory.bench_v2_compare \\
        results/bench_v2_functional_f20b results/bench_v2_functional_f20d

Every field of every trial is compared unless it is named below as
belonging to the run itself (ids, clocks, timings), so a field this
module has never heard of shows as a difference, not as agreement. A
difference is one of:

- ``structure``: a cell, trial, probe or decision item in one run only;
- ``input``: the users differ (``input_sha256``), so nothing else of
  the pair means anything;
- ``block``: a memory block's text;
- ``rows``: the rows injected into a block (content, order, score);
- ``selection``: another retrieval diagnostic (the counts after each
  stage, the budget);
- ``prompt``: the prompt's token count;
- ``outcome``: a probe's ``passed``;
- ``decision``: a decision item's letter or ``passed``;
- ``state``: anything else of a trial (what the writers stored, the
  sessions' events, the judge-free measures);
- ``settings``: run settings that two comparable runs share (dataset,
  decoding, the kernel's memory settings);
- ``answer``: the answer's text and what is computed from the text
  alone. A local model at temperature 0 does not give byte-identical
  answers to one prompt across runs (the same block and prompt-token
  count, two wordings), so these are counted and listed apart and do
  not make two runs differ; a changed ``passed`` or letter does.

Memory ids are random per run. Each is replaced by the event that
wrote it (``sessions[].events[].memory_ids``) before lists of ids are
compared, as sets.

Standard library only. The exit status is 0 when only answers (and the
expected metadata: commits, library versions, paths, clocks) differ, 1
otherwise. The library versions of each cell (the kernel's, the
harness's, each trial's) are listed, not compared: two runs of
different code record different ones.
"""
import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

HARD = ("structure", "input", "block", "rows", "selection", "prompt",
        "outcome", "decision", "state", "settings")
CLASSES = HARD + ("answer",)

# A run's own: dropped wherever the key occurs.
RUN_KEYS = frozenset({
    # identities that carry the run id or are drawn per run
    "memory_id", "user_id", "provenance_user", "resolved_user_id",
    "run_id",
    # clocks
    "issued_at", "committed_at", "completed_at", "fetch_started_at",
    "started_at", "finished_at", "timestamp",
    # timings
    "latency_seconds", "latency_breakdown",
    # positions in one kernel's barrier, which other cells advanced
    "barrier_seq", "barrier_snapshot",
})
# A trial's own beside those: the library version it ran on.
TRIAL_OWN = ("pipeline_version",)
# The answer's text and what the scorer computes from the text alone
# (probes.score_probe); ``passed`` is not among them.
ANSWER_KEYS = frozenset({
    "observed", "assistant_response", "answer_words", "matched_expected",
    "matched_forbidden", "expected_present", "forbidden_in_answer",
    "stale_present", "transition_marked", "other_values_in_answer",
    "semantic_best", "semantic_only", "semantic_error", "letters",
    "completion_tokens", "total_tokens", "profile_facts_in_answer",
})
# Lists of rows whose order is the order of their random ids.
UNORDERED = frozenset({"retired_rows", "revoked_value_rows",
                       "private_value_rows", "backend_invalidated_rows"})
# Lists aligned by an identity, not by position.
IDENTITIES = ("probe_id", "decision_id", "event_id", "trial_index")
# Metadata two runs are expected to differ in.
METADATA_OWN = (
    re.compile(r"^(git_commit|kernel_git_commit|timestamp|run_id)$"),
    re.compile(r"^(local_models|rejudge)(\.|$)"),
    re.compile(r"(^|\.)(pipeline_version|library_version|history_db_path"
               r"|tombstones_path)$"),
)
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-"
                  r"[0-9a-f]{12}$")
MISSING = "<absent>"


# -- reading -------------------------------------------------------------

def cells(root: Path) -> Dict[str, Path]:
    """A run's results files by cell: the directory below the root
    that holds the file, ``<model>/<phase>/<cond>_<method>`` in the
    driver's layout. A file whose name is not a results file's (a
    synced folder's conflict copy, ``results_x 2.json``) is left
    out."""
    root = Path(root)
    return {str(path.parent.relative_to(root)): path
            for path in sorted(root.rglob("results_*.json"))
            if path.stem.isidentifier()}


def load(path: Path) -> Tuple[dict, List[dict]]:
    """A results file's metadata and its trials (every condition's)."""
    data = json.loads(Path(path).read_text())
    trials = [trial for condition in data.get("conditions") or []
              for trial in condition.get("trials") or []]
    return data.get("experiment_metadata") or {}, trials


# -- normalizing ----------------------------------------------------------

def id_events(trial: dict) -> Dict[str, str]:
    """Each memory id of a trial as the event that wrote it:
    ``<event id>#<n>`` for the event's n-th row."""
    labels: Dict[str, str] = {}
    for session in trial.get("sessions") or []:
        for event in (session or {}).get("events") or []:
            for n, memory_id in enumerate(event.get("memory_ids") or []):
                if isinstance(memory_id, str):
                    labels.setdefault(memory_id,
                                      f"{event.get('event_id')}#{n}")
    return labels


def normalize(value: Any, labels: Dict[str, str], key: str = "") -> Any:
    """``value`` without the run's own fields, each memory id replaced
    by its event, and lists of ids and of id-ordered rows sorted."""
    if isinstance(value, dict):
        return {(labels.get(k, k) if isinstance(k, str) else k):
                normalize(v, labels, k)
                for k, v in value.items()
                if k not in RUN_KEYS and not (
                    isinstance(k, str) and k.endswith("_ms"))}
    if isinstance(value, list):
        items = [normalize(v, labels, key) for v in value]
        if value and all(isinstance(v, str) and (
                v in labels or UUID.match(v)) for v in value):
            return sorted(items)
        if key in UNORDERED:
            return sorted(items, key=lambda v: json.dumps(v, sort_keys=True))
        return items
    if isinstance(value, str):
        if value in labels:
            return labels[value]
        if UUID.match(value):
            return "<a row no event of the trial wrote>"
    return value


# -- comparing ------------------------------------------------------------

def _identity(items: list) -> Optional[str]:
    if items and all(isinstance(item, dict) for item in items):
        for name in IDENTITIES:
            if all(name in item for item in items):
                return name
    return None


def diff(a: Any, b: Any, path: Tuple = ()) -> Iterable[Tuple[Tuple, Any, Any]]:
    """Every place two normalized values differ: ``(path, a, b)``."""
    if isinstance(a, dict) and isinstance(b, dict):
        for key in sorted(set(a) | set(b), key=str):
            yield from diff(a.get(key, MISSING), b.get(key, MISSING),
                            path + (key,))
        return
    if isinstance(a, list) and isinstance(b, list):
        name = _identity(a) if _identity(a) == _identity(b) else None
        if name and a and b:
            by_a = {item[name]: item for item in a}
            by_b = {item[name]: item for item in b}
            for key in sorted(set(by_a) | set(by_b), key=str):
                yield from diff(by_a.get(key, MISSING),
                                by_b.get(key, MISSING),
                                path + (f"{name}={key}",))
            return
        if len(a) != len(b):
            yield path, a, b
            return
        for index, (x, y) in enumerate(zip(a, b)):
            yield from diff(x, y, path + (index,))
        return
    if a != b or type(a) is not type(b) and not (
            isinstance(a, (int, float)) and isinstance(b, (int, float))
            and not isinstance(a, bool) and not isinstance(b, bool)):
        yield path, a, b


def classify(path: Tuple) -> str:
    """The kind of difference at a trial's ``path``."""
    names = [p for p in path if isinstance(p, str)]
    last = names[-1] if names else ""
    probe = any(n.startswith("probe_id=") for n in names)
    decision = any(n.startswith("decision_id=") for n in names)
    if last.startswith(("probe_id=", "decision_id=", "trial_index=")):
        return "structure"
    if last == "input_sha256":
        return "input"
    if last == "block_text":
        return "block"
    if "injected_memories" in names:
        return "rows"
    if last == "prompt_tokens":
        return "prompt"
    if decision and last in ("choice", "passed"):
        return "decision"
    if any(n in ANSWER_KEYS for n in names):
        return "answer"
    if probe and last == "passed":
        return "outcome"
    if "diagnostics" in names or "injection_diagnostics" in names:
        return "selection"
    return "state"


def _short(value: Any, limit: int = 160) -> Any:
    text = value if isinstance(value, str) else json.dumps(value,
                                                           sort_keys=True)
    return text if len(text) <= limit else text[:limit] + "..."


def compare_trials(a: List[dict], b: List[dict]) -> List[dict]:
    """The differences between two cells' trials, each ``{class, path,
    a, b}``; trials are paired by ``trial_index``."""
    found = []
    by_a = {t.get("trial_index"): t for t in a}
    by_b = {t.get("trial_index"): t for t in b}
    for index in sorted(set(by_a) | set(by_b), key=str):
        where = f"trial_index={index}"
        if index not in by_a or index not in by_b:
            found.append({"class": "structure", "path": where,
                          "a": index in by_a, "b": index in by_b})
            continue
        left, right = by_a[index], by_b[index]
        if left.get("input_sha256") != right.get("input_sha256"):
            found.append({"class": "input", "path": f"{where}.input_sha256",
                          "a": left.get("input_sha256"),
                          "b": right.get("input_sha256")})
            continue
        na = normalize(left, id_events(left))
        nb = normalize(right, id_events(right))
        for own in TRIAL_OWN:  # reported by ``versions``
            na.pop(own, None)
            nb.pop(own, None)
        for path, x, y in diff(na, nb):
            found.append({"class": classify(path),
                          "path": ".".join([where, *map(str, path)]),
                          "a": _short(x), "b": _short(y)})
    return found


def compare_metadata(a: dict, b: dict) -> Tuple[List[dict], List[dict]]:
    """``(settings differences, expected differences)`` of two files'
    metadata. The trials' pipeline versions are not here: see
    ``versions``."""
    labels: Dict[str, str] = {}
    na = {k: v for k, v in normalize(a, labels).items()}
    nb = {k: v for k, v in normalize(b, labels).items()}
    # ``normalize`` drops the run's own keys; these two are metadata.
    for name in ("timestamp", "run_id"):
        na[name], nb[name] = a.get(name, MISSING), b.get(name, MISSING)
    settings, expected = [], []
    for path, x, y in diff(na, nb):
        dotted = ".".join(map(str, path))
        entry = {"path": dotted, "a": _short(x), "b": _short(y)}
        own = any(pattern.search(dotted) for pattern in METADATA_OWN)
        (expected if own else settings).append(entry)
    return settings, expected


def versions(metadata: dict, trials: List[dict]) -> Dict[str, Any]:
    """The library versions a cell records: the kernel's, the harness's
    and each trial's."""
    preflight = (metadata.get("run_settings") or {}).get("preflight") or {}
    return {
        "kernel": (metadata.get("config_snapshot") or {}).get(
            "pipeline_version"),
        "preflight": preflight.get("pipeline_version"),
        "harness": preflight.get("library_version"),
        "trials": sorted({str(t.get("pipeline_version")) for t in trials}),
    }


def compare(root_a: Path, root_b: Path) -> Dict[str, Any]:
    """The comparison of two runs' roots."""
    cells_a, cells_b = cells(root_a), cells(root_b)
    report: Dict[str, Any] = {
        "a": str(root_a), "b": str(root_b),
        "only_in_a": sorted(set(cells_a) - set(cells_b)),
        "only_in_b": sorted(set(cells_b) - set(cells_a)),
        "cells": {}, "totals": {name: 0 for name in CLASSES},
    }
    report["totals"]["structure"] += len(report["only_in_a"]) + \
        len(report["only_in_b"])
    for cell in sorted(set(cells_a) & set(cells_b)):
        meta_a, trials_a = load(cells_a[cell])
        meta_b, trials_b = load(cells_b[cell])
        found = compare_trials(trials_a, trials_b)
        settings, expected = compare_metadata(meta_a, meta_b)
        found += [{"class": "settings", **entry} for entry in settings]
        counts = {name: 0 for name in CLASSES}
        for entry in found:
            counts[entry["class"]] += 1
            report["totals"][entry["class"]] += 1
        report["cells"][cell] = {
            "trials": [len(trials_a), len(trials_b)],
            "probes": [sum(len(t.get("probe_results") or [])
                           for t in trials) for trials in (trials_a,
                                                           trials_b)],
            "decisions": [sum(len(t.get("decision_results") or [])
                              for t in trials) for trials in (trials_a,
                                                              trials_b)],
            "counts": counts, "differences": found,
            "expected_metadata": expected,
            "versions": [versions(meta_a, trials_a),
                         versions(meta_b, trials_b)],
        }
    report["hard"] = sum(report["totals"][name] for name in HARD)
    return report


# -- reporting ------------------------------------------------------------

def answer_probes(entries: List[dict]) -> List[str]:
    """The probes and decision items whose answer text differs."""
    seen = []
    for entry in entries:
        if entry["class"] != "answer":
            continue
        parts = entry["path"].split(".")
        item = next((p for p in parts if p.startswith(
            ("probe_id=", "decision_id="))), None)
        label = f"{parts[0]} {item or 'trial'}"
        if entry["path"].endswith((".observed", ".assistant_response")) \
                and label not in seen:
            seen.append(label)
    return seen


def markdown(report: Dict[str, Any], limit: int = 40) -> str:
    lines = [f"# {report['a']} against {report['b']}", ""]
    for side, name in (("only_in_a", "a"), ("only_in_b", "b")):
        for cell in report[side]:
            lines.append(f"- only in {name}: `{cell}`")
    header = ["cell", "trials", "probes", "decisions", *CLASSES]
    lines += ["", "| " + " | ".join(header) + " |",
              "|" + "---|" * len(header)]
    for cell, entry in report["cells"].items():
        row = [f"`{cell}`"] + [
            str(v[0]) if v[0] == v[1] else f"{v[0]} / {v[1]}"
            for v in (entry["trials"], entry["probes"],
                      entry["decisions"])]
        row += [str(entry["counts"][name]) for name in CLASSES]
        lines.append("| " + " | ".join(row) + " |")
    totals = report["totals"]
    lines += ["", "Differences that make the runs differ: "
              f"{report['hard']} ("
              + ", ".join(f"{name} {totals[name]}" for name in HARD) + "). "
              f"Answer-only differences: {totals['answer']}.", ""]
    for cell, entry in report["cells"].items():
        hard = [e for e in entry["differences"] if e["class"] != "answer"]
        answers = answer_probes(entry["differences"])
        if not hard and not answers:
            continue
        lines.append(f"## `{cell}`")
        for e in hard[:limit]:
            lines.append(f"- {e['class']}: `{e['path']}`: "
                         f"{e['a']!r} / {e['b']!r}")
        if len(hard) > limit:
            lines.append(f"- ... and {len(hard) - limit} more")
        if answers:
            lines.append(f"- answers that differ ({len(answers)}): "
                         + ", ".join(answers))
        lines.append("")
    return "\n".join(lines).rstrip("\n") + "\n"


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compare two benchmark-v2 runs probe by probe.")
    parser.add_argument("a", type=Path)
    parser.add_argument("b", type=Path)
    parser.add_argument("--json", type=Path, default=None,
                        help="write the full report here")
    parser.add_argument("--markdown", type=Path, default=None,
                        help="write the table and the lists here")
    args = parser.parse_args(argv)
    for root in (args.a, args.b):
        if not cells(root):
            parser.error(f"no results_*.json under {root}")
    report = compare(args.a, args.b)
    text = markdown(report)
    if args.json:
        args.json.write_text(json.dumps(report, indent=2) + "\n")
    if args.markdown:
        args.markdown.write_text(text)
    print(text)
    return 1 if report["hard"] else 0


if __name__ == "__main__":
    sys.exit(main())
