"""Fixed, versioned benchmark dataset for the shared-memory harness.

Without a dataset the harness asks the model under test to invent its
users on every run, so two conditions are never compared on the same
users. A dataset file holds the users once: one fixed profile per user,
an evolving task context and a vague follow-up query per interaction,
and a deterministic dev / test split. ``run_evaluation.py --dataset
<path> --split dev|test`` replays it and makes no generation calls.

Generate (needs a running kernel that serves the generator model)::

    python -m benchmarks.shared_memory.dataset generate --users 40 \\
        --interactions 12 --generator-model gpt-4o:azure \\
        --out benchmarks/shared_memory/datasets/pm_v1.json

Inspect / re-validate a file::

    python -m benchmarks.shared_memory.dataset validate \\
        benchmarks/shared_memory/datasets/pm_v1.json

File format (``format_version`` 1), a single JSON object::

    name, format_version, generator_model, created_at, cerebrum_commit,
    interactions_per_user,
    users:  [{user_key, profile, interactions: [{task_context,
              follow_up_query, plausible_actions}]}],
    splits: {"dev": [user_key...], "test": [user_key...]},
    validation: {...statistics computed at generation time...},
    generation: {attempts, failures, failure_reasons},
    sha256: hex digest of the content (see ``content_sha256``)

Standing rule: all development, pilots and tuning use the ``dev``
split; the ``test`` split is used only for the final evaluation.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from benchmarks.shared_memory.models import (
    SyntheticProfile,
    SyntheticSession,
    SyntheticTaskContext,
    SyntheticTrialData,
)

logger = logging.getLogger(__name__)

FORMAT_VERSION = 1
SPLITS = ("dev", "test")
# Task-context fields that may legitimately be empty (a user can have
# no blockers); every other field must be non-empty.
MAY_BE_EMPTY = ("blockers",)
# The keys the content hash covers: what a run replays.
CONTENT_KEYS = ("format_version", "interactions_per_user", "users", "splits")


class DatasetError(ValueError):
    """A dataset file is malformed, or a request does not fit it."""


# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------
def _norm(value: Any) -> Any:
    """Normalize a field for comparison: strings trimmed + casefolded,
    lists as sets."""
    if isinstance(value, str):
        return value.strip().casefold()
    if isinstance(value, (list, tuple)):
        return frozenset(_norm(v) for v in value)
    return value


def changed_task_fields(
    new: SyntheticTaskContext, old: SyntheticTaskContext
) -> List[str]:
    """Task-context fields whose normalized value differs."""
    a, b = new.model_dump(), old.model_dump()
    return sorted(k for k in a if _norm(a[k]) != _norm(b[k]))


def _empty_fields(model: Any) -> List[str]:
    """Names of fields that are empty (blank string, empty list, or a
    list holding a blank item), ignoring ``MAY_BE_EMPTY``."""
    bad = []
    for key, value in model.model_dump().items():
        if isinstance(value, str):
            if not value.strip():
                bad.append(key)
        elif isinstance(value, list):
            if any(not str(v).strip() for v in value):
                bad.append(key)
            elif not value and key not in MAY_BE_EMPTY:
                bad.append(key)
    return bad


def validate_session(session: SyntheticSession) -> List[str]:
    """Problems with one generated session (empty list = valid).

    Checks: non-empty fields, every query passes the generator's
    vague-query validation, and the task context changes between
    consecutive interactions.
    """
    from benchmarks.shared_memory.synth import _validate_vague_query

    problems: List[str] = []
    for key in _empty_fields(session.profile):
        problems.append(f"profile.{key} is empty")
    previous: Optional[SyntheticTaskContext] = None
    for i, interaction in enumerate(session.interactions):
        for key in _empty_fields(interaction.task_context):
            problems.append(f"interaction {i}: task_context.{key} is empty")
        query = interaction.follow_up_query
        if not query or not query.strip():
            problems.append(f"interaction {i}: follow_up_query is empty")
        elif not _validate_vague_query(
                query, session.profile, interaction.task_context):
            problems.append(
                f"interaction {i}: follow_up_query is not vague")
        if previous is not None and not changed_task_fields(
                interaction.task_context, previous):
            problems.append(
                f"interaction {i}: task context did not change")
        previous = interaction.task_context
    return problems


def user_key_for(index: int, user_name: str) -> str:
    """Stable dataset key of a user, e.g. ``u007_ada_lovelace``."""
    slug = re.sub(r"[^a-z0-9]+", "_", user_name.casefold()).strip("_")
    return f"u{index:03d}_{slug or 'user'}"


def split_users(
    user_keys: List[str], dev: int, test: int
) -> Dict[str, List[str]]:
    """Deterministic dev / test split: users ordered by the sha256 of
    their key; the first ``dev`` are dev, the next ``test`` are test."""
    if dev + test > len(user_keys):
        raise DatasetError(
            f"split dev={dev} + test={test} exceeds {len(user_keys)} users")
    ordered = sorted(
        user_keys,
        key=lambda k: hashlib.sha256(k.encode("utf-8")).hexdigest())
    return {"dev": ordered[:dev], "test": ordered[dev:dev + test]}


def content_sha256(data: Dict[str, Any]) -> str:
    """sha256 of the replayed content (``CONTENT_KEYS``), serialized as
    canonical JSON (sorted keys, compact separators, UTF-8)."""
    content = {key: data[key] for key in CONTENT_KEYS}
    blob = json.dumps(
        content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def session_to_user(user_key: str, session: SyntheticSession) -> Dict[str, Any]:
    """One session as a dataset ``users`` entry (no run-scoped ids)."""
    return {
        "user_key": user_key,
        "profile": session.profile.model_dump(),
        "interactions": [
            {
                "task_context": i.task_context.model_dump(),
                "follow_up_query": i.follow_up_query,
                "plausible_actions": list(i.plausible_actions),
            }
            for i in session.interactions
        ],
    }


def validation_stats(users: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Statistics over a dataset's users (recomputed by ``validate``)."""
    steps: List[int] = []
    per_field: Dict[str, int] = {}
    queries = 0
    for user in users:
        contexts = [
            SyntheticTaskContext(**i["task_context"])
            for i in user["interactions"]]
        queries += len(contexts)
        for new, old in zip(contexts[1:], contexts):
            fields = changed_task_fields(new, old)
            steps.append(len(fields))
            for field in fields:
                per_field[field] = per_field.get(field, 0) + 1
    n_steps = len(steps)
    return {
        "users": len(users),
        "interactions": queries,
        "distinct_user_names": len(
            {u["profile"]["user_name"].strip().casefold() for u in users}),
        "task_context_steps": n_steps,
        "mean_fields_changed_per_step": (
            round(sum(steps) / n_steps, 3) if n_steps else 0.0),
        "min_fields_changed_per_step": min(steps) if steps else 0,
        "share_of_steps_changing_field": {
            field: round(count / n_steps, 3)
            for field, count in sorted(per_field.items())
        } if n_steps else {},
    }


