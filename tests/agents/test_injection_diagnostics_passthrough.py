"""Option-D end-to-end plumbing test (Subtask 22), Cerebrum side.

Verifies the chain that lets the harness read kernel-CONFIRMED injection
data instead of the audit fallback:

  kernel /query response (injection_diagnostics sibling, harness-shaped)
    -> AssistantAgent.run() passes it through in its return dict
    -> AgentPipeline._extract_injection_diagnostics parses it into an
       InjectionDiagnostics with populated InjectedMemoryEntry list
    -> effective_memory_counts() takes its DIAGNOSTICS branch (not the
       audit fallback) and returns the correct shared/private split.

No kernel, no network — llm_chat is monkeypatched to return a canned
response envelope shaped exactly like the AIOS-side envelope merge emits
(owner_agent / match_score / memory_id per entry).

Run standalone:  python tests/agents/test_injection_diagnostics_passthrough.py
"""
import sys
sys.path.insert(0, ".")

from benchmarks.shared_memory.models import TrialResult, MemoryCounts
from benchmarks.shared_memory.results import effective_memory_counts
from benchmarks.shared_memory.pipeline import AgentPipeline


# The response envelope shape the AIOS execute_request merge emits:
# top-level "injection_diagnostics" sibling of "response", with entries
# already translated to the harness field names.
_KERNEL_RESPONSE = {
    "response": {"response_message": "an answer"},
    "token_usage": {"prompt_tokens": 10, "completion_tokens": 5,
                    "total_tokens": 15},
    "injection_diagnostics": {
        "injected_count": 3,
        "injected_memories": [
            {"owner_agent": "profile_agent", "memory_type": "profile",
             "match_score": 0.61, "memory_id": "id-1"},
            {"owner_agent": "task_agent", "memory_type": "task_context",
             "match_score": 0.52, "memory_id": "id-2"},
            {"owner_agent": "assistant_agent", "memory_type": "conversation",
             "match_score": None, "memory_id": "id-3"},
        ],
    },
}


def _run_assistant_agent():
    """Run AssistantAgent.run() with llm_chat monkeypatched. Returns its
    result dict (helper, not a test)."""
    from cerebrum.example.agents.assistant_agent import agent as agent_mod

    orig = agent_mod.llm_chat
    agent_mod.llm_chat = lambda *a, **k: _KERNEL_RESPONSE
    try:
        return agent_mod.AssistantAgent("assistant_agent").run("next?")
    finally:
        agent_mod.llm_chat = orig


def _extract():
    """Parse the passed-through result into InjectionDiagnostics."""
    pipeline = AgentPipeline.__new__(AgentPipeline)  # no __init__ needed
    return AgentPipeline._extract_injection_diagnostics(
        pipeline, _run_assistant_agent()
    )


def test_assistant_agent_passes_diagnostics_through():
    """AssistantAgent.run() copies injection_diagnostics into its dict."""
    result = _run_assistant_agent()
    assert "injection_diagnostics" in result
    assert result["injection_diagnostics"]["injected_count"] == 3
    assert len(result["injection_diagnostics"]["injected_memories"]) == 3


def test_extract_parses_into_injection_diagnostics():
    """_extract_injection_diagnostics builds a populated
    InjectionDiagnostics from the passed-through dict."""
    diag = _extract()
    assert diag is not None
    assert diag.injected_count == 3
    assert len(diag.injected_memories) == 3
    e0 = diag.injected_memories[0]
    assert e0.owner_agent == "profile_agent"
    assert e0.match_score == 0.61
    assert e0.memory_id == "id-1"


def test_effective_memory_counts_takes_diagnostics_branch():
    """effective_memory_counts() uses the diagnostics branch (count>0)
    and splits shared/private by owner_agent — NOT the audit fallback.
    The assistant_agent-owned entry (own-conversation) IS counted here —
    the ~35% class the audit path structurally could never see (§S11)."""
    diag = _extract()
    # retrieval_log left None to prove the diagnostics branch fires.
    trial = TrialResult(
        trial_index=0,
        condition="kernel_shared_adaptive",
        method="kernel_shared_adaptive",
        injection_diagnostics=diag,
        retrieval_log=None,
        memory_counts=MemoryCounts(),
    )
    mc = effective_memory_counts(trial)
    assert mc.total == 3
    assert mc.shared == 2      # profile_agent + task_agent
    assert mc.private == 1     # assistant_agent own-conversation


if __name__ == "__main__":
    test_assistant_agent_passes_diagnostics_through()
    test_extract_parses_into_injection_diagnostics()
    test_effective_memory_counts_takes_diagnostics_branch()
    print("OK: Option-D passthrough chain verified end-to-end")
