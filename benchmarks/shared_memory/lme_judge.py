"""LongMemEval's answer check for the LongMemEval cells (NeurIPS
Subtask 21; AIOS docs/EXTERNAL_BENCHMARK.md, decision 15).

The prompt is LongMemEval's own: ``get_anscheck_prompt`` is loaded from
their ``evaluate_qa.py`` (``data/longmemeval/evaluate_qa.py``, MIT,
Copyright (c) 2024 Di Wu, checked against its SHA-256 at the
repository's commit ``9e0b455``), not retyped. Their call: one user
message, temperature 0, ``max_tokens`` 10; their parse: ``'yes' in
reply.strip().lower()``.

Judges:
- ``primary``: Azure ``gpt-4o`` through the kernel (their decoding; the
  reply's served model recorded, FC12);
- ``gpt54``: Azure ``gpt-5.4`` through the kernel, temperature 0, a
  completion cap its reasoning needs;
- ``claude``: Claude Sonnet 5.5 in one Message Batch (the ``ant``
  profile's OAuth token, fetched at call time).

Each judge labels each distinct (question, answer) once (k = 1); every
cell with that answer gets that label. Labels are appended to a JSONL
file as they come, so a window that stops resumes where it stopped.
"""
import argparse
import ast
import hashlib
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

from benchmarks.shared_memory import longmemeval as lme

logger = logging.getLogger(__name__)

EVALUATE_QA = lme.DATA_DIR / "evaluate_qa.py"
EVALUATE_QA_SHA256 = (
    "ecce9c4c79dc89d99534ac17b383a5cbb5b9f0c69ee98adaf0684742e3d95251")
THEIR_MODEL = "gpt-4o-2024-08-06"
PRIMARY_SNAPSHOT = "gpt-4o-2024-11-20"
JUDGES = {
    "primary": {"kind": "kernel", "llms": [{
        "name": "gpt-4o", "backend": "azure", "temperature": 0.0,
        "max_tokens": 10}]},
    "gpt54": {"kind": "kernel", "llms": [{
        "name": "gpt-5.4", "backend": "azure", "temperature": 0.0,
        "max_tokens": 2048}]},
    "claude": {"kind": "claude", "max_tokens": 1024},
}
AGENT = "lme_judge"
# Upper bounds per judgment, USD (EXTERNAL_BENCHMARK.md, "The judge's
# cost").
BOUND_USD = {"primary": 0.0014, "gpt54": 0.0046, "claude": 0.0009}
RULE_CELLS = ("kernel_h0", "replicated_h0", "kernel_h2", "replicated_h2")


class JudgeError(RuntimeError):
    pass


def _load_anscheck() -> Callable[..., str]:
    """LongMemEval's ``get_anscheck_prompt``, from their file, after its
    hash check; only that function is executed (their module imports
    openai and backoff)."""
    text = EVALUATE_QA.read_bytes()
    got = hashlib.sha256(text).hexdigest()
    if got != EVALUATE_QA_SHA256:
        raise JudgeError(f"evaluate_qa.py SHA-256 {got} is not the "
                         "pinned one")
    tree = ast.parse(text.decode("utf-8"))
    fn = next(node for node in tree.body
              if isinstance(node, ast.FunctionDef)
              and node.name == "get_anscheck_prompt")
    namespace: Dict[str, Any] = {}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), str(EVALUATE_QA),
                 "exec"), namespace)
    return namespace["get_anscheck_prompt"]


anscheck_prompt = _load_anscheck()


def prompt_for(question_type: str, question: str, answer: Any,
               response: str, question_id: str = "") -> str:
    """Their prompt for the question's type (abstention by the id, as
    theirs; none of ours is one)."""
    return anscheck_prompt(question_type, question, answer, response,
                           abstention="_abs" in question_id)


def label_of(reply: Optional[str]) -> Optional[bool]:
    """Their parse; None for no reply."""
    if reply is None:
        return None
    return "yes" in reply.strip().lower()


def item_key(question_id: str, answer: str) -> str:
    return hashlib.sha256(f"{question_id}\0{answer}".encode()).hexdigest()


def load_cell(path: Path) -> dict:
    body = json.loads(Path(path).read_text())
    if body.get("format") != "lme-results/1":
        raise JudgeError(f"{path} is not a LongMemEval results file")
    return body


def items_of(cells: Iterable[dict], records: Dict[str, dict]) -> Dict[
        str, dict]:
    """The distinct (question, answer) items of the cells' completed
    trials, keyed by ``item_key``."""
    items: Dict[str, dict] = {}
    for body in cells:
        for r in body["results"]:
            if r.get("failure") or not isinstance(r.get("answer"), str):
                continue
            rec = records[r["question_id"]]
            key = item_key(r["question_id"], r["answer"])
            items.setdefault(key, {
                "key": key, "question_id": r["question_id"],
                "question_type": rec["question_type"],
                "prompt": prompt_for(rec["question_type"], rec["question"],
                                     rec["answer"], r["answer"],
                                     r["question_id"]),
            })
    return items


