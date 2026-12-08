"""The agent-managed assistants reach their model through one method,
``_chat`` (NeurIPS Subtask 22): by default the kernel's ``llm_chat``
with the same arguments as before; the LangGraph reproduction's agents
override it to call their own model client."""
from unittest.mock import patch

import pytest

from cerebrum.example.agents.native import agents as native_agents
from cerebrum.example.agents.replicated import agents as replicated_agents


class _Memory:
    """Enough of an agent's memory for ``run`` (in-memory, no store)."""


def _replicated():
    agent = replicated_agents.ReplicatedAssistantAgent.__new__(
        replicated_agents.ReplicatedAssistantAgent)
    agent.agent_name = "assistant_agent"
    agent.user_id = "u1"
    agent.llms = [{"name": "qwen2.5:7b", "backend": "ollama"}]
    return agent


def _native():
    agent = native_agents.NativeAssistantAgent.__new__(
        native_agents.NativeAssistantAgent)
    agent.agent_name = "assistant_agent"
    agent.user_id = "u1"
    agent.llms = [{"name": "qwen2.5:7b", "backend": "ollama"}]
    return agent


@pytest.mark.parametrize("module, build", [
    (replicated_agents, _replicated), (native_agents, _native),
], ids=["replicated", "native"])
def test_the_default_chat_is_the_kernels_llm_chat(module, build):
    agent = build()
    messages = [{"role": "user", "content": "hi"}]
    reply = {"response": {"response_message": "hello"}}
    with patch.object(module, "llm_chat", return_value=reply) as sent:
        assert agent._chat(messages) is reply
    sent.assert_called_once_with(
        agent_name="assistant_agent", messages=messages,
        base_url=module.config.get_kernel_url(), llms=agent.llms,
        user_id="u1",
    )


@pytest.mark.parametrize("cls", [
    replicated_agents.ReplicatedAssistantAgent,
    native_agents.NativeAssistantAgent,
], ids=["replicated", "native"])
def test_run_calls_the_model_only_through_chat(cls):
    import inspect
    source = inspect.getsource(cls.run)
    assert "self._chat(" in source
    assert "llm_chat(" not in source
