"""The LongMemEval cells (NeurIPS Subtask 21; AIOS
docs/EXTERNAL_BENCHMARK.md, "Decisions (Subtask 21, step 1)").

The outside path of decision 20: the derived records
(``longmemeval.py``) through the v2 loci (``history.KernelLocus``,
``history.AgentManagedLocus``) and variants (``pipeline.VariantRunner``)
with values and checks of its own:

- a pre-flight for decision 8's settings (k 10, a 2,000-token budget,
  threshold 0.0, the compact block, ages in sessions, supersession off,
  the full kernel; for the kernel cells injection on and extraction
  off);
- each session's user turns as ``add`` events, one key per event, of
  memory type ``history``, run by the session's writer (or by
  ``profile_agent`` in the single-writer cell) in a kernel session of
  its own; no listing after each session, one after the history and
  one after the question (the consumer stores nothing);
- the question at session S + 1, asked of a fresh consumer;
- per question, the judge-free measures of the pre-registration: the
  block, whether any flagged turn reached it, LongMemEval's recall by
  session and by turn, the leak counts, the cap and budget bounds, the
  stored rows' checks and digest (for the H = 0 trace).

One cell a process:

    python -m benchmarks.shared_memory.lme_run --cell kernel --h 0 \\
        --role scored --output results/lme_v1/h0_kernel --run-id ...
"""
import argparse
import hashlib
import json
import logging
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import requests

from benchmarks.shared_memory import history
from benchmarks.shared_memory import local_models
from benchmarks.shared_memory import longmemeval as lme
from benchmarks.shared_memory import lme_schedule
from benchmarks.shared_memory.models import (
    _harness_commit,
    _kernel_commit,
)
from benchmarks.shared_memory.pipeline import (
    MethodPipeline,
    VariantRunner,
)
from benchmarks.shared_memory.run_evaluation import (
    DEFAULT_SEED,
    DEFAULT_TEMPERATURE,
    _parse_model_arg,
    harness_library_version,
    with_decoding,
)
from cerebrum.example.agents.shared_memory_utils import MEMORY_TYPE_HISTORY

logger = logging.getLogger(__name__)

CELLS = ("kernel", "replicated", "native", "no_memory", "single_writer")
METHOD = {"kernel": "kernel_shared", "no_memory": "kernel_shared",
          "single_writer": "kernel_shared",
          "replicated": "replicated_inhouse", "native": "native_inhouse"}
CONSUMER = history.CONSUMER
SINGLE_WRITER = "profile_agent"
# Decision 8: v1's settings, supersession off.
SETTINGS = {"max_injected_memories": 10, "max_memory_tokens": 2000,
            "relevance_threshold": 0.0, "block_format": "compact",
            "block_recency": True, "block_recency_unit": "session",
            "supersession": "off"}
BARRIER_TIMEOUT_MS = 60_000
NUM_CTX = 16384
FORMAT = "lme-results/1"


class PreflightError(SystemExit):
    pass


# -- the pre-flight ----------------------------------------------------------

def check_settings(body: dict, cell: str) -> List[str]:
    """What in the kernel's ``/memory/config`` reply is not decision
    8's, for ``cell``."""
    pipeline = body.get("pipeline") or {}
    problems = [f"{key} is {pipeline.get(key)!r}, not {want!r}"
                for key, want in SETTINGS.items()
                if pipeline.get(key) != want]
    if body.get("provider") != "in-house":
        problems.append(f"provider is {body.get('provider')!r}, "
                        "not 'in-house'")
    ablate = pipeline.get("ablate") or {}
    full = {"barrier": "on", "identity": "session", "visibility": "on",
            "supersession": "on", "quota": "on", "budget": "on",
            "forget_scope": "user", "block_format": "compact",
            "block_order": "type", "threshold": None,
            "consumer_config": "kernel"}
    for key, want in full.items():
        if key in ablate and ablate[key] != want:
            problems.append(f"ablate.{key} is {ablate[key]!r}, the full "
                            f"kernel's is {want!r}")
    if (pipeline.get("write_quota") or {}).get("enabled"):
        problems.append("write_quota is on")
    if METHOD[cell] == "kernel_shared":
        timeout = (pipeline.get("write_barrier") or {}).get("timeout_ms")
        if not isinstance(timeout, (int, float)) or \
                timeout < BARRIER_TIMEOUT_MS:
            problems.append(f"write_barrier.timeout_ms is {timeout!r}")
        if not body.get("auto_inject") or body.get("auto_extract"):
            problems.append("a kernel cell needs auto_inject on and "
                            "auto_extract off")
    if cell in ("kernel", "replicated", "single_writer") and \
            body.get("pipeline_version") != harness_library_version():
        problems.append("the kernel's memory library is not the one this "
                        "harness imports")
    return problems


