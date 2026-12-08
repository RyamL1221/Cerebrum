"""A model's JSON reply, parsed (moved from ``cerebrum.llm.apis`` in
NeurIPS Subtask 22, which re-exports it): a module that imports no SDK
client, so agents that reach their model another way (the LangGraph
reproduction, AIOS docs/SECOND_RUNTIME.md) parse replies with the same
code."""
import json
import re
from typing import Any

FENCE = re.compile(r"^```[a-zA-Z]*\s*|\s*```$")


def parse_json_reply(raw: Any) -> Any:
    """Parse a model's JSON reply, tolerating a Markdown code fence.

    Azure gpt-4o fences about a third of its replies even when a JSON
    response format is requested. A reply that is not a string has
    already been parsed and is returned as it is.
    """
    if not isinstance(raw, str):
        return raw
    return json.loads(FENCE.sub("", raw.strip()))
