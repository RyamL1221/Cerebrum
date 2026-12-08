"""LongMemEval's answer check (NeurIPS Subtask 21, decision 15, FC12):
their prompt byte for byte, their parse, one label per distinct
answer, the kernel route's call and its refusals."""
import importlib.util
import json
import sys
import types

import pytest

from benchmarks.shared_memory import lme_judge as lj
from benchmarks.shared_memory import longmemeval as lme


def _their_module():
    """Their evaluate_qa.py imported as a module, with its third-party
    imports stubbed: an independent path to their function."""
    stubs = {}
    for name in ("tqdm", "backoff", "openai", "numpy"):
        mod = types.ModuleType(name)
        stubs[name] = mod
    stubs["tqdm"].tqdm = lambda x: x
    stubs["backoff"].on_exception = lambda *a, **k: (lambda f: f)
    stubs["backoff"].expo = None
    stubs["openai"].RateLimitError = stubs["openai"].APIError = Exception
    stubs["openai"].OpenAI = object
    saved = {n: sys.modules.get(n) for n in stubs}
    sys.modules.update(stubs)
    try:
        spec = importlib.util.spec_from_file_location("their_eval",
                                                      lj.EVALUATE_QA)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        for n, m in saved.items():
            if m is None:
                sys.modules.pop(n, None)
            else:
                sys.modules[n] = m


@pytest.mark.parametrize("qtype", lme.TYPES)
def test_the_prompt_is_theirs(qtype):
    theirs = _their_module().get_anscheck_prompt
    args = ("How many?", "six", "You have done it six times.")
    assert lj.prompt_for(qtype, *args) == theirs(qtype, *args)
    assert lj.prompt_for(qtype, "q", 7, "r") == theirs(qtype, "q", 7, "r")


def test_a_changed_evaluate_qa_is_refused(tmp_path, monkeypatch):
    copy = tmp_path / "evaluate_qa.py"
    copy.write_text(lj.EVALUATE_QA.read_text() + "\n")
    monkeypatch.setattr(lj, "EVALUATE_QA", copy)
    with pytest.raises(lj.JudgeError):
        lj._load_anscheck()


def test_their_parse():
    assert lj.label_of(" Yes.") is True
    assert lj.label_of("no") is False
    assert lj.label_of("No, yes is wrong") is True  # theirs, verbatim
    assert lj.label_of(None) is None


def _records():
    return {"q1": {"question_type": lme.SSU, "question": "Q1?",
                   "answer": "A1"},
            "q2": {"question_type": lme.KU, "question": "Q2?",
                   "answer": "A2"}}


def _cell(answers):
    return {"format": "lme-results/1", "results": [
        {"trial": i, "question_id": q, "answer": a,
         "failure": None if a is not None else "x"}
        for i, (q, a) in enumerate(answers)]}


def test_one_item_per_distinct_answer():
    cells = [_cell([("q1", "a"), ("q2", "b")]),
             _cell([("q1", "a"), ("q2", None)]),
             _cell([("q1", "a2"), ("q2", "b")])]
    items = lj.items_of(cells, _records())
    assert len(items) == 3
    item = items[lj.item_key("q2", "b")]
    assert item["prompt"] == lj.prompt_for(lme.KU, "Q2?", "A2", "b")


def test_the_kernel_route(tmp_path):
    calls = []

    def chat(agent, messages, base_url, llms):
        calls.append((agent, messages, llms))
        return {"response": {"response_message": "Yes", "error": None},
                "served_model": "gpt-4o-2024-11-20",
                "token_usage": {"prompt_tokens": 400},
                "injection_diagnostics": {"injected_count": 0}}

    items = lj.items_of([_cell([("q1", "a"), ("q2", "b")])], _records())
    out = tmp_path / "labels.jsonl"
    done = lj.judge_kernel("primary", items, out, "http://k", chat=chat)
    assert len(done) == 2 and len(calls) == 2
    agent, messages, llms = calls[0]
    assert messages == [{"role": "user",
                         "content": items[next(iter(items))]["prompt"]}]
    assert llms == [{"name": "gpt-4o", "backend": "azure",
                     "temperature": 0.0, "max_tokens": 10}]
    row = json.loads(out.read_text().splitlines()[0])
    assert row["served_model"] == "gpt-4o-2024-11-20"
    assert row["label"] is True
    lj.judge_kernel("primary", items, out, "http://k", chat=chat)
    assert len(calls) == 2  # resumed: nothing judged twice
    body = _cell([("q1", "a"), ("q2", None)])
    assert lj.labels(body, done) == {0: True, 1: None}


def test_an_injected_judge_prompt_is_refused(tmp_path):
    def chat(*a, **k):
        return {"response": {"response_message": "yes"},
                "injection_diagnostics": {"injected_count": 3}}

    items = lj.items_of([_cell([("q1", "a")])], _records())
    with pytest.raises(lj.JudgeError):
        lj.judge_kernel("primary", items, tmp_path / "l.jsonl", "u",
                        chat=chat)


def test_a_failed_call_leaves_the_item_unlabelled(tmp_path):
    def chat(*a, **k):
        return {"response": {"response_message": None, "error": "429"}}

    items = lj.items_of([_cell([("q1", "a")])], _records())
    done = lj.judge_kernel("primary", items, tmp_path / "l.jsonl", "u",
                           chat=chat, retries=1)
    assert done == {}


def test_judging_needs_the_users_approval(monkeypatch, tmp_path):
    """Standing rule 7: no paid judge call without the user's yes for
    the window (JUDGE_SPEND_APPROVED=1); ``cost`` makes no call."""
    monkeypatch.delenv("JUDGE_SPEND_APPROVED", raising=False)
    monkeypatch.setattr(lj, "judge_kernel", lambda *a, **k: pytest.fail(
        "a judge ran without approval"))
    monkeypatch.setattr(lj.lme, "load_derived",
                        lambda: ({}, [dict(_records()["q1"],
                                           question_id="q1")]))
    cell = tmp_path / "results_kernel_h0.json"
    cell.write_text(json.dumps(_cell([("q1", "a")])))
    assert lj.main(["cost", "--cells", str(cell)]) == 0
    with pytest.raises(SystemExit) as stop:
        lj.main(["judge", "--cells", str(cell), "--out",
                 str(tmp_path / "l.jsonl")])
    assert stop.value.code == 3
