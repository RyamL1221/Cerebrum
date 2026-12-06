"""Compare two runs of the benchmark-v2 driver cell by cell, user by
user, probe by probe (AIOS NeurIPS Subtask 20d).

``bench_v2_analysis.py`` reads one run. This reads two, such as a
functional check before and after a change, and says where they differ
and in what kind of thing:

    python -m benchmarks.shared_memory.bench_v2_compare \\
        results/bench_v2_functional_f20b results/bench_v2_functional_f20d

Every field of every trial is compared unless it is named below as
belonging to the run itself (the run id, clocks, the seven timings), so
a field this module has never heard of shows as a difference, not as
agreement. Fields that hold a run's own values are not dropped but
replaced by what can be compared: a user id by whether it is the
trial's own user, a barrier position by whether one was taken, and a
memory id by the event that wrote the row (``sessions[].events[]`` and
``sessions[].flood[]`` ``memory_ids``; lists of ids are then compared
as sets). An id no event of the trial wrote is replaced by one
placeholder, so such ids are compared by count only; each cell reports
how many there were.

A difference is one of:

- ``structure``: a cell, trial, probe or decision item in one run only,
  an identity that repeats, or a cell without trials;
- ``input``: the users differ (``input_sha256``), so nothing else of
  the pair means anything;
- ``block``: a memory block's text;
- ``rows``: the rows injected into a block (content, order, score,
  owner, user, the event that wrote it);
- ``selection``: another retrieval diagnostic (the counts after each
  stage, the budget);
- ``prompt``: a prompt's token count (a probe's or decision item's, or
  a trial's total over its calls);
- ``outcome``: a probe's ``passed``;
- ``decision``: a decision item's letter or ``passed``;
- ``state``: anything else of a trial (what the writers stored, the
  sessions' events, the judge-free measures);
- ``settings``: run settings that two comparable runs share (dataset,
  decoding, the kernel's memory settings), and a model digest or Ollama
  version that both runs recorded and that differs;
- ``answer``: an answer whose text differs, and what is computed from
  it (the answer-derived probe fields, the completion's token count).
  A local model at temperature 0 does not give byte-identical answers
  to one prompt from call to call, so these are counted and listed
  apart and do not make two runs differ. A field computed from the
  answer that differs while the answer's text does not is ``state``,
  and a changed ``passed`` or letter is a difference of its own.

Standard library only. The exit status is 0 when only answers and the
expected metadata differ (commits, library versions, store paths,
clocks, ``local_models`` that only one run recorded, ``rejudge``), 1
otherwise. The report prints each cell's library versions (the
kernel's, the harness's, each trial's) and the expected metadata that
differs: two runs of different code record different versions.
"""
import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

HARD = ("structure", "input", "block", "rows", "selection", "prompt",
        "outcome", "decision", "state", "settings")
CLASSES = HARD + ("answer",)

# A run's own: dropped wherever the key occurs.
RUN_KEYS = frozenset({
    "run_id",
    # clocks
    "issued_at", "committed_at", "completed_at", "fetch_started_at",
    "started_at", "finished_at", "timestamp",
    # timings (each by name: a setting such as ``timeout_ms`` is compared)
    "latency_seconds", "latency_breakdown", "barrier_wait_ms", "search_ms",
    "select_ms", "format_ms", "schedule_wait_ms", "kernel_overhead_ms",
    "llm_ms",
})
# User ids carry the run id: replaced by whether they are the trial's.
USER_KEYS = frozenset({"user_id", "provenance_user", "resolved_user_id"})
OWN_USER, OTHER_USER = "<the trial's user>", "<another user>"
# Positions in one kernel's barrier, which other cells advanced.
POSITION_KEYS = frozenset({"barrier_seq", "barrier_snapshot"})
TAKEN = "<taken>"
# A trial's own beside those: the library version it ran on (reported
# by ``versions``).
TRIAL_OWN = ("pipeline_version",)
# What the scorer computes from an answer's text (probes.score_probe,
# history.score_decisions, the judge-free answer measure). ``passed``
# and the decision's ``choice`` are not among them.
ANSWER_KEYS = frozenset({
    "observed", "assistant_response", "answer_words", "matched_expected",
    "matched_forbidden", "expected_present", "forbidden_in_answer",
    "stale_present", "transition_marked", "other_values_in_answer",
    "semantic_best", "semantic_only", "letters", "profile_facts_in_answer",
})
# A completion's size: an answer's only directly under ``token_usage``.
TOKEN_ANSWER_KEYS = frozenset({"completion_tokens", "total_tokens"})
# Lists of rows whose order is the order of their random ids.
UNORDERED = frozenset({"retired_rows", "revoked_value_rows",
                       "private_value_rows", "backend_invalidated_rows"})
