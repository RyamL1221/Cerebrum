"""Deterministic fact inventory for the missing-fact judge (Subtask 11).

From a trial's synthetic ground truth, produce an ordered list of ATOMIC
facts, each with a STABLE id and a category. The missing-fact judge
(``judge.py``) scores each fact for relevance + reflection; the AIOS-side
attribution then assigns a loss category to the facts the response
missed.

Fact categories (``FactRecord.category``):

* ``profile_name`` — the user's name
* ``profile_tool`` — one preferred tool (one fact per tool)
* ``profile_language`` — the preferred programming language
* ``profile_style`` — the preferred response style
* ``task_project`` — the current project
* ``task_experiment`` — the active experiment
* ``task_blocker`` — one blocker (one fact per blocker)
* ``task_next_step`` — one next step (one fact per next step)
* ``decoy`` — a planted fact from a DIFFERENT user's ground truth, used
  to measure the judge's false-relevance rate. Decoys are mixed into the
  list unmarked (the ``is_decoy`` flag is for the harness/analysis only;
  it is NOT sent to the judge).

Determinism contract: for the same ``SyntheticTrialData`` (and the same
decoy-source profile), ``build_fact_inventory`` returns the same facts,
with the same ids, in the same order, every time. IDs are derived from a
stable short hash of ``(user_id, category, ordinal, text)`` so they are
reproducible across processes and independent of dict ordering.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import List, Optional

from benchmarks.shared_memory.models import (
    SyntheticProfile,
    SyntheticTaskContext,
    SyntheticTrialData,
)

# Category constants (the authoritative set).
CAT_NAME = "profile_name"
CAT_TOOL = "profile_tool"
CAT_LANGUAGE = "profile_language"
CAT_STYLE = "profile_style"
CAT_PROJECT = "task_project"
CAT_EXPERIMENT = "task_experiment"
CAT_BLOCKER = "task_blocker"
CAT_NEXT_STEP = "task_next_step"
CAT_DECOY = "decoy"

REAL_CATEGORIES = (
    CAT_NAME, CAT_TOOL, CAT_LANGUAGE, CAT_STYLE,
    CAT_PROJECT, CAT_EXPERIMENT, CAT_BLOCKER, CAT_NEXT_STEP,
)
ALL_CATEGORIES = REAL_CATEGORIES + (CAT_DECOY,)

# Number of decoy facts planted per trial.
N_DECOYS = 2


@dataclass
class FactRecord:
    """One atomic fact about the user.

    ``fact_id`` is stable across runs. ``text`` is a natural-language
    rendering suitable to show the judge. ``category`` is one of the
    constants above. ``is_decoy`` marks a planted cross-user fact — used
    only by the harness/analysis, NEVER shown to or revealed to the judge
    (decoys are mixed in unmarked).
    """

    fact_id: str
    text: str
    category: str
    is_decoy: bool = False
    # The user_id this fact's SOURCE ground truth belongs to (the trial's
    # user for real facts; the decoy source for decoys). Analysis only.
    source_user_id: str = ""

    def to_judge_dict(self) -> dict:
        """The fields sent to the judge — id + text ONLY (no category, no
        decoy flag, so the judge cannot tell reals from decoys)."""
        return {"fact_id": self.fact_id, "text": self.text}


def _fact_id(user_id: str, category: str, ordinal: int, text: str) -> str:
    """Deterministic short id from stable inputs."""
    raw = f"{user_id}|{category}|{ordinal}|{text}".encode("utf-8")
    return "f_" + hashlib.sha1(raw).hexdigest()[:12]


def _norm(s: Optional[str]) -> str:
    return (s or "").strip()


def _profile_facts(user_id: str, profile: SyntheticProfile,
                   decoy: bool = False) -> List[FactRecord]:
    """Atomic profile facts in a fixed order: name, each tool (list
    order), language, style. Empty strings are skipped."""
    facts: List[FactRecord] = []

    def add(category, ordinal, text):
        text = _norm(text)
        if not text:
            return
        facts.append(FactRecord(
            fact_id=_fact_id(user_id, category, ordinal, text),
            text=text, category=CAT_DECOY if decoy else category,
            is_decoy=decoy, source_user_id=user_id,
        ))

    add(CAT_NAME, 0, f"The user's name is {profile.user_name}.")
    for i, tool in enumerate(profile.preferred_tools or []):
        add(CAT_TOOL, i, f"The user prefers the tool {tool}.")
    add(CAT_LANGUAGE, 0,
        f"The user's preferred programming language is "
        f"{profile.preferred_language}.")
    add(CAT_STYLE, 0,
        f"The user prefers a {profile.response_style} response style.")
    return facts


def _task_facts(user_id: str, task: SyntheticTaskContext,
               decoy: bool = False) -> List[FactRecord]:
    """Atomic task-context facts in a fixed order: current project,
    active experiment, each blocker (list order), each next step (list
    order). ``goals`` is intentionally NOT inventoried (per the Subtask-11
    fact list)."""
    facts: List[FactRecord] = []

    def add(category, ordinal, text):
        text = _norm(text)
        if not text:
            return
        facts.append(FactRecord(
            fact_id=_fact_id(user_id, category, ordinal, text),
            text=text, category=CAT_DECOY if decoy else category,
            is_decoy=decoy, source_user_id=user_id,
        ))

    add(CAT_PROJECT, 0, f"The user's current project is "
                        f"{task.current_project}.")
    add(CAT_EXPERIMENT, 0, f"The user's active experiment is "
                           f"{task.active_experiment}.")
    for i, blocker in enumerate(task.blockers or []):
        add(CAT_BLOCKER, i, f"The user is blocked by: {blocker}")
    for i, step in enumerate(task.next_steps or []):
        add(CAT_NEXT_STEP, i, f"The user's next step is: {step}")
    return facts


def build_real_facts(trial: SyntheticTrialData) -> List[FactRecord]:
    """The real (non-decoy) atomic facts for a trial, in a fixed order."""
    uid = trial.user_id or trial.session_id or ""
    return (_profile_facts(uid, trial.profile)
            + _task_facts(uid, trial.task_context))


def build_decoy_facts(
    decoy_source: SyntheticTrialData, trial_user_id: str,
    n: int = N_DECOYS,
) -> List[FactRecord]:
    """Up to ``n`` decoy facts drawn deterministically from a DIFFERENT
    user's ground truth (``decoy_source``). The decoy facts are rendered
    exactly like real facts but carry ``category=decoy`` / ``is_decoy``.

    Determinism: we take the first ``n`` facts of the decoy source's own
    inventory order (profile then task), which is itself deterministic.
    The ids are re-derived under the DECOY source's user id so they are
    stable and never collide with the trial's real-fact ids.
    """
    src_uid = decoy_source.user_id or decoy_source.session_id or ""
    pool = (_profile_facts(src_uid, decoy_source.profile, decoy=True)
            + _task_facts(src_uid, decoy_source.task_context, decoy=True))
    return pool[:n]


def build_fact_inventory(
    trial: SyntheticTrialData,
    decoy_source: Optional[SyntheticTrialData] = None,
    n_decoys: int = N_DECOYS,
) -> List[FactRecord]:
    """Full ordered inventory for a trial: real facts followed by decoys.

    ``decoy_source`` is another trial's data (a DIFFERENT user). When it
    is ``None`` or shares the trial's user id, no decoys are added (a
    caller without a distinct source simply gets the real facts).

    The order is deterministic: real facts first (profile then task,
    each in list order), then decoys. The returned list is what the
    harness shuffles-or-not before sending to the judge; this function
    does NOT shuffle (determinism is the contract).
    """
    facts = build_real_facts(trial)
    if decoy_source is not None:
        trial_uid = trial.user_id or trial.session_id or ""
        src_uid = decoy_source.user_id or decoy_source.session_id or ""
        if src_uid and src_uid != trial_uid:
            facts = facts + build_decoy_facts(
                decoy_source, trial_uid, n=n_decoys)
    return facts
