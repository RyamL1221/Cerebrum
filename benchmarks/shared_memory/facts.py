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
import random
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

# Fixed synthetic personas decoys are drawn from when a run has no OTHER
# real user to borrow facts from (single-user runs). A pool, not one
# persona, so the same two decoys do not repeat on every trial of a run:
# the judge-reliability estimate needs varied decoys. Content is fixed
# (not model-generated) so decoys are deterministic and provably not the
# trial user's. Each tuple: (name, tools, language, style, project,
# experiment, blockers, next_steps).
DECOY_PERSONAS = (
    ("Priya Narayanan", ["Emacs", "Terraform"], "Haskell", "verbose",
     "Distributed ledger reconciliation",
     "Benchmarking BFT consensus latency",
     ["flaky testnet nodes"], ["add deterministic clock injection"]),
    ("Tomasz Kowalczyk", ["Neovim", "Bazel"], "OCaml", "terse",
     "Compiler pass for loop vectorization",
     "Measuring SIMD speedups on the Polybench suite",
     ["miscompiled reductions under -O3"],
     ["bisect the alias-analysis regression"]),
    ("Amara Okonkwo", ["RStudio", "Tableau"], "Julia", "formal",
     "Malaria incidence forecasting for district clinics",
     "Comparing hierarchical Bayesian priors",
     ["missing rainfall records for 2019"],
     ["impute rainfall from satellite data"]),
    ("Kenji Watanabe", ["Xcode", "Figma"], "Swift", "playful",
     "Offline-first hiking trail app",
     "A/B testing the map tile cache size",
     ["App Store review rejected the background location prompt"],
     ["rewrite the location permission flow"]),
    ("Lucía Fernández", ["Blender", "Perforce"], "Lua", "bullet-point",
     "Procedural terrain tool for an indie game",
     "Tuning erosion simulation step count",
     ["shader compile times on the build farm"],
     ["cache compiled shader variants"]),
    ("Dmitri Volkov", ["Wireshark", "Ansible"], "Erlang", "skeptical",
     "Carrier-grade SIP proxy migration",
     "Load testing failover between two data centers",
     ["packet loss on the lab trunk"],
     ["replace the faulty line card"]),
    ("Nomvula Dlamini", ["Stata", "LaTeX"], "Fortran", "academic",
     "Groundwater recharge model for the Limpopo basin",
     "Calibrating soil permeability coefficients",
     ["borehole logs are only on paper"],
     ["digitize the 1998 borehole survey"]),
    ("Henrik Solberg", ["KiCad", "Altium"], "VHDL", "step-by-step",
     "FPGA motor controller for a ship winch",
     "Characterizing PWM dead-time jitter",
     ["oscilloscope probe is out for calibration"],
     ["order a differential probe"]),
    ("Farida Rahimi", ["Ableton Live", "Max/MSP"], "SuperCollider",
     "poetic",
     "Generative soundtrack for a museum installation",
     "Mapping visitor motion to granular synthesis density",
     ["ceiling speakers arrive after the opening date"],
     ["rent a temporary speaker array"]),
    ("Mateus Carvalho", ["QGIS", "PostGIS"], "Scala", "data-driven",
     "Bus route optimization for Curitiba",
     "Simulating headway changes on the express corridor",
     ["ridership export is stuck with the transit agency"],
     ["file a public records request"]),
    ("Saoirse Gallagher", ["Unity", "Rider"], "Kotlin", "encouraging",
     "Sign language tutoring game",
     "Evaluating hand-pose recognition accuracy by skin tone",
     ["too few left-handed signers in the dataset"],
     ["recruit left-handed volunteers"]),
    ("Arnav Bhattacharya", ["Cadence Virtuoso", "MATLAB"], "Verilog",
     "exhaustive",
     "Low-noise amplifier for a radio telescope",
     "Sweeping bias current against noise figure",
     ["cryostat is booked until next month"],
     ["reserve a cryostat slot"]),
)


def decoy_persona(*key_parts) -> SyntheticTrialData:
    """Pick one of :data:`DECOY_PERSONAS` deterministically from
    ``key_parts`` (e.g. run id, user id, trial ordinal) and return it as a
    ``SyntheticTrialData``. Same key -> same persona, across processes.
    The persona's ``user_id`` is ``decoy_persona_<NN>`` (stable across
    runs, so its fact ids are too)."""
    raw = "|".join(str(p) for p in key_parts).encode("utf-8")
    idx = int(hashlib.sha1(raw).hexdigest(), 16) % len(DECOY_PERSONAS)
    return decoy_persona_at(idx)


def decoy_persona_at(idx: int) -> SyntheticTrialData:
    """The ``idx``-th pool persona as a ``SyntheticTrialData``."""
    (name, tools, language, style, project, experiment, blockers,
     next_steps) = DECOY_PERSONAS[idx % len(DECOY_PERSONAS)]
    uid = f"decoy_persona_{idx % len(DECOY_PERSONAS):02d}"
    return SyntheticTrialData(
        profile=SyntheticProfile(
            user_name=name, preferred_tools=list(tools),
            preferred_language=language, response_style=style),
        task_context=SyntheticTaskContext(
            current_project=project, active_experiment=experiment,
            goals=[], blockers=list(blockers), next_steps=list(next_steps)),
        follow_up_query="(decoy source)",
        user_id=uid, session_id=uid,
    )