# Lists aligned by an identity, not by position.
IDENTITIES = ("probe_id", "decision_id", "event_id", "trial_index")
ITEMS = ("probe_id=", "decision_id=")
# Metadata two runs are expected to differ in.
METADATA_OWN = (
    re.compile(r"^(git_commit|kernel_git_commit|timestamp|run_id)$"),
    re.compile(r"^(local_models|rejudge)(\.|$)"),
    re.compile(r"(^|\.)(pipeline_version|library_version|history_db_path"
               r"|tombstones_path)$"),
)
# ... unless both runs recorded the local model server and it differs.
SERVER = re.compile(r"^local_models\.(ollama_version|models\..*\.digest)$")
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-"
                  r"[0-9a-f]{12}$")
STRAY = "<a row no event of the trial wrote>"
MISSING = "<absent>"
REPEATED = "<repeated "


# -- reading -------------------------------------------------------------

def cells(root: Path) -> Dict[str, Path]:
    """A run's results files by cell: the directory below the root that
    holds the file (``<model>/<phase>/<cond>_<method>`` in the driver's
    layout), or the file's own path when its directory holds several. A
    file whose name is not a results file's (a synced folder's conflict
    copy, ``results_x 2.json``) is left out."""
    root = Path(root)
    files = [path for path in sorted(root.rglob("results_*.json"))
             if path.stem.isidentifier()]
    per_dir = Counter(path.parent for path in files)
    return {str((path.parent if per_dir[path.parent] == 1 else path)
                .relative_to(root)): path for path in files}


def load(path: Path) -> Tuple[dict, List[Tuple[Any, dict]]]:
    """A results file's metadata and its trials, each with the name of
    the condition it is in."""
    data = json.loads(Path(path).read_text())
    trials = [(condition.get("condition"), trial)
              for condition in data.get("conditions") or []
              for trial in condition.get("trials") or []]
    return data.get("experiment_metadata") or {}, trials


# -- normalizing ----------------------------------------------------------

def id_events(trial: dict) -> Dict[str, str]:
    """Each memory id of a trial as the event that wrote it:
    ``<event id>#<n>`` for an event's n-th row, ``flood:s<session>:
    k<k>#<n>`` for a flood write's."""
    labels: Dict[str, str] = {}
    for session in trial.get("sessions") or []:
        session = session or {}
        for event in session.get("events") or []:
            for n, memory_id in enumerate(event.get("memory_ids") or []):
                if isinstance(memory_id, str):
                    labels.setdefault(memory_id,
                                      f"{event.get('event_id')}#{n}")
        for flood in session.get("flood") or []:
            for n, memory_id in enumerate(flood.get("memory_ids") or []):
                if isinstance(memory_id, str):
                    labels.setdefault(
                        memory_id, f"flood:s{session.get('session')}:"
                        f"k{flood.get('k')}#{n}")
    return labels


