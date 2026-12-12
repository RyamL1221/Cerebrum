"""LongMemEval's answer check (NeurIPS Subtask 21, decision 15, FC12):
their prompt byte for byte, their parse, one label per distinct
answer, the kernel route's call and its refusals."""
import hashlib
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



def test_an_items_key_is_the_recorded_labels_key():
    """The analysis reads the recorded labels by this key. Without the
    separator it finds none of them, and every rule, at 210 and at 240,
    reads NOT SUPPORTED on n = 0 (the mutation run's fact-check)."""
    assert lj.item_key("q1", "a") == hashlib.sha256(b"q1\x00a").hexdigest()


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
    """Standing rule 7 (DEV_STATUS rule 8): no paid judge call without
    the user's yes for the window (JUDGE_SPEND_APPROVED=1); ``cost``
    makes no call."""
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
    # FC12 too: the driver prints its cost and relies on this refusal.
    monkeypatch.setattr(lj, "fc12", lambda *a, **k: pytest.fail(
        "fc12 ran without approval"))
    with pytest.raises(SystemExit) as stop:
        lj.main(["fc12", "--cells", str(cell), "--out",
                 str(tmp_path / "fc12")])
    assert stop.value.code == 3


def test_each_judges_bound_is_its_own():
    """The bound the user approves a window on (the mutation run)."""
    assert (lj.cost("primary", 1000), lj.cost("gpt54", 1000),
            lj.cost("claude", 1000)) == (1.4, 4.6, 0.9)


class _Batch:
    def __init__(self, results):
        self.results_list = results
        self.id, self.processing_status = "b1", "ended"


class _ClaudeClient:
    def __init__(self, text="Yes", model="claude-sonnet-5-5"):
        self.text, self.model, self.sent = text, model, []
        outer = self

        class Batches:
            def create(self, requests):
                outer.sent = requests
                return _Batch(None)

            def retrieve(self, bid):
                return _Batch(None)

            def results(self, bid):
                for r in outer.sent:
                    msg = types.SimpleNamespace(
                        content=[types.SimpleNamespace(type="text",
                                                       text=outer.text)],
                        model=outer.model, stop_reason="end_turn",
                        usage=types.SimpleNamespace(input_tokens=400,
                                                    output_tokens=2))
                    yield types.SimpleNamespace(
                        custom_id=r["custom_id"],
                        result=types.SimpleNamespace(type="succeeded",
                                                     message=msg))

        self.messages = types.SimpleNamespace(batches=Batches())


def _chat(served):
    def chat(agent, messages, base_url, llms):
        model = served if llms[0]["name"] == "gpt-4o" else "gpt-5.4"
        return {"response": {"response_message": "No"},
                "served_model": model,
                "injection_diagnostics": {"injected_count": 0}}
    return chat


def test_fc12_checks_every_judges_route(tmp_path):
    items = lj.items_of([_cell([("q1", "a"), ("q2", "b"), ("q1", "c")])],
                        _records())
    client = _ClaudeClient()
    report = lj.fc12(items, tmp_path, "u", chat=_chat(lj.PRIMARY_SNAPSHOT),
                     client_factory=lambda: client, poll_seconds=0)
    assert report["pass"], report
    assert report["primary"]["labelled"] == 2
    assert [r["params"]["messages"][0]["content"] for r in client.sent] \
        == [i["prompt"] for i in list(items.values())[:2]]


def test_fc12_fails_on_another_primary_snapshot(tmp_path):
    items = lj.items_of([_cell([("q1", "a"), ("q2", "b")])], _records())
    client = _ClaudeClient()
    report = lj.fc12(items, tmp_path, "u", chat=_chat("gpt-4o-2024-08-06"),
                     client_factory=lambda: client, poll_seconds=0)
    assert not report["pass"] and not report["primary"]["pass"]
    assert report["gpt54"]["pass"] and report["claude"]["pass"]


class _Flaky(_ClaudeClient):
    """A download that breaks once, as a stream whose client was
    collected does; a batch collected by id is never created again."""

    def __init__(self):
        super().__init__()
        self.downloads = self.creates = 0
        batches = self.messages.batches
        results, create = batches.results, batches.create
        outer = self

        def flaky(bid):
            outer.downloads += 1
            if outer.downloads == 1:
                raise OSError("Bad file descriptor")
            return results(bid)

        def counted(requests):
            outer.creates += 1
            return create(requests)

        batches.results, batches.create = flaky, counted


def test_a_broken_download_is_retried_and_a_batch_collected_by_id(
        tmp_path):
    items = lj.items_of([_cell([("q1", "a"), ("q2", "b")])], _records())
    client = _Flaky()
    client.sent = [{"custom_id": k[:64], "params": {}} for k in items]
    done = lj.judge_claude(items, tmp_path / "c.jsonl",
                           client_factory=lambda: client, poll_seconds=0,
                           batch_id="msgbatch_x")
    assert len(done) == 2 and client.creates == 0
    assert client.downloads == 2


def test_fc12_collects_a_given_batch_and_reuses_saved_labels(tmp_path):
    items = lj.items_of([_cell([("q1", "a"), ("q2", "b")])], _records())
    calls = []

    def chat(*a, **k):
        calls.append(1)
        return _chat(lj.PRIMARY_SNAPSHOT)(*a, **k)

    lj.fc12(items, tmp_path, "u", chat=chat,
            client_factory=lambda: _ClaudeClient(), poll_seconds=0)
    assert len(calls) == 4
    client = _ClaudeClient()
    client.sent = [{"custom_id": k[:64], "params": {}} for k in items]
    (tmp_path / "fc12_claude.jsonl").unlink(missing_ok=True)
    creates = []
    client.messages.batches.create = lambda **k: creates.append(k)
    report = lj.fc12(items, tmp_path, "u", chat=chat,
                     client_factory=lambda: client, poll_seconds=0,
                     claude_batch="msgbatch_x")
    assert report["pass"] and len(calls) == 4 and not creates


def test_fc12_calls_each_kernel_judge_on_its_items_only(tmp_path):
    """FC12's approval is for FC12_ITEMS calls per judge, whatever the
    cell holds (the mutation run)."""
    items = lj.items_of([_cell([("q1", "a"), ("q2", "b"), ("q1", "c")])],
                        _records())
    assert len(items) > lj.FC12_ITEMS
    calls = []

    def chat(*a, **k):
        calls.append(1)
        return _chat(lj.PRIMARY_SNAPSHOT)(*a, **k)

    lj.fc12(items, tmp_path, "u", chat=chat,
            client_factory=lambda: _ClaudeClient(), poll_seconds=0)
    assert len(calls) == 2 * lj.FC12_ITEMS