# --------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------
class BenchmarkDataset:
    """A loaded, verified dataset file."""

    def __init__(self, data: Dict[str, Any], path: str = "<memory>"):
        self.path = path
        self.data = data
        missing = [k for k in CONTENT_KEYS + ("sha256",) if k not in data]
        if missing:
            raise DatasetError(f"{path}: missing keys {missing}")
        if data["format_version"] != FORMAT_VERSION:
            raise DatasetError(
                f"{path}: format_version {data['format_version']!r} is not "
                f"supported (expected {FORMAT_VERSION})")
        actual = content_sha256(data)
        if actual != data["sha256"]:
            raise DatasetError(
                f"{path}: sha256 mismatch (file says {data['sha256']}, "
                f"content is {actual}); the file was edited")
        self._by_key = {u["user_key"]: u for u in data["users"]}
        for split in SPLITS:
            unknown = [k for k in data["splits"].get(split, [])
                       if k not in self._by_key]
            if unknown:
                raise DatasetError(
                    f"{path}: split {split!r} names unknown users {unknown}")
        overlap = set(data["splits"].get("dev", [])) & set(
            data["splits"].get("test", []))
        if overlap:
            raise DatasetError(
                f"{path}: users in both splits: {sorted(overlap)}")

    @classmethod
    def load(cls, path: str) -> "BenchmarkDataset":
        with open(path, encoding="utf-8") as fh:
            return cls(json.load(fh), path=path)

    @property
    def sha256(self) -> str:
        return self.data["sha256"]

    @property
    def interactions_per_user(self) -> int:
        return int(self.data["interactions_per_user"])

    def split_keys(self, split: str) -> List[str]:
        if split not in SPLITS:
            raise DatasetError(
                f"unknown split {split!r}; expected one of {SPLITS}")
        return list(self.data["splits"][split])

    def select(self, split: str, users: int, interactions: int) -> List[str]:
        """The first ``users`` user keys of ``split``. Asking for more
        users or interactions than the split holds is an error."""
        keys = self.split_keys(split)
        if users < 1 or interactions < 1:
            raise DatasetError("users and interactions must be >= 1")
        if users > len(keys):
            raise DatasetError(
                f"--users {users} exceeds the {len(keys)} users of split "
                f"{split!r} in {self.path}")
        if interactions > self.interactions_per_user:
            raise DatasetError(
                f"--interactions-per-user {interactions} exceeds the "
                f"{self.interactions_per_user} interactions per user in "
                f"{self.path}")
        return keys[:users]

    def sessions(
        self, split: str, users: int, interactions: int, run_id: str,
    ) -> List[SyntheticSession]:
        """Replayable sessions for a run.

        The user id is run-scoped — ``{user_key}_{run_id}_s{index}`` —
        so two runs never share a kernel collection, while the trial
        data itself is identical for every run.
        """
        out: List[SyntheticSession] = []
        for index, key in enumerate(self.select(split, users, interactions)):
            user = self._by_key[key]
            profile = SyntheticProfile(**user["profile"])
            user_id = f"{key}_{run_id}_s{index}"
            out.append(SyntheticSession(
                session_id=user_id,
                user_id=user_id,
                profile=profile,
                interactions=[
                    SyntheticTrialData(
                        profile=profile,
                        task_context=SyntheticTaskContext(
                            **item["task_context"]),
                        follow_up_query=item["follow_up_query"],
                        plausible_actions=list(
                            item.get("plausible_actions") or []),
                        user_id=user_id,
                        session_id=user_id,
                        interaction_index=i,
                    )
                    for i, item in enumerate(
                        user["interactions"][:interactions])
                ],
            ))
        return out

    def metadata(
        self, split: str, users: int, interactions: int
    ) -> Dict[str, Any]:
        """What a results file records about the dataset it replayed."""
        return {
            "path": self.path,
            "name": self.data.get("name"),
            "format_version": self.data["format_version"],
            "sha256": self.sha256,
            "generator_model": self.data.get("generator_model"),
            "split": split,
            "user_keys": self.select(split, users, interactions),
            "interactions_per_user": interactions,
        }

    def problems(self) -> List[str]:
        """Re-run the generation-time validation on the stored users."""
        problems: List[str] = []
        names: Dict[str, str] = {}
        for user in self.data["users"]:
            key = user["user_key"]
            if len(user["interactions"]) != self.interactions_per_user:
                problems.append(
                    f"{key}: {len(user['interactions'])} interactions, "
                    f"expected {self.interactions_per_user}")
            session = self.sessions_for_key(key)
            problems.extend(f"{key}: {p}" for p in validate_session(session))
            name = session.profile.user_name.strip().casefold()
            if name in names:
                problems.append(
                    f"{key}: user name duplicates {names[name]}")
            names[name] = key
        return problems

    def sessions_for_key(self, key: str) -> SyntheticSession:
        user = self._by_key[key]
        profile = SyntheticProfile(**user["profile"])
        return SyntheticSession(
            session_id=key, user_id=key, profile=profile,
            interactions=[
                SyntheticTrialData(
                    profile=profile,
                    task_context=SyntheticTaskContext(**i["task_context"]),
                    follow_up_query=i["follow_up_query"],
                    plausible_actions=list(i.get("plausible_actions") or []),
                    user_id=key, session_id=key, interaction_index=n,
                )
                for n, i in enumerate(user["interactions"])
            ],
        )


