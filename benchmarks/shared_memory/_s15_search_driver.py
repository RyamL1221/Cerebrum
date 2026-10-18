"""Subtask-15 tuned threshold re-search driver (one model per invocation).

Session mode on the fixed dataset: every candidate replays the same
pm_v1 dev users (first ``--users``) x ``--interactions``, judged by
GPT-5.4. Grids are the decision (g) grids re-derived on pm_v1 (AIOS
docs/USAGE_LABELER.md); a gate not yet searched is held at its
permissive (gates-off) value. Selection rule unchanged: highest batch
mean judge score, earliest grid value on ties.

Resumable: re-run with the same ``--search-run-id`` and model; completed
candidates (attempts.jsonl) are never re-run. Run detached, on AC:

    nohup caffeinate -dims .venv/bin/python \\
        benchmarks/shared_memory/_s15_search_driver.py --model qwen2.5:7b &

The driver backs up the AIOS config.yaml once per search run (in the
progress dir) and restores it on exit, redirects the learner sidecar to
a scratch file while searching, drops each candidate's scratch Chroma
collections, refuses to start a candidate on battery, writes
``report_<model>.json`` (paired differences, block tokens) when the
model's search completes, and leaves no kernel running. It does NOT
write winners into the config (that is a separate, reviewed step).
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from benchmarks.shared_memory import threshold_search as ts  # noqa: E402

AIOS_REPO = Path(os.environ.get(
    "AIOS_REPO", str(Path(__file__).resolve().parents[3] / "AIOS")))
CONFIG_PATH = AIOS_REPO / "aios" / "config" / "config.yaml"
EPISODE_DIR = AIOS_REPO / "logs" / "episodes"
DATASET = (Path(__file__).resolve().parent / "datasets" / "pm_v1.json")

# Decision (g) grids re-derived on pm_v1 (Subtask 15, Step 4).
GRIDS = {
    "qwen2.5:7b": {
        "novelty_threshold": (0.967, 0.99, 0.994, 0.998, 1.01),
        "similarity_threshold": (0.0, 0.526, 0.581, 0.614, 0.643),
        "redundancy_threshold": (0.766, 0.889, 0.979, 0.99, 1.01),
    },
    "llama3.1:8b": {
        "novelty_threshold": (0.967, 0.988, 0.99, 0.994, 1.01),
        "similarity_threshold": (0.0, 0.509, 0.571, 0.584, 0.612),
        "redundancy_threshold": (0.756, 0.894, 0.947, 0.99, 1.01),
    },
    "gpt-4o": {
        "novelty_threshold": (0.953, 0.967, 0.974, 0.99, 1.01),
        "similarity_threshold": (0.0, 0.52, 0.562, 0.591, 0.605),
        "redundancy_threshold": (0.771, 0.863, 0.907, 0.99, 1.01),
    },
}
# Gates not yet searched are held at the gates-off value.
PERMISSIVE = {"novelty_threshold": 1.01, "similarity_threshold": 0.0,
              "redundancy_threshold": 1.01}

log = logging.getLogger("s15_search")


class OnBattery(RuntimeError):
    pass


def on_ac() -> bool:
    out = subprocess.run(["pmset", "-g", "batt"], capture_output=True,
                         text=True).stdout
    return "AC Power" in out


def drop_collections(run_id: str) -> None:
    """Drop the candidate run's scratch Chroma collections (AIOS helper)."""
    ep = EPISODE_DIR / f"{run_id}.jsonl"
    code = (
        "import sys; from scripts.e2e_smoke import "
        "drop_scratch_collections, _user_ids_in_log; "
        "ep = sys.argv[1]; import os; "
        "uids = _user_ids_in_log(ep) if os.path.exists(ep) else []; "
        "print(drop_scratch_collections(sys.argv[2], uids))"
    )
    try:
        out = subprocess.run(
            [str(AIOS_REPO / ".venv" / "bin" / "python"), "-c", code,
             str(ep), run_id], cwd=str(AIOS_REPO), capture_output=True,
            text=True, timeout=300)
        log.info("dropped %s scratch collections for %s",
                 out.stdout.strip(), run_id)
    except Exception as e:  # cleanup must not stop the search
        log.warning("collection cleanup failed for %s: %s", run_id, e)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--model", required=True, choices=sorted(GRIDS))
    ap.add_argument("--search-run-id", default="s15-search")
    ap.add_argument("--users", type=int, default=4)
    ap.add_argument("--interactions", type=int, default=6)
    ap.add_argument("--judge-model", default=ts.DEFAULT_SEARCH_JUDGE_MODEL)
    ap.add_argument("--output-root", default="results/s15_search")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    progress = ts.ProgressLog(args.search_run_id)
    backup = progress.dir / "config.yaml.pre_search"
    if not backup.exists():
        shutil.copy2(CONFIG_PATH, backup)
        log.info("config backed up to %s", backup)
    scratch_sidecar = progress.dir / "gate_learner_scratch.sqlite"
    text = backup.read_text(encoding="utf-8")
    text, n = re.subn(r'(?m)^(\s*sidecar_path:\s*).*$',
                      lambda m: m.group(1) + json.dumps(str(
                          scratch_sidecar)), text, count=1)
    if n != 1:
        raise SystemExit("could not redirect gate_learner.sidecar_path")
    CONFIG_PATH.write_text(text, encoding="utf-8")

    def apply_fn(**kw):
        if not on_ac():
            raise OnBattery("Mac is on battery: stopping before the next "
                            "candidate (resume later on AC)")
        return ts.apply_candidate_and_verify(**kw)

    def run_fn(**kw):
        try:
            return ts.run_candidate_trials(
                python_executable=sys.executable, timeout_s=4 * 3600, **kw)
        finally:
            drop_collections(kw["run_id"])

    session = ts.SessionSpec(dataset=str(DATASET), split="dev",
                             users=args.users,
                             interactions=args.interactions)
    try:
        states = ts.run_full_search(
            config_path=CONFIG_PATH, aios_repo_dir=AIOS_REPO,
            output_root=args.output_root,
            search_run_id=args.search_run_id, models=(args.model,),
            apply_fn=apply_fn, run_fn=run_fn, write_final=False,
            resume=True, grids_by_model=GRIDS, baselines=PERMISSIVE,
            session=session, episode_dir=EPISODE_DIR,
            judge_model=args.judge_model)
        report = ts.search_report(args.search_run_id,
                                  {args.model: GRIDS[args.model]})
        out = progress.dir / f"report_{ts._sanitize(args.model)}.json"
        out.write_text(json.dumps(report, indent=2), encoding="utf-8")
        log.info("SEARCH COMPLETE %s winners=%s report=%s", args.model,
                 states[args.model].winners, out)
        return 0
    except OnBattery as e:
        log.error("STOPPED: %s", e)
        return 3
    finally:
        ts._stop_existing_kernel("http://localhost:8000")
        shutil.copy2(backup, CONFIG_PATH)
        log.info("config restored from %s", backup)


if __name__ == "__main__":
    sys.exit(main())