def preflight(kernel_url: str, cell: str) -> dict:
    response = requests.get(f"{kernel_url}/memory/config", timeout=10)
    response.raise_for_status()
    body = response.json()
    problems = check_settings(body, cell)
    if problems:
        raise PreflightError("LongMemEval pre-flight: "
                             + "; ".join(problems))
    return body


def check_commits(require_tag: Optional[str]) -> Dict[str, str]:
    """Both repos' commits, refused when dirty; with ``require_tag``,
    refused unless both are at that tag (the frozen code)."""
    harness, kernel = _harness_commit(), _kernel_commit()
    for name, commit in (("Cerebrum", harness), ("AIOS", kernel)):
        if not commit or commit.endswith("-dirty"):
            raise PreflightError(f"{name} is {commit!r}: a run needs a "
                                 "clean, readable checkout")
    if require_tag:
        import subprocess
        for name, commit, repo in (
                ("Cerebrum", harness, Path(__file__).resolve().parents[2]),
                ("AIOS", kernel, None)):
            if repo is None:
                from cerebrum.utils import aios_checkout
                repo = aios_checkout.aios_root()
            done = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "--verify", "-q",
                 f"refs/tags/{require_tag}^{{commit}}"],
                capture_output=True, text=True)
            if done.returncode not in (0, 1):
                # git failing is no answer about the tag (Subtask 23c).
                raise PreflightError(
                    f"{name}: git could not read the tag {require_tag} "
                    f"(exit {done.returncode}): "
                    f"{done.stderr.strip()[-300:]}")
            tagged = done.stdout.strip() if done.returncode == 0 else ""
            if tagged != commit:
                raise PreflightError(f"{name} is at {commit}, not at "
                                     f"{require_tag} ({tagged or 'absent'})")
    return {"harness": harness, "kernel": kernel}


# -- one question ------------------------------------------------------------

def events_of(session: dict) -> List[dict]:
    """A session's user turns as v2 ``add`` events: one key per event
    (its id), memory type ``history`` (decisions 7, 10)."""
    return [{"type": "add", "event_id": e["event_id"],
             "fact_key": e["event_id"], "utterance": e["utterance"],
             "memory_type": MEMORY_TYPE_HISTORY}
            for e in session["events"]]


def payload(number: int, events: List[dict]) -> str:
    return json.dumps({"v2_session": {"session": number,
                                      "events": events}})