# --------------------------------------------------------------------------
# Generation
# --------------------------------------------------------------------------
def _cerebrum_commit() -> Optional[str]:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=os.path.dirname(os.path.abspath(__file__)),
            stderr=subprocess.DEVNULL, text=True).strip()
    except Exception:
        return None


def build_dataset(
    sessions: List[SyntheticSession],
    *,
    name: str,
    generator_model: Optional[str],
    interactions: int,
    dev: int,
    test: int,
    generation: Optional[Dict[str, Any]] = None,
    created_at: Optional[str] = None,
    cerebrum_commit: Optional[str] = None,
) -> Dict[str, Any]:
    """Assemble the dataset object (with split, stats and hash) from
    already-validated sessions."""
    users = [
        session_to_user(user_key_for(i, s.profile.user_name), s)
        for i, s in enumerate(sessions)
    ]
    data: Dict[str, Any] = {
        "name": name,
        "format_version": FORMAT_VERSION,
        "generator_model": generator_model,
        "created_at": created_at or datetime.now(timezone.utc).isoformat(),
        "cerebrum_commit": cerebrum_commit,
        "interactions_per_user": interactions,
        "users": users,
        "splits": split_users([u["user_key"] for u in users], dev, test),
        "validation": validation_stats(users),
        "generation": generation or {},
    }
    data["sha256"] = content_sha256(data)
    return data