@dataclass
class FactRecord:
    """One atomic fact about the user.

    ``fact_id`` is stable across runs. ``text`` is a natural-language
    rendering suitable to show the judge. ``value`` is the BARE value the
    sentence was templated from (e.g. "Jira", "Weather Forecasting App");
    it travels in the missing-facts payload so the AIOS-side attribution
    can match a fact against raw stored memories on the value, not only
    on the templated sentence. It is not shown to the judge. ``category`` is one of the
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
    value: str = ""
    # The fact's own category even when ``category`` is ``decoy`` (so the
    # judge's false-relevance can be broken down by fact type). Analysis
    # only.
    source_category: str = ""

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

    def add(category, ordinal, text, value):
        text = _norm(text)
        if not text:
            return
        facts.append(FactRecord(
            fact_id=_fact_id(user_id, category, ordinal, text),
            text=text, category=CAT_DECOY if decoy else category,
            is_decoy=decoy, source_user_id=user_id, value=_norm(value),
            source_category=category,
        ))

    add(CAT_NAME, 0, f"The user's name is {profile.user_name}.",
        profile.user_name)
    for i, tool in enumerate(profile.preferred_tools or []):
        add(CAT_TOOL, i, f"The user prefers the tool {tool}.", tool)
    add(CAT_LANGUAGE, 0,
        f"The user's preferred programming language is "
        f"{profile.preferred_language}.", profile.preferred_language)
    add(CAT_STYLE, 0,
        f"The user prefers a {profile.response_style} response style.",
        profile.response_style)
    return facts


def _task_facts(user_id: str, task: SyntheticTaskContext,
               decoy: bool = False) -> List[FactRecord]:
    """Atomic task-context facts in a fixed order: current project,
    active experiment, each blocker (list order), each next step (list
    order). ``goals`` is intentionally NOT inventoried (per the Subtask-11
    fact list)."""
    facts: List[FactRecord] = []

    def add(category, ordinal, text, value):
        text = _norm(text)
        if not text:
            return
        facts.append(FactRecord(
            fact_id=_fact_id(user_id, category, ordinal, text),
            text=text, category=CAT_DECOY if decoy else category,
            is_decoy=decoy, source_user_id=user_id, value=_norm(value),
            source_category=category,
        ))

    add(CAT_PROJECT, 0, f"The user's current project is "
                        f"{task.current_project}.", task.current_project)
    add(CAT_EXPERIMENT, 0, f"The user's active experiment is "
                           f"{task.active_experiment}.",
        task.active_experiment)
    for i, blocker in enumerate(task.blockers or []):
        add(CAT_BLOCKER, i, f"The user is blocked by: {blocker}", blocker)
    for i, step in enumerate(task.next_steps or []):
        add(CAT_NEXT_STEP, i, f"The user's next step is: {step}", step)
    return facts


def build_real_facts(trial: SyntheticTrialData) -> List[FactRecord]:
    """The real (non-decoy) atomic facts for a trial, in a fixed order."""
    uid = trial.user_id or trial.session_id or ""
    return (_profile_facts(uid, trial.profile)
            + _task_facts(uid, trial.task_context))


def build_decoy_facts(
    decoy_source: SyntheticTrialData, trial_user_id: str,
    n: int = N_DECOYS, seed: Optional[str] = None,
) -> List[FactRecord]:
    """Up to ``n`` decoy facts drawn deterministically from a DIFFERENT
    user's ground truth (``decoy_source``). The decoy facts are rendered
    exactly like real facts but carry ``category=decoy`` / ``is_decoy``.

    Determinism: without ``seed`` we take the first ``n`` facts of the
    decoy source's own inventory order (profile then task), which is
    itself deterministic — always the name and the first tool. With a
    ``seed`` the ``n`` facts are instead a seeded sample of the whole
    inventory, so decoys vary across fact categories from trial to trial
    while staying reproducible for the same seed.
    The ids are re-derived under the DECOY source's user id so they are
    stable and never collide with the trial's real-fact ids.
    """
    src_uid = decoy_source.user_id or decoy_source.session_id or ""
    pool = (_profile_facts(src_uid, decoy_source.profile, decoy=True)
            + _task_facts(src_uid, decoy_source.task_context, decoy=True))
    if seed is not None:
        pool = random.Random(f"decoys:{seed}").sample(pool, len(pool))
    return pool[:n]


def build_fact_inventory(
    trial: SyntheticTrialData,
    decoy_source: Optional[SyntheticTrialData] = None,
    n_decoys: int = N_DECOYS,
    decoy_seed: Optional[str] = None,
) -> List[FactRecord]:
    """Full ordered inventory for a trial: real facts followed by decoys.

    ``decoy_source`` is another trial's data (a DIFFERENT user). When it
    is ``None`` or shares the trial's user id, no decoys are added (a
    caller without a distinct source simply gets the real facts).

    ``decoy_seed`` is passed to :func:`build_decoy_facts` (a seeded sample
    of the source's facts instead of its first ``n_decoys``).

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
            # A decoy whose value the trial user really has (e.g. both
            # prefer Python) is not a decoy: skip it and take the next.
            real_values = {f.value.casefold() for f in facts if f.value}
            decoys = [
                d for d in build_decoy_facts(
                    decoy_source, trial_uid, n=10 ** 6, seed=decoy_seed)
                if d.value.casefold() not in real_values
            ]
            facts = facts + decoys[:n_decoys]
    return facts