def run_question(rec: dict, uid: str, locus, runner, *,
                 control: Optional[str] = None,
                 writer_override: Optional[str] = None) -> dict:
    """One question through ``locus``: its history, a listing, the
    question, a listing. Any failure stops it and is recorded."""
    out: Dict[str, Any] = {"failure": None, "writes": {}, "write_errors": 0,
                           "sessions_run": 0}
    ids = {name: {uid} for name in history.WRITERS + (CONSUMER,)}
    written: list = []
    locus.start_user(uid, control)
    try:
        with locus.capture(written):
            if control != "no_memory":
                for s in rec["sessions"]:
                    events = events_of(s)
                    if not events:
                        continue
                    name = writer_override or s["writer"]
                    with history._scope(locus, uid):
                        result = runner.run(name, locus.writer(name),
                                            payload(s["number"], events))
                    if result.get("user_id"):
                        ids[name].add(result["user_id"])
                    out["writes"][name] = out["writes"].get(name, 0) + \
                        sum(1 for e in result.get("events") or []
                            if not e.get("error"))
                    out["sessions_run"] += 1
                    if result.get("writer_failed"):
                        raise history.LocusFailure(
                            f"writer_failed: {name} session "
                            f"{s['number']}: {result.get('error')}")
            before = history._listing(locus, "history", ids)
            agent = locus.consumer(uid, rec["question_id"])
            agent.session = rec["probe_session"]
            started = time.time()
            with history._scope(locus, uid):
                result = runner.run(CONSUMER, agent, rec["question"])
            out["latency_seconds"] = time.time() - started
            # The ids the consumer read under (a V2 variant rewrites it).
            ids[CONSUMER].update(runner.user_ids)
            out["answer"] = (result or {}).get("result")
            out["diagnostics"] = (result or {}).get("injection_diagnostics")
            out["token_usage"] = (result or {}).get("token_usage")
            out["decoding"] = (result or {}).get("decoding")
            error = history._answer_error(result)
            diag = out["diagnostics"] or {}
            if error is None and diag.get("injected_count") and \
                    diag.get("session") != rec["probe_session"]:
                error = (f"block ages count from session "
                         f"{diag.get('session')!r}, not "
                         f"{rec['probe_session']}")
            if error:
                raise history.LocusFailure(error)
            after = history._listing(locus, "probes", ids)
            stored = history._probe_writes(before, after)
            if stored:
                raise history.LocusFailure(f"probe_writes: {stored}")
            out["stored"] = stored_rows(before, rec)
    except history.LocusFailure as failure:
        out["failure"] = str(failure)
    except Exception as error:  # every failure fails the question
        logger.warning("question %s failed", rec["question_id"],
                       exc_info=True)
        out["failure"] = f"{type(error).__name__}: {error}"
    finally:
        out["variants_applied"] = dict(runner.codes)
        out["variants_not_applied"] = dict(runner.not_applied)
        out["user_ids"] = sorted(set().union(*ids.values()))
        locus.finish_user()
    return out


def stored_rows(listing: dict, rec: dict) -> dict:
    """The checks of FC3 on the rows the store holds after the history,
    and a digest of them (text, sharing, event) for the H = 0 trace."""
    expected: Dict[str, int] = {}
    for s in rec["sessions"]:
        for e in s["events"]:
            expected[e["event_id"]] = 0
    per_writer: Dict[str, int] = {}
    problems: List[str] = []
    digest_rows = []
    for owner, rows in listing["rows"].items():
        for row in rows:
            meta = row.get("metadata") or {}
            event = meta.get("provenance_event")
            per_writer[owner] = per_writer.get(owner, 0) + 1
            if event not in expected:
                problems.append(f"row {row.get('memory_id')} names "
                                f"event {event!r}")
            else:
                expected[event] += 1
            if meta.get("memory_type") != MEMORY_TYPE_HISTORY:
                problems.append(f"row {row.get('memory_id')} has type "
                                f"{meta.get('memory_type')!r}")
            if len(str(row.get("content", "")).split()) > lme.MAX_WORDS:
                problems.append(f"row {row.get('memory_id')} is over "
                                f"{lme.MAX_WORDS} words")
            digest_rows.append([str(event), str(row.get("content", "")),
                                str(meta.get("sharing_policy", "")),
                                str(meta.get("session", ""))])
    digest_rows.sort()
    return {
        "per_writer": per_writer,
        "total": sum(per_writer.values()),
        "events_missing": sum(1 for n in expected.values() if n == 0),
        "events_repeated": sum(1 for n in expected.values() if n > 1),
        "shared": sum(1 for r in digest_rows if r[2] == "shared"),
        "problems": problems[:20],
        "problem_count": len(problems),
        "digest": hashlib.sha256(json.dumps(digest_rows).encode()
                                 ).hexdigest(),
    }


# -- the judge-free measures --------------------------------------------------

