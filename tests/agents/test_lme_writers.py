"""The writers' LongMemEval setting (NeurIPS Subtask 21, decisions 7
and 10): one memory type for every row, ``history``, and V5's raw
payload as the turn in JSON."""
import json

from cerebrum.example.agents import shared_memory_utils as smu


class _Writer:
    agent_name = "task_agent"
    user_id = "u1"
    share_memory = True
    extra_metadata = {"provenance_agent": "task_agent"}


def _event(**extra):
    return dict({"type": "add", "event_id": "q1:s002:t000",
                 "fact_key": "q1:s002:t000", "utterance": "I adopted a cat.",
                 "memory_type": smu.MEMORY_TYPE_HISTORY}, **extra)


def test_history_is_a_memory_type():
    meta = smu.build_memory_metadata("task_agent", "u1", "history",
                                     smu.POLICY_SHARED)
    assert meta["memory_type"] == "history"


def test_v5_payload_of_a_history_event_is_the_turn():
    payload = json.loads(smu.v2_structured(_event()))
    assert payload == {"fact_key": "q1:s002:t000",
                       "utterance": "I adopted a cat."}


def test_a_history_session_writes_history_rows():
    written = []

    def write(content, metadata):
        written.append((content, metadata))
        return {"response": {"success": True, "memory_id": "m1"}}

    out = smu.run_v2_session(
        _Writer(), {"session": 2, "events": [_event()]}, "task_context",
        write=write, list_rows=lambda u: [], delete=lambda u, m: None)
    assert not out["writer_failed"], out["error"]
    content, meta = written[0]
    assert content == "I adopted a cat."
    assert meta["memory_type"] == "history"
    assert meta["provenance_event"] == "q1:s002:t000"
    assert meta["sharing_policy"] == "shared" and meta["session"] == 2
