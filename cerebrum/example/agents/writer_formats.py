"""The benchmark writers' and assistant's requests to their model, as
data (moved out of the agents in NeurIPS Subtask 22,
AIOS docs/SECOND_RUNTIME.md, "What stops an agent", item 3): the system
prompts (each agent's ``config.json`` description), the writers'
message lists and their JSON response formats. It imports the standard
library only, so the kernel's writers and the LangGraph reproduction's
send the same request through different clients."""
import json
import os
from typing import Dict, List

_AGENTS = os.path.dirname(os.path.abspath(__file__))

PROFILE_FORMAT: Dict = {
    "type": "json_schema",
    "json_schema": {
        "name": "user_profile",
        "schema": {
            "type": "object",
            "properties": {
                "user_name": {"type": "string"},
                "preferred_tools": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "preferred_language": {"type": "string"},
                "response_style": {"type": "string"},
            },
            "required": [
                "user_name",
                "preferred_tools",
                "preferred_language",
                "response_style",
            ],
            "additionalProperties": False,
        },
        "strict": True,
    },
}

TASK_CONTEXT_FORMAT: Dict = {
    "type": "json_schema",
    "json_schema": {
        "name": "task_context",
        "schema": {
            "type": "object",
            "properties": {
                "current_project": {"type": "string"},
                "active_experiment": {"type": "string"},
                "goals": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "blockers": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "next_steps": {
                    "type": "array",
                    "items": {"type": "string"},
                },
            },
            "required": [
                "current_project",
                "active_experiment",
                "goals",
                "blockers",
                "next_steps",
            ],
            "additionalProperties": False,
        },
        "strict": True,
    },
}


def agent_config(agent_dir: str) -> Dict:
    """An agent's ``config.json`` (``agent_dir``: its directory's name
    beside this module, such as ``profile_agent``)."""
    with open(os.path.join(_AGENTS, agent_dir, "config.json")) as handle:
        return json.load(handle)


def system_prompt(agent_dir: str) -> str:
    """An agent's system prompt: its ``config.json`` description."""
    return "".join(agent_config(agent_dir).get("description", []))


def writer_messages(prompt: str, task_input: str) -> List[Dict[str, str]]:
    """A writer's extraction request: its prompt, then the input."""
    return [
        {"role": "system", "content": prompt},
        {"role": "user", "content": task_input},
    ]
