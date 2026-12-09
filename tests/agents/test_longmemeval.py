"""The LongMemEval converter (NeurIPS Subtask 21, R4): deterministic,
the spec's selection, cut and split, and the hash checks of build."""
import copy
import hashlib
import json
import random

import pytest

from benchmarks.shared_memory import longmemeval as lme

SIZES = {lme.SSU: 64, lme.SSP: 30, lme.KU: 72, lme.MS: 121}
PREFIX = {lme.SSU: "ssu", lme.SSP: "ssp", lme.KU: "ku", lme.MS: "ms"}


def _question(qid, qtype, n_sessions=4, seed=0):
    rng = random.Random(f"{qid}{seed}")
    sessions, ids, dates = [], [], []
    for j in range(n_sessions):
        turns = []
        for i in range(3):
            text = " ".join(f"w{rng.randrange(99)}"
                            for _ in range(rng.choice((3, 5, 8))))
            turns.append({"role": "user" if i % 2 == 0 else "assistant",
                          "content": text})
        sessions.append(turns)
        ids.append(f"{qid}_s{j}")
        dates.append(f"2023/05/{j + 1:02d} (Mon) 10:00")
    sessions[1][0]["has_answer"] = True
    sessions[2][1]["has_answer"] = True  # an assistant turn
    return {"question_id": qid, "question_type": qtype,
            "question": f"q {qid}?", "answer": f"a {qid}",
            "question_date": "2023/06/01 (Thu) 10:00",
            "haystack_session_ids": ids, "haystack_dates": dates,
            "haystack_sessions": sessions,
            "answer_session_ids": [ids[1]]}


@pytest.fixture(scope="module")
def data():
    out = []
    for t, n in SIZES.items():
        out.extend(_question(f"{PREFIX[t]}{i:03d}", t) for i in range(n))
    out.append(_question("ssu999_abs", lme.SSU))
    out.append(_question("tmp000", "temporal-reasoning"))
    return out


def test_render_is_deterministic(data):
    a = lme.render(lme.convert(data, "x"))
    b = lme.render(lme.convert(copy.deepcopy(data), "x"))
    shuffled = list(data)
    random.Random(3).shuffle(shuffled)
    c = lme.render(lme.convert(shuffled, "x"))
    assert a == b == c


def test_selection_roles_and_counts(data):
    sel = lme.select(data)
    assert len(sel) == 210 + 40 + 30
    roles = [r for r, _t, _q in sel]
    assert roles.count("scored") == 210
    assert roles.count("calibration") == 40
    assert roles.count("extension") == 30
    assert len({q for _r, _t, q in sel}) == len(sel)
    assert not any(q.endswith("_abs") for _r, _t, q in sel)
    sh = lme.shuffles(data)
    cal = [q for r, t, q in sel if r == "calibration" and t == lme.MS]
    assert cal == sh[lme.MS][60:84]
    ext = [q for r, _t, q in sel if r == "extension"]
    assert ext == sh[lme.MS][84:114]


def test_selection_refuses_a_short_type(data):
    short = [q for q in data if q["question_id"] != "ku000"]
    with pytest.raises(lme.SourceError):
        lme.select(short)


def test_convert_refuses_a_repeated_id(data):
    with pytest.raises(lme.SourceError):
        lme.convert(data + [copy.deepcopy(data[0])], "x")


def test_cut_keeps_text_up_to_the_300th_word():
    text = "a  b\n" + " ".join(f"x{i}" for i in range(400))
    out, was_cut = lme.cut(text)
    assert was_cut and out.startswith("a  b\n")
    assert len(out.split()) == 300 and text.startswith(out)
    assert lme.cut("one two") == ("one two", False)


