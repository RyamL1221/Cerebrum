"""Memory content schema shared by the agents and the AIOS kernel.

The ProfileAgent / TaskAgent normalize their JSON to ``SCHEMA_KEYS``
(``cerebrum.example.agents.shared_memory_utils.normalize_memory_content``)
and the kernel's memory formatter reads the same keys to render
readable labels. ``KEY_ALIASES`` maps the spellings models produce to
the schema keys; it is the one place those spellings are recorded.
"""
from typing import Dict

MEMORY_TYPE_CONVERSATION = "conversation"
MEMORY_TYPE_PROFILE = "profile"
MEMORY_TYPE_TASK_CONTEXT = "task_context"

# Canonical keys per memory type: the SyntheticProfile /
# SyntheticTaskContext fields.
SCHEMA_KEYS: Dict[str, tuple] = {
    MEMORY_TYPE_PROFILE: (
        "user_name", "preferred_tools", "preferred_language",
        "response_style",
    ),
    MEMORY_TYPE_TASK_CONTEXT: (
        "current_project", "active_experiment", "goals", "blockers",
        "next_steps",
    ),
}

KEY_ALIASES: Dict[str, Dict[str, str]] = {
    MEMORY_TYPE_PROFILE: {
        "name": "user_name",
        "username": "user_name",
        "tools": "preferred_tools",
        "language": "preferred_language",
        "preferred_programming_language": "preferred_language",
        "style": "response_style",
    },
    MEMORY_TYPE_TASK_CONTEXT: {
        "project": "current_project",
        "experiment": "active_experiment",
        "goal": "goals",
        "blocker": "blockers",
        "next_step": "next_steps",
    },
}