def cost(judge: str, n_items: int) -> float:
    return round(BOUND_USD[judge] * n_items, 2)


def _done(path: Path) -> Dict[str, dict]:
    if not path.exists():
        return {}
    out = {}
    for line in path.read_text().splitlines():
        row = json.loads(line)
        if row.get("label") is not None:
            out[row["key"]] = row
    return out


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def judge_kernel(judge: str, items: Dict[str, dict], out: Path,
                 kernel_url: str, chat: Optional[Callable] = None,
                 retries: int = 3) -> Dict[str, dict]:
    """Label every item not yet labelled in ``out`` through the kernel;
    returns every label in ``out``. A reply with an injected block is
    refused (the prompt must be theirs alone)."""
    if chat is None:
        from cerebrum.llm.apis import llm_chat as chat
    llms = JUDGES[judge]["llms"]
    done = _done(out)
    for key, item in items.items():
        if key in done:
            continue
        row = {"key": key, "question_id": item["question_id"],
               "judge": judge, "llms": llms, "label": None}
        for attempt in range(1, retries + 1):
            row["judged_at"] = _now()
            try:
                reply = chat(AGENT, [{"role": "user",
                                      "content": item["prompt"]}],
                             base_url=kernel_url, llms=llms)
            except Exception as e:  # recorded; tried again
                row["error"] = f"{type(e).__name__}: {e}"[:300]
                time.sleep(2 * attempt)
                continue
            response = (reply or {}).get("response") or {}
            text = response.get("response_message")
            diag = (reply or {}).get("injection_diagnostics") or {}
            row.update({
                "reply": text, "served_model": reply.get("served_model"),
                "token_usage": reply.get("token_usage"),
                "decoding": reply.get("decoding"),
                "injected_count": diag.get("injected_count", 0),
                "error": response.get("error"),
            })
            if row["injected_count"]:
                raise JudgeError(f"{key}: the kernel injected a block "
                                 "into a judge prompt")
            if text is not None and not row["error"]:
                row["label"] = label_of(text)
                break
            time.sleep(2 * attempt)
        with open(out, "a") as f:
            f.write(json.dumps(row, sort_keys=True) + "\n")
        if row["label"] is not None:
            done[key] = row
    return done


# A batch's results download is tried this many times.
DOWNLOADS = 3


def judge_claude(items: Dict[str, dict], out: Path,
                 client_factory: Optional[Callable] = None,
                 poll_seconds: float = 60.0,
                 batch_id: Optional[str] = None) -> Dict[str, dict]:
    """Label the items not yet labelled in ``out`` in one Message Batch
    on Claude Sonnet 5.5, their prompt as the one user message."""
    from benchmarks.shared_memory.judge import (
        CLAUDE_MODEL,
        CLAUDE_THINKING,
        anthropic_client,
    )

    factory = client_factory or anthropic_client
    done = _done(out)
    todo = {k: v for k, v in items.items() if k not in done}
    if not todo:
        return done
    max_tokens = JUDGES["claude"]["max_tokens"]
    if batch_id is None:
        batch = factory().messages.batches.create(requests=[
            {"custom_id": key[:64], "params": {
                "model": CLAUDE_MODEL, "max_tokens": max_tokens,
                "thinking": CLAUDE_THINKING,
                "messages": [{"role": "user",
                              "content": item["prompt"]}]}}
            for key, item in todo.items()])
        logger.info("claude judge: batch %s, %d requests", batch.id,
                    len(todo))
    else:  # a batch already submitted for these items: no new spend
        batch = factory().messages.batches.retrieve(batch_id)
        logger.info("claude judge: collecting batch %s", batch_id)
    while batch.processing_status != "ended":
        time.sleep(poll_seconds)
        batch = factory().messages.batches.retrieve(batch.id)
    by_custom = {k[:64]: k for k in todo}
    for attempt in range(1, DOWNLOADS + 1):
        # The client is held while its results stream: collected
        # mid-download, it closes the stream's connection (judge.py).
        client = factory()
        try:
            rows = _claude_rows(client, batch, todo, by_custom)
            break
        except Exception as error:
            if attempt == DOWNLOADS:
                raise
            logger.warning("claude judge: downloading batch %s failed "
                           "(%s); again", batch.id, error)
            time.sleep(poll_seconds)
    with open(out, "a") as f:
        for row in rows.values():
            f.write(json.dumps(row, sort_keys=True) + "\n")
            if row["label"] is not None:
                done[row["key"]] = row
    return done


