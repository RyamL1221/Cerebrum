"""Estimated cost per trial and per cell, and the efficiency metric.

Turns a trial's token counts into USD with the dated price table in
``prices.yaml``, split assistant / writers / backend-internal LLM /
embedding (the design reports backend-internal cost separately from the
assistant's), and summarizes cells: means of every token and latency
field, the cost split, and ``tokens_per_quality`` (mean total tokens
divided by the mean of the three judge scores).

    python -m benchmarks.shared_memory.cost results/cost_check \\
        --csv results/cost_check/summary.csv
"""
import argparse
import csv
import json
import os
import statistics
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

import yaml

PRICES = Path(__file__).with_name("prices.yaml")

# TrialResult field -> cost column prefix.
TOKEN_FIELDS = {
    "token_usage": "assistant",
    "writer_tokens": "writers",
    "backend_llm_tokens": "backend",
    "embedding_tokens": "embedding",
}
LATENCY_FIELDS = (
    "barrier_wait_ms", "search_ms", "select_ms", "format_ms",
    "kernel_overhead_ms", "llm_ms", "schedule_wait_ms",
)
SCORES = ("profile_usage_score", "task_usage_score", "integration_score")


def load_prices(path: Path = PRICES) -> dict:
    """The price table: ``{"as_of", "source", "models": {name: {"input",
    "output"}}}``, prices in USD per 1M tokens."""
    with open(path) as handle:
        table = yaml.safe_load(handle)
    for name, entry in table["models"].items():
        for key in ("input", "output"):
            if not isinstance(entry.get(key), (int, float)):
                raise ValueError(f"prices: {name}.{key} must be a number")
    return table


def price_usage(usage: dict, prices: dict) -> Optional[float]:
    """USD of one TokenUsage. 0 when it made no calls; None when its
    model is not in the table, or several models share the counts."""
    if not usage or not usage.get("calls"):
        return 0.0
    models = usage.get("models") or []
    if len(models) != 1 or models[0] not in prices["models"]:
        return None
    entry = prices["models"][models[0]]
    return (
        usage.get("prompt_tokens", 0) * entry["input"]
        + usage.get("completion_tokens", 0) * entry["output"]
    ) / 1_000_000


def ledger_usd(path: Path) -> float:
    """The USD a spend ledger holds (0.0 without the file). A line
    without a number under ``usd`` raises: an unknown spend is not
    $0."""
    if not Path(path).exists():
        return 0.0
    total = 0.0
    with open(path) as handle:
        for number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            usd = json.loads(line).get("usd")
            if not isinstance(usd, (int, float)):
                raise ValueError(f"{path}:{number}: a trial of unknown "
                                 "spend; find it out before going on")
            total += usd
    return total