def test_split_and_records(data):
    recs = lme.convert(data, "x")
    head, first = recs[0], recs[1]
    assert head["derived_from"]["sha256"] == "x"
    assert [s["writer"] for s in first["sessions"]] == [
        "profile_agent", "task_agent", "calendar_agent", "profile_agent"]
    assert first["probe_session"] == 5
    for s in first["sessions"]:
        assert all(e["turn_index"] % 2 == 0 for e in s["events"])
    assert first["evidence_events"] == [
        lme.event_id(first["question_id"], 2, 0)]
    assert first["evidence_writers"] == ["task_agent"]
    assert first["assistant_evidence_turns"] == 1


def _manifest(source_sha, derived_sha):
    return {"source": {"sha256": source_sha},
            "derived": {"sha256": derived_sha}}


def test_build_checks_both_hashes(tmp_path, data):
    src = tmp_path / "src.json"
    src.write_text(json.dumps(data))
    src_sha = lme.sha256_file(src)
    blob = lme.render(lme.convert(data, src_sha))
    good = hashlib.sha256(blob).hexdigest()
    out = tmp_path / "d.jsonl"
    assert lme.build(src, out, _manifest(src_sha, good)) == good
    assert out.read_bytes() == blob
    head, recs = lme.load_derived(out, _manifest(src_sha, good))
    assert head["format"] == lme.FORMAT and len(recs) == 280
    with pytest.raises(lme.SourceError):
        lme.build(src, tmp_path / "e.jsonl", _manifest("0" * 64, good))
    with pytest.raises(lme.SourceError):
        lme.build(src, tmp_path / "f.jsonl", _manifest(src_sha, "0" * 64))
    assert not (tmp_path / "f.jsonl").exists()
    out.write_bytes(blob + b"\n")
    with pytest.raises(lme.SourceError):
        lme.load_derived(out, _manifest(src_sha, good))


def test_manifest_pins_the_source():
    m = lme.load_manifest()
    assert m["source"]["sha256"] == lme.SOURCE_SHA256
    assert m["source"]["revision"] == lme.REVISION
    assert (lme.DATA_DIR / "LICENSE").read_text().startswith("MIT")


@pytest.mark.skipif(not lme.source_path().exists(),
                    reason="the pinned source is not fetched")
def test_manifest_digest_is_the_converters_output():
    src = lme.source_path()
    blob = lme.render(lme.convert(json.loads(src.read_text()),
                                  lme.verify_source(src)))
    assert (hashlib.sha256(blob).hexdigest()
            == lme.load_manifest()["derived"]["sha256"])


def test_load_derived_reads_unicode_line_separators(tmp_path, data):
    odd = copy.deepcopy(data)
    for q in odd:
        q["haystack_sessions"][0][0]["content"] += " a b\u0085c\x1cd"
    src = tmp_path / "src.json"
    src.write_text(json.dumps(odd))
    src_sha = lme.sha256_file(src)
    blob = lme.render(lme.convert(odd, src_sha))
    m = _manifest(src_sha, hashlib.sha256(blob).hexdigest())
    out = tmp_path / "d.jsonl"
    lme.build(src, out, m)
    _head, recs = lme.load_derived(out, m)
    assert len(recs) == 280
    assert "a b\u0085c\x1cd" in recs[0]["sessions"][0]["events"][0][
        "utterance"]


def test_an_empty_user_turn_stores_nothing(data):
    """LongMemEval holds user turns with no text (5 in the scored 210);
    a writer refuses an empty row, so the converter stores none and
    records how many it skipped. An empty turn flagged as evidence is
    refused (none in the data)."""
    q = copy.deepcopy(data[0])
    q["haystack_sessions"][0][0]["content"] = "  \n"
    rec = lme.convert_question(q, "scored")
    assert all(e["utterance"].strip() for s in rec["sessions"]
               for e in s["events"])
    assert rec["empty_user_turns"] == 1
    assert len(rec["sessions"][0]["events"]) == 1  # turns 0, 2: one left
    assert lme.convert_question(data[0], "scored")["empty_user_turns"] == 0
    q["haystack_sessions"][0][0]["has_answer"] = True
    with pytest.raises(lme.SourceError):
        lme.convert_question(q, "scored")