def normalize(value: Any, labels: Dict[str, str], own_user: Any = None,
              key: str = "", stray: Optional[List[str]] = None) -> Any:
    """``value`` without the run's own fields, user ids and barrier
    positions replaced by what can be compared, each memory id replaced
    by its event, and lists of ids and of id-ordered rows sorted. Each
    id no event wrote is appended to ``stray``."""
    if stray is None:
        stray = []
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if k in RUN_KEYS:
                continue
            if k in USER_KEYS and isinstance(v, str):
                out[k] = OWN_USER if v == own_user else OTHER_USER
            elif k in POSITION_KEYS:
                out[k] = None if v is None else TAKEN
            else:
                name = labels.get(k, k) if isinstance(k, str) else k
                out[name] = normalize(v, labels, own_user, k, stray)
        return out
    if isinstance(value, list):
        items = [normalize(v, labels, own_user, key, stray) for v in value]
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
            stray.append(value)
            return STRAY
    return value


# -- comparing ------------------------------------------------------------

def _identity(items: list) -> Optional[str]:
    if items and all(isinstance(item, dict) for item in items):
        for name in IDENTITIES:
            if all(name in item for item in items):
                return name
    return None


def diff(a: Any, b: Any, path: Tuple = ()) -> Iterable[Tuple[Tuple, Any, Any]]:
    """Every place two normalized values differ: ``(path, a, b)``. A
    list of identified items absent from one side is that difference,
    and each of its items is one too."""
    for x, y in ((a, b), (b, a)):
        if x == MISSING and isinstance(y, list) and _identity(y):
            yield path, a, b
            yield from diff([] if a == MISSING else a,
                            [] if b == MISSING else b, path)
            return
    if isinstance(a, dict) and isinstance(b, dict):
        for key in sorted(set(a) | set(b), key=str):
            yield from diff(a.get(key, MISSING), b.get(key, MISSING),
                            path + (key,))
        return
    if isinstance(a, list) and isinstance(b, list):
        ia, ib = _identity(a), _identity(b)
        name = ia if ia == ib else (ia if not b else ib if not a else None)
        if name:
            by_a = {item[name]: item for item in a}
            by_b = {item[name]: item for item in b}
            if len(by_a) != len(a) or len(by_b) != len(b):
                yield (path + (f"{REPEATED}{name}>",),
                       f"{len(a)} items, {len(by_a)} {name}s",
                       f"{len(b)} items, {len(by_b)} {name}s")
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


def classify(path: Tuple, answered: Iterable[str] = (),
             trial_answered: bool = False,
             response_differs: bool = False) -> str:
    """The kind of difference at a trial's ``path``. ``answered``: the
    items (``probe_id=..``, ``decision_id=..``) whose answer text
    differs; ``trial_answered``: whether any answer of the trial does
    (for the trial's token totals over all its calls);
    ``response_differs``: whether the trial's own answer does (the
    integration answer, from which ``assistant_response`` and the
    judge-free answer measures are computed)."""
    names = [p for p in path if isinstance(p, str)]
    last = names[-1] if names else ""
    item = next((n for n in names if n.startswith(ITEMS)), None)
    if any(n.startswith(REPEATED) for n in names) or \
            last.startswith(ITEMS + ("trial_index=",)):
        return "structure"
    if last == "input_sha256":
        return "input"
    if last == "block_text":
        return "block"
    if "injected_memories" in names:
        return "rows"
    if last == "prompt_tokens":
        return "prompt"
    if item and item.startswith("decision_id=") and \
            last in ("choice", "passed"):
        return "decision"
    from_answer = any(n in ANSWER_KEYS for n in names) or (
        last in TOKEN_ANSWER_KEYS and len(names) > 1
        and names[-2] == "token_usage")
    if from_answer:
        if item:
            answered_here = item in set(answered)
        elif "token_usage" in names:
            answered_here = trial_answered
        else:
            answered_here = response_differs
        return "answer" if answered_here else "state"
    if item and last == "passed":
        return "outcome"
    if "diagnostics" in names or "injection_diagnostics" in names:
        return "selection"
    return "state"


def _short(value: Any, limit: int = 160) -> Any:
    text = value if isinstance(value, str) else json.dumps(value,
                                                           sort_keys=True)
    return text if len(text) <= limit else text[:limit] + "..."


