"""The LongMemEval cells' outside path (NeurIPS Subtask 21, decision
20): the pre-flight, the history run per question and the judge-free
measures, on a fake locus (no kernel)."""
import contextlib
import copy

import pytest

from benchmarks.shared_memory import lme_run as run
from benchmarks.shared_memory.pipeline import VariantRunner
from cerebrum.example.agents import shared_memory_utils as smu


def _config(**pipeline):
    base = {"max_injected_memories": 10, "max_memory_tokens": 2000,
            "relevance_threshold": 0.0, "block_format": "compact",
            "block_recency": True, "block_recency_unit": "session",
            "supersession": "off", "write_barrier": {"timeout_ms": 60000},
            "write_quota": {"enabled": False}, "ablate": {}}
    base.update(pipeline)
    return {"provider": "in-house", "auto_inject": True,
            "auto_extract": False, "pipeline": base,
            "pipeline_version": run.harness_library_version()}


def test_preflight_accepts_decision_8():
    for cell in run.CELLS:
        assert run.check_settings(_config(), cell) == []


@pytest.mark.parametrize("key,value", [
    ("max_injected_memories", 30), ("max_memory_tokens", 300),
    ("supersession", "exclude"), ("block_recency_unit", "time"),
    ("block_format", "legacy"), ("relevance_threshold", 0.5),
])
def test_preflight_refuses_other_settings(key, value):
    assert run.check_settings(_config(**{key: value}), "replicated")


def test_preflight_refuses_an_ablated_or_extracting_kernel():
    assert run.check_settings(_config(ablate={"visibility": "off"}),
                              "native")
    body = _config()
    body["auto_extract"] = True
    assert run.check_settings(body, "kernel")
    assert not run.check_settings(body, "native")
    body = _config()
    body["provider"] = "mem0"
    assert run.check_settings(body, "native")


def _rec():
    def ev(j, i, text, flag=False):
        return {"event_id": f"q:s{j:03d}:t{i:03d}", "turn_index": i,
                "utterance": text, "cut": False, "has_answer": flag}
    return {
        "question_id": "q", "question_type": "knowledge-update",
        "question": "How many times?", "answer": "six",
        "probe_session": 5, "answer_session_ids": ["A", "C"],
        "evidence_events": ["q:s001:t000", "q:s003:t002"],
        "evidence_sessions": [1, 3],
        "sessions": [
            {"number": 1, "session_id": "A", "writer": "profile_agent",
             "events": [ev(1, 0, "four times", True), ev(1, 2, "ok")]},
            {"number": 2, "session_id": "B", "writer": "task_agent",
             "events": [ev(2, 0, "hello")]},
            {"number": 3, "session_id": "C", "writer": "calendar_agent",
             "events": [ev(3, 0, "hm"), ev(3, 2, "six times", True)]},
            {"number": 4, "session_id": "D", "writer": "profile_agent",
             "events": []},
        ],
    }


class _Store:
    def __init__(self):
        self.rows = []


class _Writer:
    def __init__(self, name, store):
        self.agent_name, self.store = name, store
        self.share_memory = True

    def run(self, task):
        p = smu.parse_v2_session(task)

        def write(content, metadata):
            mid = f"m{len(self.store.rows)}"
            self.store.rows.append({"memory_id": mid, "content": content,
                                    "metadata": dict(metadata),
                                    "user": self.user_id})
            return [mid]

        return smu.run_v2_session(self, p, "profile", write=write,
                                  list_rows=lambda u: [],
                                  delete=lambda u, m: None)

    def list_own_rows(self, uid):
        return [r for r in self.store.rows
                if r["user"] == uid
                and r["metadata"]["owner_agent"] == self.agent_name]


class _Consumer:
    def __init__(self, store, session_override=None, writes=False):
        self.store, self.agent_name = store, run.CONSUMER
        self.session_override, self.writes = session_override, writes
        self.seen = []

    def run(self, question):
        self.seen.append((question, self.session))
        rows = [r for r in self.store.rows if r["user"] == self.user_id]
        if self.writes:
            self.store.rows.append({"memory_id": "c", "content": "x",
                                    "user": self.user_id, "metadata": {
                                        "owner_agent": run.CONSUMER}})
        inj = [{"memory_id": r["memory_id"],
                "owner_agent": r["metadata"]["owner_agent"],
                "sharing_policy": r["metadata"]["sharing_policy"],
                "user_id": r["metadata"]["user_id"],
                "provenance_user": r["metadata"].get("provenance_user"),
                "provenance_event": r["metadata"]["provenance_event"]}
               for r in rows[-2:]]
        return {"result": "six", "token_usage": {"prompt_tokens": 900},
                "injection_diagnostics": {
                    "injected_count": len(inj), "injected_memories": inj,
                    "session": self.session_override or self.session,
                    "block_text": "Known about this user: ...",
                    "after_threshold": 4, "after_cap": 2,
                    "after_budget": 2, "tokens_estimated": 30}}

    def list_own_rows(self, uid):
        return [r for r in self.store.rows if r["user"] == uid
                and r["metadata"].get("owner_agent") == run.CONSUMER]


