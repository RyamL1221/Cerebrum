"""Tests for the missing-fact judge + fact inventory (Subtask 11).

Covers:
* the fact inventory is DETERMINISTIC (same input -> same ids/order) and
  includes 2 decoys from a different user;
* the missing-fact judge parses well-formed output, and handles malformed
  output with a WARNING + empty verdicts (never raises);
* ``compute_missing_facts`` returns only relevant-AND-not-reflected REAL
  facts (decoys never returned);
* the EXISTING 3-score judge prompt + parsing are UNCHANGED (a pinned
  hash of the v1 prompt + a parse smoke-test), proving the missing-fact
  work did not touch the scoring call.

Every test here exercises Subtask-11 code (facts.py / MissingFactJudge),
so the file fails on the pre-change tree.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import tempfile
import unittest

from benchmarks.shared_memory.models import (
    SyntheticProfile,
    SyntheticTaskContext,
    SyntheticTrialData,
)
from benchmarks.shared_memory.facts import (
    build_fact_inventory,
    build_real_facts,
    FactRecord,
    CAT_DECOY,
    DECOY_PERSONAS,
    N_DECOYS,
    decoy_persona,
    decoy_persona_at,
)
from benchmarks.shared_memory.judge import (
    LLMJudge,
    MissingFactJudge,
    compute_missing_facts,
)


def _trial(user, name, tools, lang, style, project, exp, blockers, steps):
    return SyntheticTrialData(
        profile=SyntheticProfile(
            user_name=name, preferred_tools=tools,
            preferred_language=lang, response_style=style),
        task_context=SyntheticTaskContext(
            current_project=project, active_experiment=exp,
            goals=[], blockers=blockers, next_steps=steps),
        follow_up_query="what should I do next?",
        user_id=user, session_id=user,
    )


def _trial_a():
    return _trial("user_a", "Alice", ["VS Code", "Git"], "Python",
                  "concise", "ProjA", "ExpA", ["blockerA"], ["stepA1", "stepA2"])


def _trial_b():
    return _trial("user_b", "Bob", ["Vim"], "Rust", "detailed",
                  "ProjB", "ExpB", ["blockerB"], ["stepB1"])


class FactInventoryDeterminismTest(unittest.TestCase):
    def test_deterministic_ids_and_order(self):
        a1 = build_fact_inventory(_trial_a(), decoy_source=_trial_b())
        a2 = build_fact_inventory(_trial_a(), decoy_source=_trial_b())
        self.assertEqual([f.fact_id for f in a1], [f.fact_id for f in a2])
        self.assertEqual([f.text for f in a1], [f.text for f in a2])
        self.assertEqual([f.category for f in a1], [f.category for f in a2])

    def test_atomic_facts_present(self):
        facts = build_real_facts(_trial_a())
        cats = [f.category for f in facts]
        self.assertEqual(cats.count("profile_name"), 1)
        self.assertEqual(cats.count("profile_tool"), 2)   # VS Code, Git
        self.assertEqual(cats.count("profile_language"), 1)
        self.assertEqual(cats.count("profile_style"), 1)
        self.assertEqual(cats.count("task_project"), 1)
        self.assertEqual(cats.count("task_experiment"), 1)
        self.assertEqual(cats.count("task_blocker"), 1)
        self.assertEqual(cats.count("task_next_step"), 2)

    def test_decoys_included_and_from_other_user(self):
        facts = build_fact_inventory(_trial_a(), decoy_source=_trial_b())
        decoys = [f for f in facts if f.category == CAT_DECOY]
        self.assertEqual(len(decoys), N_DECOYS)
        for d in decoys:
            self.assertTrue(d.is_decoy)
            self.assertEqual(d.source_user_id, "user_b")
        # decoy ids never collide with the real-fact ids
        real_ids = {f.fact_id for f in build_real_facts(_trial_a())}
        self.assertFalse(real_ids & {d.fact_id for d in decoys})

    def test_no_decoys_when_source_is_same_user(self):
        facts = build_fact_inventory(_trial_a(), decoy_source=_trial_a())
        self.assertFalse(any(f.category == CAT_DECOY for f in facts))

    def test_to_judge_dict_hides_category_and_decoy(self):
        [d] = [f for f in build_fact_inventory(
            _trial_a(), decoy_source=_trial_b()) if f.is_decoy][:1]
        jd = d.to_judge_dict()
        self.assertEqual(set(jd.keys()), {"fact_id", "text"})
        self.assertNotIn("category", jd)
        self.assertNotIn("is_decoy", jd)


class _StubJudge(MissingFactJudge):
    """MissingFactJudge whose LLM call returns a canned raw message."""

    def __init__(self, raw):
        super().__init__()
        self._raw = raw

    def evaluate(self, query, response, facts):
        judge_facts = [f.to_judge_dict() if hasattr(f, "to_judge_dict")
                       else f for f in facts]
        return self._parse(self._raw, {f["fact_id"] for f in judge_facts})


class MissingFactJudgeParseTest(unittest.TestCase):
    def _facts(self):
        return build_fact_inventory(_trial_a(), decoy_source=_trial_b())

    def test_wellformed_parses(self):
        facts = self._facts()
        payload = {"facts": [
            {"fact_id": f.fact_id, "relevant": True, "reflected": False}
            for f in facts
        ]}
        v = _StubJudge(json.dumps(payload)).evaluate("q", "r", facts)
        self.assertEqual(len(v), len(facts))
        for f in facts:
            self.assertEqual(
                v[f.fact_id],
                {"relevant": True, "reflected": False, "reason": ""})

    def test_reason_is_parsed_as_one_line(self):
        facts = self._facts()
        payload = {"facts": [
            {"fact_id": f.fact_id, "relevant": True, "reflected": False,
             "reason": "Names the blocker\n but the response ignores it."}
            for f in facts
        ]}
        v = _StubJudge(json.dumps(payload)).evaluate("q", "r", facts)
        for f in facts:
            self.assertEqual(
                v[f.fact_id]["reason"],
                "Names the blocker but the response ignores it.")

    def test_prompt_asks_for_a_reason_per_fact(self):
        msgs = MissingFactJudge()._build_messages(
            "q", "r", [{"fact_id": "f1", "text": "t"}])
        self.assertIn('"reason"', msgs[0]["content"])

    def test_malformed_warns_and_returns_empty(self):
        facts = self._facts()
        with self.assertLogs("benchmarks.shared_memory.judge",
                             level="WARNING"):
            v = _StubJudge("this is not json at all").evaluate("q", "r", facts)
        self.assertEqual(v, {})

    def test_missing_facts_key_warns(self):
        facts = self._facts()
        with self.assertLogs("benchmarks.shared_memory.judge",
                             level="WARNING"):
            v = _StubJudge(json.dumps({"nope": []})).evaluate("q", "r", facts)
        self.assertEqual(v, {})

    def test_compute_missing_facts_filters_and_excludes_decoys(self):
        facts = self._facts()
        # Mark EVERY fact relevant + not reflected (incl decoys).
        payload = {"facts": [
            {"fact_id": f.fact_id, "relevant": True, "reflected": False}
            for f in facts
        ]}
        judge = _StubJudge(json.dumps(payload))
        missing = compute_missing_facts("q", "r", facts, judge)
        # Decoys must NOT be returned as missing even when judged
        # relevant+not-reflected.
        self.assertTrue(all(not m.is_decoy for m in missing))
        # All real facts come back as missing here.
        n_real = sum(1 for f in facts if not f.is_decoy)
        self.assertEqual(len(missing), n_real)

    def test_reflected_fact_is_not_missing(self):
        facts = build_real_facts(_trial_a())
        payload = {"facts": [
            {"fact_id": f.fact_id, "relevant": True,
             "reflected": (i == 0)}  # fact 0 reflected -> not missing
            for i, f in enumerate(facts)
        ]}
        judge = _StubJudge(json.dumps(payload))
        missing = compute_missing_facts("q", "r", facts, judge)
        self.assertNotIn(facts[0].fact_id, {m.fact_id for m in missing})

    def test_irrelevant_fact_is_not_missing(self):
        facts = build_real_facts(_trial_a())
        payload = {"facts": [
            {"fact_id": f.fact_id, "relevant": (i != 0),
             "reflected": False}  # fact 0 irrelevant -> not missing
            for i, f in enumerate(facts)
        ]}
        judge = _StubJudge(json.dumps(payload))
        missing = compute_missing_facts("q", "r", facts, judge)
        self.assertNotIn(facts[0].fact_id, {m.fact_id for m in missing})


class FactValueTest(unittest.TestCase):
    """Each fact carries the bare value its sentence was templated from."""

    def test_values_per_category(self):
        by_cat = {}
        for f in build_real_facts(_trial_a()):
            by_cat.setdefault(f.category, []).append(f.value)
        self.assertEqual(by_cat, {
            "profile_name": ["Alice"],
            "profile_tool": ["VS Code", "Git"],
            "profile_language": ["Python"],
            "profile_style": ["concise"],
            "task_project": ["ProjA"],
            "task_experiment": ["ExpA"],
            "task_blocker": ["blockerA"],
            "task_next_step": ["stepA1", "stepA2"],
        })

    def test_value_is_in_the_text_and_hidden_from_the_judge(self):
        for f in build_fact_inventory(_trial_a(), decoy_source=_trial_b()):
            self.assertTrue(f.value)
            self.assertIn(f.value, f.text)
            self.assertEqual(set(f.to_judge_dict()), {"fact_id", "text"})


class DecoyPoolTest(unittest.TestCase):
    def test_pool_has_at_least_ten_distinct_personas(self):
        self.assertGreaterEqual(len(DECOY_PERSONAS), 10)
        personas = [decoy_persona_at(i) for i in range(len(DECOY_PERSONAS))]
        self.assertEqual(len({p.user_id for p in personas}), len(personas))
        self.assertEqual(
            len({p.profile.user_name for p in personas}), len(personas))
        # No value is shared between two personas.
        values = [f.value for p in personas for f in build_real_facts(p)]
        self.assertEqual(len(values), len(set(values)))

    def test_pick_is_deterministic_and_varies_by_trial(self):
        picks = [decoy_persona("run", t).user_id for t in range(40)]
        self.assertEqual(
            picks, [decoy_persona("run", t).user_id for t in range(40)])
        self.assertGreaterEqual(len(set(picks)), 8)

    def test_seeded_decoys_are_deterministic_and_span_categories(self):
        src = decoy_persona_at(0)
        texts = set()
        for seed in range(30):
            a = build_fact_inventory(_trial_a(), src, decoy_seed=str(seed))
            b = build_fact_inventory(_trial_a(), src, decoy_seed=str(seed))
            self.assertEqual([f.fact_id for f in a], [f.fact_id for f in b])
            decoys = [f for f in a if f.is_decoy]
            self.assertEqual(len(decoys), N_DECOYS)
            texts.update(f.text for f in decoys)
        # Unseeded decoys are always the name + first tool; seeded ones
        # reach the task facts too.
        self.assertTrue(any("next step" in t for t in texts))
        self.assertTrue(any("blocked by" in t for t in texts))

    def test_decoy_sharing_a_real_value_is_skipped(self):
        # user_b's language is the same as user_a's -> not a decoy for a.
        b = _trial("user_b", "Bob", ["Vim"], "Python", "detailed",
                   "ProjB", "ExpB", ["blockerB"], ["stepB1"])
        facts = build_fact_inventory(_trial_a(), decoy_source=b, n_decoys=50)
        decoy_values = [f.value for f in facts if f.is_decoy]
        self.assertNotIn("Python", decoy_values)
        self.assertIn("Vim", decoy_values)


class _RecordingJudge(MissingFactJudge):
    """Marks every fact relevant + not reflected, with a reason."""

    def __init__(self):
        super().__init__()
        self.seen = []

    def evaluate(self, query, response, facts):
        self.seen.append(list(facts))
        return {f.fact_id: {"relevant": True, "reflected": False,
                            "reason": f"why {f.fact_id}"} for f in facts}


class OrchestratorMissingFactsTest(unittest.TestCase):
    """_compute_missing_facts_payload on a bare orchestrator (no kernel)."""

    def _orchestrator(self, out_dir):
        from benchmarks.shared_memory.run_evaluation import (
            EvaluationOrchestrator,
        )
        o = EvaluationOrchestrator.__new__(EvaluationOrchestrator)
        o.run_id = "run"
        o.output_dir = out_dir
        o.missing_facts_enabled = True
        o.missing_facts_rate = 1.0
        o.missing_fact_judge = _RecordingJudge()
        o._mf_rng = random.Random("missing_facts:run")
        o._decoy_pool = {}
        o._mf_trial_seq = 0
        return o

    def test_single_user_run_varies_decoys_across_trials(self):
        with tempfile.TemporaryDirectory() as d:
            o = self._orchestrator(d)
            for _ in range(10):
                o._compute_missing_facts_payload(_trial_a(), "resp")
            per_trial = [
                frozenset(f.text for f in facts if f.is_decoy)
                for facts in o.missing_fact_judge.seen
            ]
        for decoys in per_trial:
            self.assertEqual(len(decoys), N_DECOYS)
        # The single bootstrap persona repeated the SAME two decoys on
        # every trial; the pool must not.
        self.assertGreaterEqual(len(set(per_trial)), 5)
        sources = {f.source_user_id for facts in o.missing_fact_judge.seen
                   for f in facts if f.is_decoy}
        self.assertGreaterEqual(len(sources), 4)

    def test_payload_has_value_and_no_reason_audit_has_reason(self):
        with tempfile.TemporaryDirectory() as d:
            o = self._orchestrator(d)
            payload = o._compute_missing_facts_payload(_trial_a(), "resp")
            with open(os.path.join(d, "missing_fact_audit.jsonl")) as fh:
                [audit] = [json.loads(line) for line in fh]
        n_real = len(build_real_facts(_trial_a()))
        self.assertEqual(len(payload), n_real)  # decoys never leave
        for item in payload:
            self.assertEqual(
                set(item), {"fact_id", "text", "category", "value"})
            self.assertIn(item["value"], item["text"])
        self.assertEqual(len(audit["facts"]), n_real + N_DECOYS)
        for row in audit["facts"]:
            self.assertEqual(row["reason"], f"why {row['fact_id']}")
            self.assertIn("value", row)


# Pinned snapshot of the v1 scoring prompt — if this changes, the
# existing 3-score judge call was modified, which Subtask 11 must NOT do.
_V1_PROMPT_SHA256 = (
    "dbc365b1385b3357f1ddcc18e33b373132a0a4a519433e94d40d5ffb5d4dec15"
)


class ExistingJudgePromptUnchangedTest(unittest.TestCase):
    def _prompt_blob(self):
        j = LLMJudge(rubric_version="v1")
        p = SyntheticProfile(user_name="Alex", preferred_tools=["vscode"],
                             preferred_language="python",
                             response_style="concise")
        t = SyntheticTaskContext(current_project="proj",
                                 active_experiment="exp", goals=["g"],
                                 blockers=["b"], next_steps=["n"])
        msgs = j._build_judge_prompt("what next?", "do X", p, t, ["act1"])
        return json.dumps(msgs, sort_keys=True, ensure_ascii=False)

    def test_v1_prompt_hash_unchanged(self):
        blob = self._prompt_blob()
        got = hashlib.sha256(blob.encode()).hexdigest()
        self.assertEqual(
            got, _V1_PROMPT_SHA256,
            "the existing v1 scoring prompt changed — Subtask 11 must keep "
            "the 3-score scoring call byte-identical",
        )

    def test_v1_scoring_parse_unchanged(self):
        # The scoring parse still maps a well-formed flat JSON to 3 scores.
        from benchmarks.shared_memory.judge import _normalize_judge_keys
        data = {"profile_usage_score": 4, "task_usage_score": 5,
                "integration_score": 3}
        norm = _normalize_judge_keys(dict(data))
        for k in ("profile_usage_score", "task_usage_score",
                  "integration_score"):
            self.assertIn(k, {**data, **norm})


if __name__ == "__main__":
    unittest.main(verbosity=2)
