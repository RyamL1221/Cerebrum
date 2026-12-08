"""The writers' requests as data (NeurIPS Subtask 22, AIOS
docs/SECOND_RUNTIME.md): the kernel's ProfileAgent and TaskAgent send
the prompts and response formats of ``writer_formats``, and the reply
parser lives in ``cerebrum.utils.json_reply``; both modules import no
SDK client, so the LangGraph reproduction's agents send the same
requests through another client."""
import ast
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from cerebrum.example.agents import writer_formats as formats
from cerebrum.example.agents.profile_agent import agent as profile_module
from cerebrum.example.agents.task_agent import agent as task_module
from cerebrum.utils import json_reply

ROOT = Path(__file__).resolve().parents[2]
SDK_CLIENTS = ("cerebrum.llm", "cerebrum.memory", "cerebrum.utils.communication",
               "cerebrum.config", "requests")


@pytest.mark.parametrize("path", [
    "cerebrum/utils/json_reply.py",
    "cerebrum/example/agents/writer_formats.py",
])
def test_the_moved_modules_import_no_sdk_client(path):
    tree = ast.parse((ROOT / path).read_text())
    names = [a.name for n in ast.walk(tree) if isinstance(n, ast.Import)
             for a in n.names]
    names += [n.module or "" for n in ast.walk(tree)
              if isinstance(n, ast.ImportFrom)]
    assert not [m for m in names
                if any(m == c or m.startswith(c + ".") for c in SDK_CLIENTS)]


def test_the_sdk_reexports_the_moved_parser():
    from cerebrum.llm import apis
    assert apis.parse_json_reply is json_reply.parse_json_reply
    assert json_reply.parse_json_reply('```json\n{"a": 1}\n```') == {"a": 1}


@pytest.mark.parametrize("module, cls, method, fmt, agent_dir", [
    (profile_module, "ProfileAgent", "_extract_profile",
     formats.PROFILE_FORMAT, "profile_agent"),
    (task_module, "TaskAgent", "_extract_task_context",
     formats.TASK_CONTEXT_FORMAT, "task_agent"),
], ids=["profile", "task"])
def test_the_kernel_writer_sends_the_moved_request(module, cls, method, fmt,
                                                    agent_dir):
    sent = {}

    def fake(**kwargs):
        sent.update(kwargs)
        return {"response": {"response_message": json.dumps({"x": 1})}}

    with patch.object(module, "llm_chat_with_json_output", side_effect=fake):
        agent = getattr(module, cls)(agent_dir)
        getattr(agent, method)("I am Ada and I use vim.")
    assert sent["response_format"] is fmt
    assert sent["messages"] == formats.writer_messages(
        formats.system_prompt(agent_dir), "I am Ada and I use vim.")


def test_the_prompts_are_the_agents_config_descriptions():
    for agent_dir in ("profile_agent", "task_agent", "assistant_agent"):
        raw = json.loads((ROOT / "cerebrum" / "example" / "agents"
                          / agent_dir / "config.json").read_text())
        assert formats.system_prompt(agent_dir) == "".join(
            raw["description"])
