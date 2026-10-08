"""Profile and task context are each ONE memory per user (upsert).

ProfileAgent / TaskAgent look for the user's existing memory of their
type and update it in place; only when there is none do they create one.
Before writing, the content is normalized to the schema keys.

No running kernel: the three SDK calls are replaced by an in-memory
store that behaves like the kernel's per-user collection.
"""

import json
import sys

sys.path.insert(0, ".")

from unittest.mock import patch

import pytest

from benchmarks.shared_memory.models import (
    SyntheticProfile,
    SyntheticTaskContext,
)
from cerebrum.example.agents import shared_memory_utils as smu
from cerebrum.example.agents.profile_agent.agent import ProfileAgent
from cerebrum.example.agents.task_agent.agent import TaskAgent

USER = "ada_run1_s0__kernel_shared"
PROFILE = {
    "user_name": "Ada",
    "preferred_tools": ["vim", "git"],
    "preferred_language": "Python",
    "response_style": "concise",
}
TASK = {
    "current_project": "Search ranking",
    "active_experiment": "BM25 vs dense",
    "goals": ["ship v2"],
    "blockers": ["no eval set"],
    "next_steps": ["label 200 queries"],
}


class FakeKernel:
    """The three memory calls the agents make, over one user's store."""

    def __init__(self):
        self.rows = []          # [{"memory_id", "content", "metadata"}]
        self.searches = []
        self.creates = []
        self.updates = []

    def seed(self, memory_type, content="x", n=1):
        for _ in range(n):
            self.rows.append({
                "memory_id": f"m{len(self.rows)}",
                "content": content,
                "metadata": {"memory_type": memory_type, "user_id": USER},
            })

    def search(self, agent_name, query, k=5, base_url=None, *,
               user_id=None, sharing_policy=None, run_id=None):
        self.searches.append({"k": k, "user_id": user_id, "query": query})
        # Like the kernel: the first k rows, in storage order.
        return {"response": {"search_results": [
            dict(r) for r in self.rows[:k]]}}

    def create(self, agent_name, content, metadata=None, base_url=None):
        memory_id = f"m{len(self.rows)}"
        self.rows.append({"memory_id": memory_id, "content": content,
                          "metadata": dict(metadata or {})})
        self.creates.append({"memory_id": memory_id, "content": content,
                             "metadata": metadata})
        return {"response": {"memory_id": memory_id, "success": True}}

    def update(self, agent_name, memory_id, content=None, metadata=None,
               base_url=None):
        for row in self.rows:
            if row["memory_id"] == memory_id:
                row["content"] = content
        self.updates.append({"memory_id": memory_id, "content": content,
                             "metadata": metadata})
        return {"response": {"memory_id": memory_id, "success": True}}

    def of_type(self, memory_type):
        return [r for r in self.rows
                if r["metadata"].get("memory_type") == memory_type]


AGENTS = {
    "profile": (ProfileAgent, "profile_agent", "_upsert_profile_memory",
                "cerebrum.example.agents.profile_agent.agent", PROFILE),
    "task_context": (TaskAgent, "task_agent", "_upsert_task_memory",
                     "cerebrum.example.agents.task_agent.agent", TASK),
}


def _upsert(kernel, memory_type, data, **attrs):
    cls, name, method, module, _ = AGENTS[memory_type]
    agent = cls(name)
    agent.share_memory = True
    for key, value in attrs.items():
        setattr(agent, key, value)
    with patch(f"{module}.search_memories_raw", side_effect=kernel.search), \
            patch(f"{module}.create_memory", side_effect=kernel.create), \
            patch(f"{module}.update_memory", side_effect=kernel.update):
        return getattr(agent, method)(USER, data)


@pytest.mark.parametrize("memory_type", ["profile", "task_context"])
def test_missing_memory_creates_one(memory_type):
    kernel = FakeKernel()
    data = AGENTS[memory_type][4]
    ids = _upsert(kernel, memory_type, data)
    assert len(kernel.creates) == 1 and kernel.updates == []
    assert ids == [kernel.creates[0]["memory_id"]]
    meta = kernel.creates[0]["metadata"]
    assert meta["memory_type"] == memory_type
    assert meta["user_id"] == USER
    assert meta["sharing_policy"] == "shared"
    assert json.loads(kernel.creates[0]["content"]) == data


