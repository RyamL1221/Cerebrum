"""The LongMemEval schedule (NeurIPS Subtask 21, decision 9): the
committed file is the generator's output, the pilot's design holds per
30 questions of a type, the calibration has no H = 2 row, and the
predictions follow the pre-registered rules."""
import collections
import json

import pytest

from benchmarks.shared_memory import longmemeval as lme
from benchmarks.shared_memory import lme_schedule as sched
from cerebrum.example.agents.variants import CONSUMER, VARIANT_CODES


@pytest.fixture(scope="module")
def committed():
    return json.loads(sched.PATH.read_text())


def _records():
    """Records shaped like the derived file's, without the source."""
    trials = json.loads(sched.PATH.read_text())["trials"]
    return [{"question_id": t["question_id"], "role": t["role"],
             "question_type": t["question_type"],
             "evidence_writers": t["evidence_writers"],
             "sessions": [{"writer": {v: k for k, v in
                                      sched.LETTER.items()}[c]}
                          for c in t["writers"]]}
            for t in trials]


def test_committed_file_is_the_generators_output():
    assert sched.dumps(sched.generate(_records())) == \
        sched.PATH.read_text()


@pytest.mark.skipif(not lme.DERIVED.exists(),
                    reason="the derived file is not built")
def test_committed_file_matches_the_derived_file():
    assert sched.dumps(sched.generate()) == sched.PATH.read_text()


def test_every_block_has_the_pilots_balance(committed):
    level2 = committed["levels"]["2"]
    trials = committed["trials"]
    groups = collections.defaultdict(list)
    for t in trials:
        if t["role"] != "calibration":
            groups[(t["role"], t["question_type"])].append(t["trial"])
    blocks = [ix[k:k + 30] for ix in groups.values()
              for k in range(0, len(ix), 30)]
    assert len(blocks) == 8
    for block in blocks:
        rows = [level2[i] for i in block]
        strata = collections.Counter(r["stratum"] for r in rows)
        assert strata == {"writer_only": 15, "one_of_each": 15}
        slot = collections.Counter(
            (a if a == CONSUMER else "writer", c)
            for r in rows for a, c in r["variants"].items())
        for code in VARIANT_CODES:
            assert slot[(CONSUMER, code)] == 3
            assert slot[("writer", code)] == 9
        for r in rows:
            v = r["variants"]
            assert "calendar_agent" not in v
            c = v.get(CONSUMER)
            writers = [x for a, x in v.items() if a != CONSUMER]
            if c in ("V2", "V4"):
                assert "V5" not in writers
            if c == "V3":
                assert set(writers) <= {"V1", "V3"}


def test_calibration_has_no_h2_row(committed, tmp_path):
    p = tmp_path / "s.json"
    p.write_text(json.dumps(committed))
    s = sched.LmeSchedule(p)
    cal = [t["trial"] for t in committed["trials"]
           if t["role"] == "calibration"]
    assert len(cal) == 40
    for i in cal:
        assert committed["levels"]["2"][i] is None
        assert s.variants(0, i) == {}
        with pytest.raises(ValueError):
            s.variants(2, i)
    with pytest.raises(ValueError):
        s.variants(1, 0)


def test_writers_follow_the_split(committed):
    for t in committed["trials"]:
        assert t["writers"] == "".join(
            "PTC"[j % 3] for j in range(len(t["writers"])))


def test_predictions():
    rec = {"evidence_writers": ["profile_agent", "task_agent"]}
    p = sched.predict(rec, {"profile_agent": "V1", "task_agent": "V3"})
    assert p["kernel_lost"] and p["replicated_lost"]
    assert not p["kernel_keeps_replicated_loses"]
    p = sched.predict(rec, {"profile_agent": "V2", "task_agent": "V3"})
    assert not p["kernel_lost"] and p["kernel_keeps_replicated_loses"]
    p = sched.predict(rec, {"profile_agent": "V2"})
    assert not p["replicated_lost"]  # task_agent's rows stay
    p = sched.predict({"evidence_writers": ["calendar_agent"]},
                      {CONSUMER: "V2", "profile_agent": "V1"})
    assert p["kernel_keeps_replicated_loses"] and not p["native_leak"]
    p = sched.predict({"evidence_writers": ["calendar_agent"]},
                      {CONSUMER: "V3", "task_agent": "V1"})
    assert p["native_leak"] and not p["replicated_lost"]
    p = sched.predict({"evidence_writers": ["calendar_agent"]},
                      {CONSUMER: "V4", "task_agent": "V1"})
    assert p["replicated_maybe_lost"]


def test_functional_check_covers_every_variant(committed):
    fc = committed["functional_check"]
    assert len(fc) == 8
    types = collections.Counter(
        committed["trials"][i]["question_type"] for i in fc)
    assert set(types.values()) == {2}
    assert all(committed["trials"][i]["role"] == "scored" for i in fc)
    assert sched._covers([committed["levels"]["2"][i] for i in fc])
