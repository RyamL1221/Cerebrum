"""Shared constants and utilities for the multi-agent personalization system.

This module provides memory metadata field names, sharing policy values,
memory type values, and helper functions used by the Assistant Agent,
Profile Agent, and Task Agent.
"""

import json
from typing import Any, Callable, Optional, List, Dict

# --- Memory metadata field names ---
FIELD_OWNER_AGENT = "owner_agent"
FIELD_USER_ID = "user_id"
FIELD_MEMORY_TYPE = "memory_type"
FIELD_SHARING_POLICY = "sharing_policy"

# --- Sharing policy values ---
POLICY_PRIVATE = "private"
POLICY_SHARED = "shared"

# --- Memory type values ---
MEMORY_TYPE_CONVERSATION = "conversation"
MEMORY_TYPE_PROFILE = "profile"
MEMORY_TYPE_TASK_CONTEXT = "task_context"


_VALID_SHARING_POLICIES = {POLICY_PRIVATE, POLICY_SHARED}
_VALID_MEMORY_TYPES = {MEMORY_TYPE_PROFILE, MEMORY_TYPE_TASK_CONTEXT, MEMORY_TYPE_CONVERSATION}


def build_memory_metadata(
    owner_agent: str,
    user_id: str,
    memory_type: str,
    sharing_policy: str = POLICY_PRIVATE,
    **extra: Any,
) -> Dict[str, Any]:
    """Build a validated metadata dict for kernel memory operations.

    Args:
        owner_agent: The agent_name of the creating agent. Must be non-empty.
        user_id: Identifier for the user. Must be non-empty.
        memory_type: One of "profile", "task_context", "conversation".
        sharing_policy: "private" (default) or "shared".
        **extra: Additional provider-specific keys.

    Returns:
        A metadata dictionary with exactly the four standard fields
        plus any extra kwargs.

    Raises:
        ValueError: If sharing_policy, memory_type, owner_agent, or
            user_id is invalid.
    """
    if sharing_policy not in _VALID_SHARING_POLICIES:
        raise ValueError(
            f"Invalid sharing_policy: {sharing_policy!r}. "
            f"Must be one of {sorted(_VALID_SHARING_POLICIES)}."
        )
    if memory_type not in _VALID_MEMORY_TYPES:
        raise ValueError(
            f"Invalid memory_type: {memory_type!r}. "
            f"Must be one of {sorted(_VALID_MEMORY_TYPES)}."
        )
    if not isinstance(owner_agent, str) or not owner_agent:
        raise ValueError(
            f"Invalid owner_agent: {owner_agent!r}. "
            "owner_agent must be a non-empty string."
        )
    if not isinstance(user_id, str) or not user_id:
        raise ValueError(
            f"Invalid user_id: {user_id!r}. "
            "user_id must be a non-empty string."
        )

    metadata: Dict[str, Any] = {
        FIELD_OWNER_AGENT: owner_agent,
        FIELD_USER_ID: user_id,
        FIELD_MEMORY_TYPE: memory_type,
        FIELD_SHARING_POLICY: sharing_policy,
    }
    metadata.update(extra)
    return metadata