@pytest.mark.parametrize("memory_type", ["profile", "task_context"])
def test_second_interaction_updates_rather_than_creates(memory_type):
    kernel = FakeKernel()
    data = dict(AGENTS[memory_type][4])
    first = _upsert(kernel, memory_type, data)
    changed = dict(data)
    key = "preferred_language" if memory_type == "profile" else "blockers"
    changed[key] = "Rust" if memory_type == "profile" else []
    second = _upsert(kernel, memory_type, changed, trial_id="1",
                     llm_core="qwen2.5:7b", run_id="run1")

    assert len(kernel.creates) == 1
    assert len(kernel.updates) == 1
    assert second == first
    assert len(kernel.of_type(memory_type)) == 1
    update = kernel.updates[0]
    assert json.loads(update["content"]) == changed
    # The update names the user and carries the trial identifiers.
    assert update["metadata"]["user_id"] == USER
    assert update["metadata"]["memory_type"] == memory_type
    assert update["metadata"]["trial_id"] == "1"
    assert update["metadata"]["llm_core"] == "qwen2.5:7b"
    assert update["metadata"]["run_id"] == "run1"


@pytest.mark.parametrize("memory_type", ["profile", "task_context"])
def test_existing_memory_is_found_behind_more_than_five_others(memory_type):
    """The existence check must not depend on k=5: with six
    conversation memories stored first, the 7th row is still found."""
    kernel = FakeKernel()
    kernel.seed("conversation", n=6)
    kernel.seed(memory_type, content="{}")
    target = kernel.rows[-1]["memory_id"]
    kernel.seed("conversation", n=3)

    ids = _upsert(kernel, memory_type, AGENTS[memory_type][4])

    assert kernel.creates == []
    assert [u["memory_id"] for u in kernel.updates] == [target]
    assert ids == [target]
    assert kernel.searches[0]["user_id"] == USER
    assert kernel.searches[0]["k"] >= len(kernel.rows)


def test_other_types_are_not_mistaken_for_an_existing_memory():
    kernel = FakeKernel()
    kernel.seed("task_context")
    kernel.seed("conversation", n=2)
    _upsert(kernel, "profile", PROFILE)
    assert len(kernel.creates) == 1 and kernel.updates == []


def test_only_the_oldest_of_several_is_updated():
    kernel = FakeKernel()
    kernel.seed("profile", n=3)
    ids = _upsert(kernel, "profile", PROFILE)
    assert ids == ["m0"]
    assert [u["memory_id"] for u in kernel.updates] == ["m0"]
    assert kernel.creates == []


def test_a_null_search_response_creates():
    """A kernel that answers null must not crash the agent."""
    kernel = FakeKernel()
    kernel.search = lambda *a, **k: None
    _upsert(kernel, "profile", PROFILE)
    assert len(kernel.creates) == 1


# --- key normalization -------------------------------------------------

def test_schema_keys_match_the_benchmark_models():
    assert list(smu.SCHEMA_KEYS["profile"]) == list(
        SyntheticProfile.model_fields)
    assert list(smu.SCHEMA_KEYS["task_context"]) == list(
        SyntheticTaskContext.model_fields)
    for memory_type, aliases in smu.KEY_ALIASES.items():
        schema = smu.SCHEMA_KEYS[memory_type]
        assert set(aliases.values()) <= set(schema)
        assert not set(aliases) & set(schema)


def test_profile_alias_keys_are_normalized_before_writing():
    kernel = FakeKernel()
    _upsert(kernel, "profile", {
        "response_style": "concise",
        "name": "Ada",
        "preferred_language": "Python",
        "tools": ["vim", "git"],
    })
    stored = json.loads(kernel.creates[0]["content"])
    assert stored == PROFILE
    assert list(stored) == list(smu.SCHEMA_KEYS["profile"])


def test_name_and_user_name_spellings_store_identical_content():
    """Known issue 12: the two spellings must not look like a change."""
    kernel = FakeKernel()
    _upsert(kernel, "profile", PROFILE)
    alias = dict(PROFILE)
    alias["name"] = alias.pop("user_name")
    _upsert(kernel, "profile", alias)
    assert kernel.updates[0]["content"] == kernel.creates[0]["content"]


def test_task_context_alias_keys_are_normalized_before_writing():
    kernel = FakeKernel()
    _upsert(kernel, "task_context", {
        "project": "Search ranking",
        "experiment": "BM25 vs dense",
        "goals": ["ship v2"],
        "blocker": ["no eval set"],
        "next_step": ["label 200 queries"],
    })
    stored = json.loads(kernel.creates[0]["content"])
    assert stored == TASK
    assert list(stored) == list(smu.SCHEMA_KEYS["task_context"])


def test_normalize_keeps_the_schema_key_and_unknown_keys():
    out = smu.normalize_memory_content("profile", {
        "name": "alias value", "user_name": "Ada", "timezone": "UTC"})
    assert out == {"user_name": "Ada", "timezone": "UTC"}
    assert list(out) == ["user_name", "timezone"]
    assert smu.normalize_memory_content("conversation", {"name": "x"}) == {
        "name": "x"}