class SpendCeiling:
    """A run's backend LLM spend against a ceiling (AIOS Subtask 20c,
    docs/FULL_GRID.md, "Decided", 3).

    ``path`` is a JSONL ledger, one line per trial, written as soon as
    the trial ends, so what a crashed cell spent is still counted; the
    cells that share a ceiling share the file. ``room()`` says whether
    another trial fits: the ledger's sum plus this cell's dearest trial
    so far must not pass the ceiling. So a cell stops before the ceiling
    but for its first trial, or one dearer than all before it. A trial
    with no known price leaves no room. Prices are ``prices.yaml``'s,
    with no cached-input discount; ``priced_as`` prices every call as
    that model's (a dry run's stub, as the model it stands for)."""

    def __init__(self, path: str, ceiling: Optional[float], run_id: str,
                 priced_as: Optional[str] = None,
                 estimate: Optional[float] = None):
        self.path, self.ceiling, self.run_id = Path(path), ceiling, run_id
        self.priced_as = priced_as
        # What a trial of unknown spend is booked at (the grid's cells,
        # AIOS Subtask 23a); None: it is unknown, and stops the cell.
        self.estimate = estimate
        self.prices = load_prices()
        self.before = ledger_usd(self.path)
        self.trials: List[Optional[float]] = []
        self.stopped = False
        self.halted: Optional[str] = None

    def halt(self, why: str) -> None:
        """Run no further trial, whatever the ceiling."""
        self.halted = self.halted or why

    @property
    def spent(self) -> float:
        return sum(usd or 0.0 for usd in self.trials)

    def room(self) -> bool:
        if None in self.trials:
            self.stopped = True
        elif self.ceiling is not None and (
                self.before + self.spent + max(self.trials, default=0.0)
                > self.ceiling or self.before >= self.ceiling):
            self.stopped = True
        return not (self.stopped or self.halted)

    def add(self, trial_index: int, usage: Optional[dict]) -> None:
        """Record a trial's backend usage; None when it is unknown."""
        usd = None if usage is None else price_usage(
            {**usage, "models": [self.priced_as]} if self.priced_as
            else usage, self.prices)
        self.trials.append(usd)
        usage = usage or {}
        self._append({
            "trial_index": trial_index, "usd": usd,
            "priced": usd is not None,
            **{key: usage.get(key) for key in (
                "calls", "prompt_tokens", "completion_tokens", "models",
                "served_models")}})

    def _append(self, fields: dict) -> None:
        line = {"at": datetime.now(timezone.utc).isoformat(),
                "run_id": self.run_id, **fields}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a") as handle:
            handle.write(json.dumps(line) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def add_trial(self, trial_index: int, trial: Optional[dict]) -> None:
        """Record everything a trial spent: the assistant, the writers,
        the backend and the embeddings (``trial_cost``). None, or a part
        with no known price, is booked at ``estimate``."""
        usd = None
        if trial is not None:
            if self.priced_as:
                trial = {**trial, **{
                    field: {**(trial.get(field) or {}), "models": [
                        self.priced_as]}
                    for field in TOKEN_FIELDS
                    if (trial.get(field) or {}).get("calls")
                    and not set((trial.get(field) or {}).get("models") or ())
                    & set(self.prices["models"])}}
            usd = trial_cost(trial, self.prices)["total_usd"]
        priced = usd is not None
        usd = self.estimate if usd is None else usd
        self.trials.append(usd)
        self._append({
            "trial_index": trial_index, "usd": usd, "priced": priced,
            **{field: (trial or {}).get(field) for field in TOKEN_FIELDS}})

    def record(self) -> dict:
        """What the results file records."""
        return {"ledger": str(self.path), "ceiling_usd": self.ceiling,
                "before_usd": round(self.before, 6),
                "cell_usd": round(self.spent, 6),
                "stopped": self.stopped, "halted": self.halted,
                "unknown_spend": None in self.trials,
                "priced_as": self.priced_as,
                "prices_as_of": self.prices["as_of"]}


def trial_cost(trial: dict, prices: dict) -> Dict[str, Optional[float]]:
    """One trial's estimated USD per part and in total (None when a
    part cannot be priced)."""
    parts = {
        f"{prefix}_usd": price_usage(trial.get(field) or {}, prices)
        for field, prefix in TOKEN_FIELDS.items()
    }
    known = list(parts.values())
    parts["total_usd"] = (
        None if None in known else sum(known)
    )
    return parts


def total_tokens(trial: dict) -> int:
    return sum(
        (trial.get(field) or {}).get("total_tokens", 0)
        for field in TOKEN_FIELDS
    )


def _mean(values: List[Optional[float]]) -> Optional[float]:
    present = [v for v in values if v is not None]
    return statistics.mean(present) if present else None


def cell_summary(trials: List[dict], prices: dict) -> dict:
    """Means over a cell's completed trials."""
    done = [t for t in trials if not t.get("failed")]
    row: Dict[str, Optional[float]] = {"n": len(done)}
    for field, prefix in TOKEN_FIELDS.items():
        for key in ("calls", "prompt_tokens", "completion_tokens",
                    "total_tokens"):
            row[f"{prefix}_{key}"] = _mean(
                [(t.get(field) or {}).get(key) for t in done]
            )
    row["total_tokens"] = _mean([total_tokens(t) for t in done])
    for key in LATENCY_FIELDS:
        row[key] = _mean(
            [(t.get("latency_breakdown") or {}).get(key) for t in done]
        )
    row["latency_ms"] = _mean([
        t["latency_seconds"] * 1000 for t in done
        if t.get("latency_seconds") is not None
    ])
    costs = [trial_cost(t, prices) for t in done]
    for key in ("assistant_usd", "writers_usd", "backend_usd",
                "embedding_usd", "total_usd"):
        values = [c[key] for c in costs]
        row[key] = None if None in values else _mean(values)
    score_means = [
        _mean([t.get(field) for t in done]) for field in SCORES
    ]
    row.update({
        f"{field.replace('_score', '')}_mean": mean
        for field, mean in zip(SCORES, score_means)
    })
    quality = (
        None if None in score_means else statistics.mean(score_means)
    )
    row["tokens_per_quality"] = (
        row["total_tokens"] / quality
        if quality and row["total_tokens"] is not None else None
    )
    row["prices_as_of"] = prices["as_of"]
    return row


def summarize_dir(directory: Path, prices: dict) -> List[dict]:
    """One row per results file (``<cell>/results_<method>.json``)."""
    rows = []
    for path in sorted(Path(directory).glob("**/results_*.json")):
        with open(path) as handle:
            data = json.load(handle)
        for condition in data["conditions"]:
            rows.append({
                "cell": path.parent.name,
                "method": condition["condition"],
                **cell_summary(condition["trials"], prices),
            })
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--csv", type=Path)
    parser.add_argument("--prices", type=Path, default=PRICES)
    args = parser.parse_args()
    rows = summarize_dir(args.directory, load_prices(args.prices))
    for row in rows:
        print(json.dumps(row))
    if args.csv and rows:
        with open(args.csv, "w", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)


if __name__ == "__main__":
    main()