def _answers(trial: dict) -> Dict[str, Any]:
    """A trial's answers by item, and its own ``assistant_response``."""
    found = {"trial": trial.get("assistant_response")}
    for field, name in (("probe_results", "probe_id"),
                        ("decision_results", "decision_id")):
        for item in trial.get(field) or []:
            if isinstance(item, dict) and name in item:
                found[f"{name}={item[name]}"] = item.get("observed")
    return found


def compare_trials(a: List[Tuple[Any, dict]], b: List[Tuple[Any, dict]]
                   ) -> Tuple[List[dict], List[str], List[int]]:
    """The differences between two cells' trials, each ``{class, path,
    a, b}``; the answers that differ (``<trial> <item>``; a trial's own
    answer only when none of its integration probes is listed, as it is
    that probe's text); and how many ids no event wrote, per side.
    Trials are paired by condition and ``trial_index``."""
    found, answers, strays = [], [], [0, 0]
    conditions = {c for c, _ in a} | {c for c, _ in b}

    def where(condition, index):
        prefix = f"condition={condition}." if len(conditions) > 1 else ""
        return f"{prefix}trial_index={index}"

    def keyed(trials, side):
        out = {}
        for condition, trial in trials:
            key = (condition, trial.get("trial_index"))
            if key in out:
                found.append({"class": "structure",
                              "path": f"{where(*key)}.{REPEATED}trial>",
                              "a": side == "a", "b": side == "b"})
            out.setdefault(key, trial)
        return out

    by_a, by_b = keyed(a, "a"), keyed(b, "b")
    for key in sorted(set(by_a) | set(by_b), key=str):
        prefix = where(*key)
        if key not in by_a or key not in by_b:
            found.append({"class": "structure", "path": prefix,
                          "a": key in by_a, "b": key in by_b})
            continue
        left, right = by_a[key], by_b[key]
        if left.get("input_sha256") != right.get("input_sha256"):
            found.append({"class": "input", "path": f"{prefix}.input_sha256",
                          "a": left.get("input_sha256"),
                          "b": right.get("input_sha256")})
            continue
        ans_a, ans_b = _answers(left), _answers(right)
        answered = {item for item in set(ans_a) & set(ans_b)
                    if item != "trial" and ans_a[item] != ans_b[item]}
        trial_answered = bool(answered) or ans_a["trial"] != ans_b["trial"]
        integration = [i for i in answered if i.endswith("-integration")]
        answers += [f"{prefix} {item}" for item in sorted(answered)]
        if ans_a["trial"] != ans_b["trial"] and not integration:
            answers.append(f"{prefix} trial")
        stray_a, stray_b = [], []
        na = normalize(left, id_events(left), left.get("user_id"),
                       stray=stray_a)
        nb = normalize(right, id_events(right), right.get("user_id"),
                       stray=stray_b)
        strays[0] += len(stray_a)
        strays[1] += len(stray_b)
        for own in TRIAL_OWN:  # reported by ``versions``
            na.pop(own, None)
            nb.pop(own, None)
        for path, x, y in diff(na, nb):
            found.append({"class": classify(path, answered, trial_answered,
                                            ans_a["trial"] != ans_b["trial"]),
                          "path": ".".join([prefix, *map(str, path)]),
                          "a": _short(x), "b": _short(y)})
    return found, answers, strays


def compare_metadata(a: dict, b: dict) -> Tuple[List[dict], List[dict]]:
    """``(settings differences, expected differences)`` of two files'
    metadata. The trials' pipeline versions are not here: see
    ``versions``."""
    na, nb = normalize(a, {}), normalize(b, {})
    # ``normalize`` drops the run's own keys; these two are metadata.
    for name in ("timestamp", "run_id"):
        na[name], nb[name] = a.get(name, MISSING), b.get(name, MISSING)
    settings, expected = [], []
    for path, x, y in diff(na, nb):
        dotted = ".".join(map(str, path))
        entry = {"path": dotted, "a": _short(x), "b": _short(y)}
        recorded = all(v not in (MISSING, None) for v in (x, y))
        if SERVER.match(dotted) and recorded:
            settings.append(entry)
        elif any(pattern.search(dotted) for pattern in METADATA_OWN):
            expected.append(entry)
        else:
            settings.append(entry)
    return settings, expected