def generate_sessions(
    make_session: Callable[[int, int], SyntheticSession],
    users: int,
    interactions: int,
    *,
    max_attempts: int = 6,
    workers: int = 4,
    progress: Optional[Callable[[str], None]] = None,
) -> Tuple[List[SyntheticSession], Dict[str, Any]]:
    """Generate ``users`` valid sessions with distinct user names.

    ``make_session(seed_index, interactions)`` produces one candidate
    (``SyntheticDataGenerator.generate_session``). A candidate that
    raises, fails ``validate_session`` or repeats an accepted user name
    is discarded and regenerated with a new seed index, up to
    ``max_attempts`` per user slot.

    Returns:
        ``(sessions, generation_report)``.
    """
    say = progress or (lambda message: None)
    accepted: Dict[int, SyntheticSession] = {}
    names: Dict[str, int] = {}
    reasons: Dict[str, int] = {}
    attempts = failures = 0

    def _attempt(slot: int, attempt: int):
        # A different seed index per retry nudges the profile prompt.
        seed_index = slot + attempt * 1000
        try:
            return slot, attempt, make_session(seed_index, interactions), None
        except Exception as e:  # generation / JSON / schema failure
            return slot, attempt, None, f"generation error: {type(e).__name__}"

    pending = [(slot, 0) for slot in range(users)]
    while pending:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            done = [f.result() for f in as_completed(
                [pool.submit(_attempt, s, a) for s, a in pending])]
        pending = []
        for slot, attempt, session, error in sorted(
                done, key=lambda d: d[0]):
            attempts += 1
            problems = [error] if error else validate_session(session)
            if not problems:
                name = session.profile.user_name.strip().casefold()
                if name in names:
                    problems = ["duplicate user name"]
            if not problems:
                names[name] = slot
                accepted[slot] = session
                say(f"user {slot}: ok ({session.profile.user_name}, "
                    f"attempt {attempt + 1})")
                continue
            failures += 1
            for problem in problems:
                reason = re.sub(r"^interaction \d+: ", "", problem)
                reasons[reason] = reasons.get(reason, 0) + 1
            say(f"user {slot}: attempt {attempt + 1} rejected "
                f"({problems[0]})")
            if attempt + 1 >= max_attempts:
                raise DatasetError(
                    f"user {slot}: no valid session after {max_attempts} "
                    f"attempts (last: {problems[0]})")
            pending.append((slot, attempt + 1))

    report = {
        "attempts": attempts,
        "failures": failures,
        "failure_reasons": dict(sorted(reasons.items())),
    }
    return [accepted[slot] for slot in range(users)], report