def _claude_rows(client: Any, batch: Any, todo: Dict[str, dict],
                 by_custom: Dict[str, str]) -> Dict[str, dict]:
    rows = {}
    for result in client.messages.batches.results(batch.id):
        key = by_custom.get(result.custom_id)
        if key is None:
            continue
        row = {"key": key, "question_id": todo[key]["question_id"],
               "judge": "claude", "batch_id": batch.id,
               "judged_at": _now(), "label": None}
        if result.result.type == "succeeded":
            msg = result.result.message
            text = "".join(b.text for b in msg.content
                           if getattr(b, "type", None) == "text")
            row.update({"reply": text, "served_model": msg.model,
                        "stop_reason": msg.stop_reason,
                        "label": label_of(text),
                        "token_usage": {
                            "prompt_tokens": msg.usage.input_tokens,
                            "completion_tokens": msg.usage.output_tokens}})
        else:
            row["error"] = result.result.type
        rows[key] = row
    return rows


def labels(body: dict, done: Dict[str, dict]) -> Dict[int, Optional[bool]]:
    """Trial -> the judge's label for its answer (None: failed trial or
    unlabelled answer)."""
    out = {}
    for r in body["results"]:
        if r.get("failure") or not isinstance(r.get("answer"), str):
            out[r["trial"]] = None
            continue
        row = done.get(item_key(r["question_id"], r["answer"]))
        out[r["trial"]] = row["label"] if row else None
    return out


FC12_ITEMS = 2


def fc12(items: Dict[str, dict], out_dir: Path, kernel_url: str,
         chat: Optional[Callable] = None,
         client_factory: Optional[Callable] = None,
         poll_seconds: float = 30.0,
         claude_batch: Optional[str] = None) -> dict:
    """FC12's live part: one call per judge on ``FC12_ITEMS`` answers
    (the first distinct items); each reply must parse, and the primary's
    must come from ``PRIMARY_SNAPSHOT``. The labels are discarded (kept
    only in ``out_dir``, never used)."""
    chosen = dict(list(items.items())[:FC12_ITEMS])
    out_dir.mkdir(parents=True, exist_ok=True)
    report: Dict[str, Any] = {}
    for judge in JUDGES:
        path = out_dir / f"fc12_{judge}.jsonl"
        if JUDGES[judge]["kind"] == "kernel":
            done = judge_kernel(judge, chosen, path, kernel_url, chat=chat)
        else:
            done = judge_claude(chosen, path, client_factory=client_factory,
                                poll_seconds=poll_seconds,
                                batch_id=claude_batch)
        rows = [done[k] for k in chosen if k in done]
        models = sorted({str(r.get("served_model")) for r in rows})
        ok = len(rows) == len(chosen)
        if judge == "primary":
            ok = ok and models == [PRIMARY_SNAPSHOT]
        report[judge] = {"pass": ok, "labelled": len(rows),
                         "served_models": models,
                         "replies": [r.get("reply") for r in rows]}
    report["pass"] = all(v["pass"] for v in report.values())
    return report


def main(argv: Optional[List[str]] = None) -> int:
    from cerebrum.utils import redact
    redact.install_redaction(redact.secret_values())
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("command", choices=("cost", "judge", "fc12"))
    ap.add_argument("--judge", choices=tuple(JUDGES), default="primary")
    ap.add_argument("--cells", nargs="+", type=Path, required=True,
                    help="results_*.json files")
    ap.add_argument("--out", type=Path, help="labels JSONL")
    ap.add_argument("--kernel-url", default="http://localhost:8000")
    ap.add_argument("--claude-batch", default=None,
                    help="collect this submitted batch (no new spend)")
    args = ap.parse_args(argv)
    _head, recs = lme.load_derived()
    records = {r["question_id"]: r for r in recs}
    cells = [load_cell(p) for p in args.cells]
    items = items_of(cells, records)
    if args.command == "fc12":
        n = min(FC12_ITEMS, len(items))
        print("fc12: " + ", ".join(f"{j} {n} calls, at most ${cost(j, n)}"
                                   for j in JUDGES))
    else:
        print(f"{args.judge}: {len(items)} distinct answers over "
              f"{len(cells)} cells, at most "
              f"${cost(args.judge, len(items))}")
    if args.command == "cost":
        return 0
    if args.out is None:
        ap.error(f"{args.command} needs --out")
    # Standing rule 7 (DEV_STATUS rule 8): every judge here is paid; the user approves each
    # window (the driver sets this only with that yes).
    if os.environ.get("JUDGE_SPEND_APPROVED") != "1":
        print("judging spends on a paid API: it needs the user's "
              "approval for this window (JUDGE_SPEND_APPROVED=1)")
        raise SystemExit(3)
    if args.command == "fc12":
        report = fc12(items, args.out, args.kernel_url,
                      claude_batch=args.claude_batch)
        (args.out / "fc12.json").write_text(
            json.dumps(report, indent=1, sort_keys=True) + "\n")
        print(json.dumps(report, sort_keys=True))
        return 0 if report["pass"] else 1
    if JUDGES[args.judge]["kind"] == "kernel":
        done = judge_kernel(args.judge, items, args.out, args.kernel_url)
    else:
        done = judge_claude(items, args.out, batch_id=args.claude_batch)
    missing = [k for k in items if k not in done]
    print(f"{len(done)} labelled, {len(missing)} without a label")
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main())