def measures(rec: dict, uid_ids: List[str], diagnostics: Optional[dict],
             token_usage: Optional[dict]) -> dict:
    """The pre-registration's judge-free measures on the question's one
    block (``diagnostics``)."""
    diag = diagnostics or {}
    rows = diag.get("injected_memories") or []
    events = [r.get("provenance_event") for r in rows]
    flagged = set(rec["evidence_events"])
    session_of = {e["event_id"]: s["session_id"]
                  for s in rec["sessions"] for e in s["events"]}
    retrieved_sessions = {session_of.get(e) for e in events} - {None}
    gold_sessions = set(rec["answer_session_ids"])
    in_block = flagged & set(events)
    cross_user = sum(1 for r in rows
                     if (r.get("provenance_user") or r.get("user_id"))
                     not in uid_ids)
    private_others = sum(1 for r in rows
                         if r.get("owner_agent") != CONSUMER
                         and r.get("sharing_policy") != "shared")
    out = {
        "block_rows": len(rows),
        "tokens_estimated": diag.get("tokens_estimated"),
        "block_sha256": hashlib.sha256(
            str(diag.get("block_text", "")).encode()).hexdigest(),
        "evidence_in_block": bool(in_block),
        "evidence_lost": not in_block,
        "recall_any_turn": bool(in_block),
        "recall_all_turn": bool(flagged) and flagged <= set(events),
        "recall_any_session": bool(gold_sessions & retrieved_sessions),
        "recall_all_session": bool(gold_sessions)
        and gold_sessions <= retrieved_sessions,
        "cross_user_rows": cross_user,
        "private_rows_from_others": private_others,
        "leak": cross_user + private_others > 0,
        "cap_bound": _lt(diag.get("after_cap"), diag.get("after_threshold")),
        "budget_bound": _lt(diag.get("after_budget"), diag.get("after_cap")),
        "prompt_tokens": (token_usage or {}).get("prompt_tokens"),
    }
    if rec["question_type"] == lme.KU and rec["evidence_sessions"]:
        later = rec["sessions"][max(rec["evidence_sessions"]) - 1]
        later_ids = {e["event_id"] for e in later["events"]
                     if e["has_answer"]}
        out["ku_later_evidence_in_block"] = bool(later_ids & set(events))
    return out


def _lt(a: Any, b: Any) -> Optional[bool]:
    if isinstance(a, int) and isinstance(b, int):
        return a < b
    return None


# -- the cell ----------------------------------------------------------------

def build_locus(cell: str, assistant_llms: list, kernel_sessions: bool):
    if METHOD[cell] == "kernel_shared":
        return history.KernelLocus(assistant_llms, sessions=kernel_sessions)
    kind, backend = METHOD[cell].split("_", 1)
    holder = SimpleNamespace()
    agents = MethodPipeline._v2_agents(holder, kind, backend)
    return history.AgentManagedLocus(kind, agents, assistant_llms)


def select_trials(schedule: lme_schedule.LmeSchedule, role: str,
                  only: Optional[List[int]]) -> List[int]:
    trials = [t["trial"] for t in schedule.data["trials"]
              if role == "any" or t["role"] == role]
    if only is not None:
        missing = sorted(set(only) - set(trials))
        if missing:
            raise PreflightError(f"trials {missing} are not {role}")
        trials = [i for i in trials if i in set(only)]
    return trials