def write_dataset(data: Dict[str, Any], path: str) -> int:
    """Write the dataset file; returns its size in bytes."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1, ensure_ascii=False)
        fh.write("\n")
    return os.path.getsize(path)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def _cmd_generate(args: argparse.Namespace) -> int:
    from benchmarks.shared_memory.run_evaluation import _parse_model_arg
    from benchmarks.shared_memory.synth import SyntheticDataGenerator

    dev = args.dev if args.dev is not None else args.users // 2
    test = args.test if args.test is not None else args.users - dev
    if dev + test > args.users:
        print("error: --dev + --test exceeds --users", file=sys.stderr)
        return 2

    generator = SyntheticDataGenerator(
        llms=_parse_model_arg(args.generator_model), run_id="dataset")
    if args.kernel_url:
        generator.kernel_url = args.kernel_url
    try:
        sessions, report = generate_sessions(
            generator.generate_session, args.users, args.interactions,
            max_attempts=args.max_attempts, workers=args.workers,
            progress=lambda m: print(m, flush=True))
    except DatasetError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    name = args.name or os.path.splitext(os.path.basename(args.out))[0]
    data = build_dataset(
        sessions, name=name, generator_model=args.generator_model,
        interactions=args.interactions, dev=dev, test=test,
        generation=report, cerebrum_commit=_cerebrum_commit())
    size = write_dataset(data, args.out)
    # Reload through the verifying loader before reporting success.
    problems = BenchmarkDataset.load(args.out).problems()
    print(json.dumps({
        "out": args.out, "bytes": size, "sha256": data["sha256"],
        "generation": report, "validation": data["validation"],
        "splits": {k: len(v) for k, v in data["splits"].items()},
        "problems": problems,
    }, indent=2))
    return 1 if problems else 0


def _cmd_validate(args: argparse.Namespace) -> int:
    try:
        dataset = BenchmarkDataset.load(args.path)
    except (DatasetError, OSError, json.JSONDecodeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    problems = dataset.problems()
    print(json.dumps({
        "path": args.path,
        "name": dataset.data.get("name"),
        "bytes": os.path.getsize(args.path),
        "sha256": dataset.sha256,
        "generator_model": dataset.data.get("generator_model"),
        "created_at": dataset.data.get("created_at"),
        "splits": {k: len(v) for k, v in dataset.data["splits"].items()},
        "validation": validation_stats(dataset.data["users"]),
        "generation": dataset.data.get("generation"),
        "problems": problems,
    }, indent=2))
    return 1 if problems else 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Fixed benchmark dataset for the shared-memory harness.")
    sub = parser.add_subparsers(dest="command", required=True)

    gen = sub.add_parser("generate", help="generate a dataset file")
    gen.add_argument("--users", type=int, required=True)
    gen.add_argument("--interactions", type=int, required=True)
    gen.add_argument("--generator-model", required=True,
                     help="name:backend, e.g. gpt-4o:azure")
    gen.add_argument("--out", required=True)
    gen.add_argument("--name", default=None,
                     help="dataset name (default: the file's base name)")
    gen.add_argument("--dev", type=int, default=None,
                     help="dev users (default: half)")
    gen.add_argument("--test", type=int, default=None,
                     help="test users (default: the rest)")
    gen.add_argument("--max-attempts", type=int, default=6,
                     help="attempts per user before giving up")
    gen.add_argument("--workers", type=int, default=4,
                     help="users generated in parallel")
    gen.add_argument("--kernel-url", default=None)
    gen.set_defaults(func=_cmd_generate)

    val = sub.add_parser("validate", help="verify and describe a file")
    val.add_argument("path")
    val.set_defaults(func=_cmd_validate)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(level=logging.WARNING)
    args = build_arg_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