def versions(metadata: dict, trials: List[Tuple[Any, dict]]
             ) -> Dict[str, Any]:
    """The library versions a cell records: the kernel's, the harness's
    and each trial's."""
    preflight = (metadata.get("run_settings") or {}).get("preflight") or {}
    return {
        "kernel": (metadata.get("config_snapshot") or {}).get(
            "pipeline_version"),
        "preflight": preflight.get("pipeline_version"),
        "harness": preflight.get("library_version"),
        "trials": sorted({str(t.get("pipeline_version"))
                          for _, t in trials}),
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
        found, answers, strays = compare_trials(trials_a, trials_b)
        if not trials_a or not trials_b:
            found.append({"class": "structure", "path": "<no trials>",
                          "a": len(trials_a), "b": len(trials_b)})
        settings, expected = compare_metadata(meta_a, meta_b)
        found += [{"class": "settings", **entry} for entry in settings]
        counts = {name: 0 for name in CLASSES}
        for entry in found:
            counts[entry["class"]] += 1
            report["totals"][entry["class"]] += 1
        report["cells"][cell] = {
            "trials": [len(trials_a), len(trials_b)],
            "probes": [sum(len(t.get("probe_results") or [])
                           for _, t in trials) for trials in (trials_a,
                                                              trials_b)],
            "decisions": [sum(len(t.get("decision_results") or [])
                              for _, t in trials) for trials in (trials_a,
                                                                 trials_b)],
            "counts": counts, "differences": found, "answers": answers,
            "unlabelled_ids": strays,
            "expected_metadata": expected,
            "versions": [versions(meta_a, trials_a),
                         versions(meta_b, trials_b)],
        }
    report["hard"] = sum(report["totals"][name] for name in HARD)
    return report


# -- reporting ------------------------------------------------------------

def _versions_text(v: Dict[str, Any]) -> str:
    return (f"kernel {v['kernel']}, harness {v['harness']}, trials "
            f"{', '.join(v['trials']) or 'none'}")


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
    answered = sum(len(e["answers"]) for e in report["cells"].values())
    lines += ["", "Differences that make the runs differ: "
              f"{report['hard']} ("
              + ", ".join(f"{name} {totals[name]}" for name in HARD) + "). "
              f"Answers whose text differs: {answered} "
              f"({totals['answer']} answer-derived fields).", ""]
    # What the runs are expected to differ in, printed, not counted.
    groups: Dict[str, List[str]] = {}
    for cell, entry in report["cells"].items():
        groups.setdefault(json.dumps(entry["versions"]), []).append(cell)
    paths = Counter(e["path"] for entry in report["cells"].values()
                    for e in entry["expected_metadata"])
    lines += ["## Versions and expected metadata", ""]
    for key, members in groups.items():
        va, vb = json.loads(key)
        lines.append(f"- {len(members)} cell(s): a {_versions_text(va)}; "
                     f"b {_versions_text(vb)}")
    if paths:
        lines.append("- metadata that differs as expected: " + ", ".join(
            f"`{path}` ({n})" for path, n in sorted(paths.items())))
    for cell, entry in report["cells"].items():
        x, y = entry["unlabelled_ids"]
        if x or y:
            lines.append(f"- `{cell}`: ids no event wrote, compared by "
                         f"count only: {x} / {y}")
    lines.append("")
    for cell, entry in report["cells"].items():
        hard = [e for e in entry["differences"] if e["class"] != "answer"]
        if not hard and not entry["answers"]:
            continue
        lines.append(f"## `{cell}`")
        for e in hard[:limit]:
            lines.append(f"- {e['class']}: `{e['path']}`: "
                         f"{e['a']!r} / {e['b']!r}")
        if len(hard) > limit:
            lines.append(f"- ... and {len(hard) - limit} more")
        if entry["answers"]:
            lines.append(f"- answers that differ ({len(entry['answers'])}): "
                         + ", ".join(entry["answers"]))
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