class _Locus:
    locus = "native"
    writes_from_results = True

    def __init__(self, **consumer):
        self.store = _Store()
        self.agents = {n: _Writer(n, self.store)
                       for n in ("profile_agent", "task_agent",
                                 "calendar_agent")}
        self.agents[run.CONSUMER] = _Consumer(self.store, **consumer)
        self.finished = 0

    def start_user(self, uid, control):
        for name, a in self.agents.items():
            a.user_id = uid
            a.extra_metadata = {"provenance_agent": name,
                                "provenance_user": uid}

    def capture(self, written):
        return contextlib.ExitStack()

    def writer(self, name):
        return self.agents[name]

    def lister(self, name):
        return self.agents[name]

    def consumer(self, uid, pid):
        c = self.agents[run.CONSUMER]
        c.session = 7
        return c

    def finish_user(self):
        self.finished += 1


def _run(locus, **kw):
    return run.run_question(_rec(), "u1", locus,
                            VariantRunner(None, "native"), **kw)


def test_a_question_runs_its_history_then_the_question():
    locus = _Locus()
    out = _run(locus)
    assert out["failure"] is None, out["failure"]
    assert out["writes"] == {"profile_agent": 2, "task_agent": 1,
                             "calendar_agent": 2}
    assert out["sessions_run"] == 3  # session 4 has no user turn
    assert locus.agents[run.CONSUMER].seen == [("How many times?", 5)]
    rows = locus.store.rows
    assert {r["metadata"]["memory_type"] for r in rows} == {"history"}
    assert {r["metadata"]["fact_key"] for r in rows} == {
        r["metadata"]["provenance_event"] for r in rows}
    assert out["stored"]["total"] == 5
    assert out["stored"]["events_missing"] == 0
    assert out["stored"]["shared"] == 5
    assert out["stored"]["problem_count"] == 0
    assert locus.finished == 1


def test_the_single_writer_cell_writes_every_session_as_profile_agent():
    locus = _Locus()
    out = _run(locus, writer_override="profile_agent")
    assert out["writes"] == {"profile_agent": 5}
    assert {r["metadata"]["owner_agent"] for r in locus.store.rows} == {
        "profile_agent"}


def test_no_memory_writes_nothing():
    locus = _Locus()
    out = _run(locus, control="no_memory")
    assert out["failure"] is None and out["writes"] == {}
    assert locus.store.rows == []


def test_a_block_aged_from_another_session_fails_the_question():
    out = _run(_Locus(session_override=7))
    assert "session 7" in out["failure"]


def test_a_consumer_that_stores_a_row_fails_the_question():
    out = _run(_Locus(writes=True))
    assert out["failure"].startswith("probe_writes")


def test_measures():
    rec = _rec()
    row = lambda ev, **kw: dict({"provenance_event": ev,
                                 "owner_agent": "task_agent",
                                 "sharing_policy": "shared",
                                 "provenance_user": "u1"}, **kw)
    diag = {"injected_memories": [row("q:s003:t002"), row("q:s002:t000")],
            "after_threshold": 10, "after_cap": 10, "after_budget": 8,
            "block_text": "b"}
    m = run.measures(rec, ["u1"], diag, {"prompt_tokens": 1000})
    assert m["evidence_in_block"] and not m["evidence_lost"]
    assert m["recall_any_turn"] and not m["recall_all_turn"]
    assert m["recall_any_session"] and not m["recall_all_session"]
    assert m["ku_later_evidence_in_block"] is True
    assert not m["leak"] and m["budget_bound"] and not m["cap_bound"]
    assert m["prompt_tokens"] == 1000
    diag2 = copy.deepcopy(diag)
    diag2["injected_memories"] = [
        row("q:s001:t000"),
        row("q:s002:t000", provenance_user="other"),
        row("q:s002:t000", sharing_policy="private")]
    m = run.measures(rec, ["u1"], diag2, None)
    assert m["evidence_in_block"] and not m["ku_later_evidence_in_block"]
    assert m["cross_user_rows"] == 1
    assert m["private_rows_from_others"] == 1 and m["leak"]
    m = run.measures(rec, ["u1"], {}, None)
    assert m["evidence_lost"] and m["block_rows"] == 0