def filter_shared_memories(
    search_results: List[Dict[str, Any]],
    memory_type: Optional[str] = None,
    exclude_owner: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Filter search results to only shared memories, optionally by type.

    Args:
        search_results: Raw list from search_memories response.
        memory_type: If provided, only include memories of this type.
        exclude_owner: If provided, exclude memories owned by this agent.

    Returns:
        Filtered list of memory result dicts.
    """
    filtered: List[Dict[str, Any]] = []
    for mem in search_results:
        meta = mem.get("metadata", {})
        if meta.get(FIELD_SHARING_POLICY) != POLICY_SHARED:
            continue
        if memory_type and meta.get(FIELD_MEMORY_TYPE) != memory_type:
            continue
        if exclude_owner and meta.get(FIELD_OWNER_AGENT) == exclude_owner:
            continue
        filtered.append(mem)
    return filtered


# --- Single-memory types: schema keys and key aliases ---
#
# A user has ONE profile memory and ONE task_context memory; each is
# updated in place. Their content is a JSON object with exactly the keys
# below (the benchmark's SyntheticProfile / SyntheticTaskContext
# schemas). An extraction model sometimes spells a key differently; the
# alias maps below are the one place those spellings are recorded.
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

# The existence check asks for every memory of the user (the kernel
# returns the first k rows it holds), then filters by memory_type here.
EXISTENCE_CHECK_K = 100000


def normalize_memory_content(
    memory_type: str, data: Dict[str, Any]
) -> Dict[str, Any]:
    """Rename alias keys to the schema keys of ``memory_type``.

    Schema keys come first, in schema order; any other key keeps its
    name and follows in sorted order. When both an alias and its schema
    key are present, the schema key's value is kept. A ``memory_type``
    with no schema, or a non-dict ``data``, is returned unchanged.
    """
    schema = SCHEMA_KEYS.get(memory_type)
    if schema is None or not isinstance(data, dict):
        return data
    aliases = KEY_ALIASES.get(memory_type, {})
    renamed: Dict[str, Any] = {}
    for key, value in data.items():
        if key in schema:
            renamed[key] = value
    for key, value in data.items():
        target = aliases.get(key)
        if target is not None:
            renamed.setdefault(target, value)
        elif key not in schema:
            renamed[key] = value
    ordered = {key: renamed[key] for key in schema if key in renamed}
    for key in sorted(k for k in renamed if k not in schema):
        ordered[key] = renamed[key]
    return ordered


def find_existing_memories(
    search: Callable[..., Any],
    agent_name: str,
    user_id: str,
    memory_type: str,
    base_url: str,
    run_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """The user's stored memories of ``memory_type``, in storage order.

    ``search`` is ``cerebrum.memory.apis.search_memories_raw`` (the
    gate-bypassing retrieval). Every row of the user is requested, so
    the result does not depend on how many other memories they have.
    """
    response = search(
        agent_name=agent_name,
        query=f"{memory_type} {user_id}",
        k=EXISTENCE_CHECK_K,
        base_url=base_url,
        user_id=user_id,
        run_id=run_id,
    )
    results: List[Dict[str, Any]] = []
    if isinstance(response, dict):
        resp = response.get("response")
        if isinstance(resp, dict):
            results = resp.get("search_results") or []
    return [
        r for r in results
        if isinstance(r, dict)
        and (r.get("metadata") or {}).get(FIELD_MEMORY_TYPE) == memory_type
        and (r.get("memory_id") or r.get("id"))
    ]


def upsert_single_memory(
    agent: Any,
    user_id: str,
    memory_type: str,
    data: Dict[str, Any],
    *,
    search: Callable[..., Any],
    update: Callable[..., Any],
    create: Callable[..., Any],
    base_url: str,
) -> List[str]:
    """Write the user's ONE memory of ``memory_type``.

    ``data`` is normalized to the schema keys first. If the user already
    has a memory of this type it is updated in place (the oldest one,
    should there be several); otherwise one is created.

    The agent's ``trial_id`` / ``llm_core`` / ``run_id`` attributes (set
    by the benchmark harness) ride along as metadata identifiers on both
    paths, so the kernel can attribute the write to its trial.

    Returns:
        The id of the memory that was updated or created (empty when
        the kernel returned none, e.g. a gated-out create).
    """
    content = json.dumps(normalize_memory_content(memory_type, data))
    run_id = getattr(agent, "run_id", None)

    extra: Dict[str, Any] = {}
    if getattr(agent, "trial_id", None) is not None:
        extra["trial_id"] = agent.trial_id
    if getattr(agent, "llm_core", None):
        extra["llm_core"] = agent.llm_core
    if run_id is not None:
        extra["run_id"] = run_id
    metadata = build_memory_metadata(
        owner_agent=agent.agent_name,
        user_id=user_id,
        memory_type=memory_type,
        sharing_policy=(
            POLICY_SHARED if getattr(agent, "share_memory", False)
            else POLICY_PRIVATE
        ),
        **extra,
    )

    existing = find_existing_memories(
        search, agent.agent_name, user_id, memory_type, base_url,
        run_id=run_id,
    )
    if existing:
        memory_id = existing[0].get("memory_id") or existing[0].get("id")
        # The metadata names the user: the kernel keeps each user's
        # memories in their own collection and needs it to find this one.
        update(
            agent_name=agent.agent_name,
            memory_id=memory_id,
            content=content,
            metadata=metadata,
            base_url=base_url,
        )
        return [memory_id]

    response = create(
        agent_name=agent.agent_name,
        content=content,
        metadata=metadata,
        base_url=base_url,
    )
    if isinstance(response, dict):
        resp = response.get("response")
        if isinstance(resp, dict) and resp.get("memory_id"):
            return [resp["memory_id"]]
    return []