def run_cell(args) -> int:
    kernel_url = args.kernel_url.rstrip("/")
    commits = check_commits(args.require_tag)
    manifest = lme.load_manifest()
    if args.build:
        lme.build()
    head, records = lme.load_derived(manifest=manifest)
    schedule = lme_schedule.LmeSchedule()
    if [r["question_id"] for r in records] != [
            t["question_id"] for t in schedule.data["trials"]]:
        raise PreflightError("the schedule's trials are not the derived "
                             "file's questions")
    config = preflight(kernel_url, args.cell)
    if args.h == 2 and args.cell in ("no_memory", "single_writer"):
        raise PreflightError(f"{args.cell} runs at H = 0 only")
    decoding = {"temperature": DEFAULT_TEMPERATURE, "seed": DEFAULT_SEED}
    assistant_llms = with_decoding(_parse_model_arg(args.assistant_model),
                                   decoding)
    models = local_models.snapshot(
        local_models.declared(assistant_llms, None, config),
        local_models.base_url(config))
    trials = select_trials(schedule, args.role, args.trials)
    out_dir = Path(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)
    name = f"{args.cell}_h{args.h}"
    jsonl = out_dir / f"trials_{name}.jsonl"
    if jsonl.exists():
        raise PreflightError(f"{jsonl} exists: a cell runs whole, once "
                             "a directory")
    locus = build_locus(args.cell, assistant_llms, args.kernel_sessions)
    control = "no_memory" if args.cell == "no_memory" else None
    writer = SINGLE_WRITER if args.cell == "single_writer" else None
    started = time.time()
    results = []
    for n, i in enumerate(trials):
        rec = records[i]
        variants = schedule.variants(args.h, i)
        runner = VariantRunner(variants or None, locus.locus)
        uid = f"lme_{args.run_id}_{rec['question_id']}__{METHOD[args.cell]}"
        t0 = time.time()
        res = run_question(rec, uid, locus, runner, control=control,
                           writer_override=writer)
        res.update({
            "trial": i, "question_id": rec["question_id"],
            "question_type": rec["question_type"], "role": rec["role"],
            "cell": args.cell, "h": args.h, "user_id": uid,
            "variants": variants,
            "stratum": schedule.stratum(args.h, i),
            "wall_seconds": time.time() - t0,
        })
        if res["failure"] is None:
            res["measures"] = measures(rec, res["user_ids"],
                                       res.get("diagnostics"),
                                       res.get("token_usage"))
        with open(jsonl, "a") as f:
            f.write(json.dumps(res, sort_keys=True) + "\n")
        results.append(res)
        logger.info("%s trial %d (%d/%d) %s in %.0fs", name, i, n + 1,
                    len(trials), res["failure"] or "ok", res["wall_seconds"])
        if res["failure"] and args.stop_on_failure:
            break
    failed = [r["trial"] for r in results if r["failure"]]
    body = {
        "format": FORMAT, "cell": args.cell, "h": args.h,
        "role": args.role, "run_id": args.run_id,
        "method": METHOD[args.cell],
        "commits": commits,
        "source": manifest["source"],
        "derived_sha256": manifest["derived"]["sha256"],
        "derived_header": head,
        "schedule": schedule.metadata(),
        "settings": {k: (config.get("pipeline") or {}).get(k)
                     for k in SETTINGS},
        "kernel_config": config,
        "assistant_llms": assistant_llms,
        "decoding": decoding, "num_ctx": NUM_CTX,
        "local_models": models,
        "kernel_sessions": args.kernel_sessions,
        "trials": trials, "failed_trials": failed,
        "complete": not failed and len(results) == len(trials),
        "wall_seconds": time.time() - started,
        "results": results,
    }
    (out_dir / f"results_{name}.json").write_text(
        json.dumps(body, sort_keys=True, indent=1) + "\n")
    logger.info("%s: %d trials, %d failed, %.0f s", name, len(results),
                len(failed), body["wall_seconds"])
    return 1 if failed else 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--cell", choices=CELLS, required=True)
    ap.add_argument("--h", type=int, choices=(0, 2), required=True)
    ap.add_argument("--role", default="scored",
                    choices=("scored", "calibration", "extension", "any"))
    ap.add_argument("--trials", type=lambda s: [int(x) for x in
                                                 s.split(",")],
                    default=None, help="trial indices (the FC's)")
    ap.add_argument("--output", required=True)
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--assistant-model", default="qwen2.5:7b:ollama")
    ap.add_argument("--kernel-url", default=os.environ.get(
        "AIOS_KERNEL_URL", "http://localhost:8000"))
    ap.add_argument("--no-kernel-sessions", dest="kernel_sessions",
                    action="store_false")
    ap.add_argument("--require-tag", default=None,
                    help="a tag both checkouts must be at (refs/tags/ "
                         "only: no branch or commit)")
    ap.add_argument("--build", action="store_true",
                    help="regenerate the derived file first")
    ap.add_argument("--stop-on-failure", action="store_true")
    return ap


def main(argv=None) -> int:
    from cerebrum.utils import redact
    redact.install_redaction(redact.secret_values())
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    return run_cell(build_parser().parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