def test_measures_at_their_boundaries():
    """From the mutation run (2026-12-11): each change these catch would
    move a recorded measure (evidence reached, native's leak count, the
    budget count)."""
    rec = _rec()
    row = lambda ev, **kw: dict({"provenance_event": ev,
                                 "owner_agent": "task_agent",
                                 "sharing_policy": "shared",
                                 "provenance_user": "u1"}, **kw)
    # A block without an evidence turn has no evidence in it.
    m = run.measures(rec, ["u1"],
                     {"injected_memories": [row("q:s002:t000")]}, None)
    assert not m["evidence_in_block"] and m["evidence_lost"]
    # One leaked row is a leak.
    m = run.measures(rec, ["u1"], {"injected_memories": [
        row("q:s002:t000", provenance_user="other")]}, None)
    assert m["cross_user_rows"] == 1 and m["leak"]
    # A block cut by the cap alone is cap-bound, not budget-bound.
    m = run.measures(rec, ["u1"], {
        "injected_memories": [row("q:s002:t000")],
        "after_threshold": 12, "after_cap": 10, "after_budget": 10}, None)
    assert m["cap_bound"] and not m["budget_bound"]

def test_stored_digest_ignores_order_and_sees_a_change():
    rec = _rec()
    rows = [{"memory_id": str(i), "content": t,
             "metadata": {"provenance_event": e, "memory_type": "history",
                          "sharing_policy": "shared", "session": 1}}
            for i, (e, t) in enumerate([("q:s001:t000", "four times"),
                                        ("q:s001:t002", "ok")])]
    a = run.stored_rows({"rows": {"profile_agent": rows}}, rec)
    b = run.stored_rows({"rows": {"profile_agent": rows[::-1]}}, rec)
    assert a["digest"] == b["digest"] and a["events_missing"] == 3
    changed = copy.deepcopy(rows)
    changed[0]["metadata"]["sharing_policy"] = "private"
    c = run.stored_rows({"rows": {"profile_agent": changed}}, rec)
    assert c["digest"] != a["digest"]
    bad = copy.deepcopy(rows)
    bad[0]["metadata"]["memory_type"] = "profile"
    bad[1]["content"] = "w " * 301
    d = run.stored_rows({"rows": {"profile_agent": bad}}, rec)
    assert d["problem_count"] == 2


@pytest.mark.parametrize("exit_code, said", [
    (1, "absent"), (128, "not a git repository")])
def test_a_tag_git_cannot_read_is_not_called_absent(
        monkeypatch, tmp_path, exit_code, said):
    """--require-tag: exit 1 is a tag that is not there; any other exit
    is git failing, said as such (Subtask 23c)."""
    import subprocess
    from cerebrum.utils import aios_checkout
    monkeypatch.setattr(run, "_harness_commit", lambda: "a" * 40)
    monkeypatch.setattr(run, "_kernel_commit", lambda: "a" * 40)
    monkeypatch.setattr(aios_checkout, "aios_root", lambda: tmp_path)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k:
                        subprocess.CompletedProcess(
                            a[0], exit_code, "",
                            "fatal: not a git repository"))
    with pytest.raises(run.PreflightError, match=said):
        run.check_commits("neurips-grid-prereg")


def test_both_checkouts_at_the_tag_pass(monkeypatch, tmp_path):
    """--require-tag with real git: at the tag it passes, one commit on
    it is refused (Subtask 23c's mutation)."""
    import subprocess
    from cerebrum.utils import aios_checkout
    git = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c",
           "user.email=t@t.example"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "a"],
                   check=True)
    subprocess.run([*git, "tag", "-a", "t", "-m", "t"], check=True)
    head = subprocess.run([*git, "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()
    monkeypatch.setattr(run, "_harness_commit", lambda: head)
    monkeypatch.setattr(run, "_kernel_commit", lambda: head)
    monkeypatch.setattr(aios_checkout, "aios_root", lambda: tmp_path)
    # The harness's checkout is the file's third parent: here tmp_path.
    monkeypatch.setattr(run, "Path", lambda _: type(
        "P", (), {"resolve": lambda self: tmp_path / "a" / "b" / "c"})())
    assert run.check_commits("t") == {"harness": head, "kernel": head}
    with pytest.raises(run.PreflightError, match="absent"):
        run.check_commits("no-such-tag")
