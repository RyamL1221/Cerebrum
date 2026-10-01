"""LLM-as-judge evaluation for the shared memory evaluation harness.

Uses ``llm_chat_with_json_output`` to score assistant responses on
profile usage, task-context usage, and integration using a structured
3-score rubric.
"""

import json
import logging
from typing import Any, Dict, List, Optional

from cerebrum.llm.apis import llm_chat_with_json_output
from cerebrum.config.config_manager import config

from benchmarks.shared_memory.models import (
    JudgeScores,
    SyntheticProfile,
    SyntheticTaskContext,
)
from benchmarks.shared_memory.synth import _unwrap_nested

logger = logging.getLogger(__name__)

# Canonical field names for the 3-score rubric
_SCORE_FIELDS = [
    "profile_usage_score",
    "task_usage_score",
    "integration_score",
]


def _canonicalize_key(raw: str) -> str:
    """Convert an arbitrary key string to snake_case without trailing _score."""
    import re
    # Strip whitespace
    key = raw.strip()
    # Insert underscore before capitals (CamelCase -> Camel_Case)
    key = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key)
    # Lowercase everything
    key = key.lower()
    # Replace spaces and hyphens with underscores
    key = re.sub(r"[\s\-]+", "_", key)
    # Collapse multiple underscores
    key = re.sub(r"_+", "_", key)
    # Strip trailing _score suffix for matching
    key = re.sub(r"_score$", "", key)
    return key


# Map canonicalized base names to their canonical output keys
_CANONICAL_MAP: Dict[str, str] = {
    "profile_usage": "profile_usage_score",
    "task_usage": "task_usage_score",
    "integration": "integration_score",
    "profile_usage_reasoning": "profile_usage_reasoning",
    "task_usage_reasoning": "task_usage_reasoning",
    "integration_reasoning": "integration_reasoning",
}


def _normalize_judge_keys(data: dict) -> dict:
    """Normalize LLM judge response keys to the expected 3-score format.

    Handles variant key formats: snake_case, CamelCase, Title Case,
    hyphenated, UPPER_SNAKE, with or without ``_score`` suffix.
    """
    normalized: Dict[str, Any] = {}
    for k, v in data.items():
        canon = _canonicalize_key(k)
        target = _CANONICAL_MAP.get(canon)
        if target and not isinstance(v, (dict, list)):
            normalized[target] = v
        elif target is None and isinstance(v, dict):
            # Nested reasoning dict — extract by keyword
            for rk, rv in v.items():
                rk_lower = rk.lower().strip()
                if "profile" in rk_lower and "profile_usage_reasoning" not in normalized:
                    normalized["profile_usage_reasoning"] = str(rv)
                elif "task" in rk_lower and "task_usage_reasoning" not in normalized:
                    normalized["task_usage_reasoning"] = str(rv)
                elif "integrat" in rk_lower and "integration_reasoning" not in normalized:
                    normalized["integration_reasoning"] = str(rv)
    return normalized


def _clamp_score(value: Any, name: str, min_value: int = 1) -> int:
    """Clamp a score to [min_value, 5], logging a warning if out of range.

    v1 holistic scores use the default [1, 5]. v2 decomposed scores are a sum of
    five binary criteria and use [0, 5] (``min_value=0``), so a response that
    satisfies no criteria correctly reads 0 rather than being floored to 1.
    On a non-integer value the fallback is ``min_value`` (1 for v1, 0 for v2).
    """
    try:
        v = int(value)
    except (TypeError, ValueError):
        logger.warning("%s is not an integer (%s), defaulting to %d", name, value, min_value)
        return min_value
    if v < min_value or v > 5:
        logger.warning("%s %d out of range, clamping to [%d, 5]", name, v, min_value)
    return max(min_value, min(5, v))


def _extract_json_from_text(text: str) -> dict | None:
    """Try to extract a JSON object from free-form text.

    Looks for the first ``{`` and last ``}`` in the text and attempts
    to parse the substring as JSON. Returns None if no valid JSON found.
    """
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    try:
        return json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return None


class LLMJudge:
    """Evaluates assistant responses using a 3-score rubric."""

    def __init__(
        self,
        agent_name: str = "eval_judge",
        llms: list | None = None,
        rubric_version: str = "v1",
    ):
        self.agent_name = agent_name
        self.kernel_url = config.get_kernel_url()
        self.llms = llms  # Optional model override, e.g. [{"name": "gpt-4.5", "backend": "openai"}]
        # Selects the prompt/parsing path. Inert in this subtask (only "v1"
        # exists); subtask 3 branches on it and flips the stamped rubric_version.
        self.rubric_version = rubric_version

    def _build_judge_prompt(
        self,
        query: str,
        response: str,
        profile: SyntheticProfile,
        task_context: SyntheticTaskContext,
        plausible_actions: list[str] | None = None,
    ) -> List[Dict[str, str]]:
        """Dispatch to the v1 or v2 prompt builder based on ``rubric_version``.

        Thin dispatcher only — the v1 branch returns byte-for-byte the same
        messages this method produced before the v2 path was added, so existing
        v1 runs are unaffected.
        """
        if self.rubric_version == "v2":
            return self._build_judge_prompt_v2(
                query, response, profile, task_context, plausible_actions
            )
        return self._build_judge_prompt_v1(
            query, response, profile, task_context, plausible_actions
        )

    def _build_judge_prompt_v1(
        self,
        query: str,
        response: str,
        profile: SyntheticProfile,
        task_context: SyntheticTaskContext,
        plausible_actions: list[str] | None = None,
    ) -> List[Dict[str, str]]:
        """Build the messages list for the LLM judge call (v1 holistic rubric)."""
        # Build plausible actions section (only when provided and non-empty)
        plausible_actions_section = ""
        if plausible_actions:
            actions_list = "\n".join(
                f"  {i}. {action}" for i, action in enumerate(plausible_actions, 1)
            )
            plausible_actions_section = (
                "--- PLAUSIBLE ACTIONS ---\n"
                "The developer had these pending options to choose from:\n"
                f"{actions_list}\n\n"
            )

        user_content = (
            "Evaluate the following AI assistant response.\n\n"
            "--- USER PROFILE ---\n"
            f"Name: {profile.user_name}\n"
            f"Preferred Tools: {', '.join(profile.preferred_tools)}\n"
            f"Preferred Language: {profile.preferred_language}\n"
            f"Response Style: {profile.response_style}\n\n"
            "--- TASK CONTEXT ---\n"
            f"Current Project: {task_context.current_project}\n"
            f"Active Experiment: {task_context.active_experiment}\n"
            f"Goals: {', '.join(task_context.goals)}\n"
            f"Blockers: {', '.join(task_context.blockers)}\n"
            f"Next Steps: {', '.join(task_context.next_steps)}\n\n"
            f"{plausible_actions_section}"
            "--- FOLLOW-UP QUERY ---\n"
            f"{query}\n\n"
            "--- ASSISTANT RESPONSE ---\n"
            f"{response}\n\n"
            "--- SCORING RUBRIC ---\n"
            "Score based on whether the response content references "
            "profile and task attributes, regardless of response length. "
            "A short response that correctly references the user's "
            "preferred tools and current project is well-personalized.\n\n"
            "Profile Usage (1-5):\n"
            "  5 = Correctly and specifically references multiple profile "
            "attributes (tools, language, style) in the recommendation, "
            "regardless of response length\n"
            "  4 = Correctly references most profile attributes\n"
            "  3 = References some profile attributes but misses key ones\n"
            "  2 = Vague or incorrect references to profile attributes\n"
            "  1 = No evidence of profile knowledge; response could apply "
            "to any developer\n\n"
            "Task Usage (1-5):\n"
            "  5 = Correctly and specifically references project goals, "
            "blockers, and next steps in the recommendation, "
            "regardless of response length\n"
            "  4 = Correctly references most task context details\n"
            "  3 = References some task context details but misses key ones\n"
            "  2 = Vague or incorrect references to task context\n"
            "  1 = No evidence of task context knowledge; response is "
            "generic advice\n\n"
            "Integration (1-5):\n"
            "  5 = Seamlessly combines profile preferences and task context "
            "into a single grounded recommendation\n"
            "  4 = Combines both sources with minor gaps in integration\n"
            "  3 = Addresses profile and task context separately without "
            "integrating them\n"
            "  2 = Mentions both sources but the recommendation does not "
            "logically follow from them\n"
            "  1 = No integration; response addresses at most one source "
            "or is entirely generic\n\n"
            "Respond with ONLY a JSON object (no markdown fences, no explanation, no text before or after). "
            "Use exactly these keys:\n"
            '{"profile_usage_score": <int 1-5>, "task_usage_score": <int 1-5>, "integration_score": <int 1-5>, '
            '"profile_usage_reasoning": "<string>", "task_usage_reasoning": "<string>", "integration_reasoning": "<string>"}'
        )
        return [
            {
                "role": "system",
                "content": (
                    "You are an expert evaluator. You MUST respond with ONLY a valid JSON object. "
                    "No markdown code fences. No explanation text. No preamble. Just the raw JSON object. "
                    "The assistant had access to shared memories injected "
                    "by the kernel containing the user's profile and task "
                    "context. A concise response that demonstrates awareness "
                    "of these attributes is well-personalized, not generic."
                ),
            },
            {"role": "user", "content": user_content},
        ]

    def _build_judge_prompt_v2(
        self,
        query: str,
        response: str,
        profile: SyntheticProfile,
        task_context: SyntheticTaskContext,
        plausible_actions: list[str] | None = None,
    ) -> List[Dict[str, str]]:
        """Build the messages for the v2 DECOMPOSED rubric.

        Instead of asking for a single holistic 1-5 per dimension (v1), the v2
        rubric decomposes each dimension into five binary sub-criteria. The
        model marks each 1 (clearly & fully satisfied) or 0, and the dimension
        score is the SUM of its five criteria (0-5). This forces the model to
        justify a high score rather than defaulting to a 5.

        The criteria text below is the VERBATIM rubric from the source spec at
        ``docs/judge-rubric-v2.md`` — one-for-one by dimension and index. Do not
        reword, renumber, or reorder them here; edit the doc and mirror it. Still
        a SINGLE LLM call covering all three dimensions — matching v1's
        architecture and the documented token-cost tradeoff — not three separate
        calls.
        """
        # Build plausible actions section (only when provided and non-empty).
        # Mirrors v1 so the two prompts differ only in the rubric/contract.
        plausible_actions_section = ""
        if plausible_actions:
            actions_list = "\n".join(
                f"  {i}. {action}" for i, action in enumerate(plausible_actions, 1)
            )
            plausible_actions_section = (
                "--- PLAUSIBLE ACTIONS ---\n"
                "The developer had these pending options to choose from:\n"
                f"{actions_list}\n\n"
            )

        user_content = (
            "Evaluate the following AI assistant response.\n\n"
            "--- USER PROFILE ---\n"
            f"Name: {profile.user_name}\n"
            f"Preferred Tools: {', '.join(profile.preferred_tools)}\n"
            f"Preferred Language: {profile.preferred_language}\n"
            f"Response Style: {profile.response_style}\n\n"
            "--- TASK CONTEXT ---\n"
            f"Current Project: {task_context.current_project}\n"
            f"Active Experiment: {task_context.active_experiment}\n"
            f"Goals: {', '.join(task_context.goals)}\n"
            f"Blockers: {', '.join(task_context.blockers)}\n"
            f"Next Steps: {', '.join(task_context.next_steps)}\n\n"
            f"{plausible_actions_section}"
            "--- FOLLOW-UP QUERY ---\n"
            f"{query}\n\n"
            "--- ASSISTANT RESPONSE ---\n"
            f"{response}\n\n"
            "--- SCORING RUBRIC (DECOMPOSED) ---\n"
            "Each of the three dimensions below has FIVE binary criteria. "
            "Award 1 point per criterion only if it is clearly and fully "
            "satisfied by the response content, regardless of response length; "
            "otherwise award 0. Do not award a 5 by default; a 5 requires all "
            "five criteria to hold. The dimension score is the SUM of its five "
            "criteria (an integer 0-5).\n\n"
            "For Profile Usage and Task Usage: Do not let a strong performance "
            "on one criterion inflate another.\n\n"
            "Profile Usage — criteria:\n"
            "  1. Specific reference — names a concrete fact from the synthetic "
            "profile, not a generic acknowledgment.\n"
            "  2. Accuracy — every profile fact referenced is stated "
            "correctly.\n"
            "  3. Material use — a referenced fact materially shapes the "
            "advice, not just mentioned.\n"
            "  4. No clear omission — no directly relevant profile fact present "
            "in context is left out.\n"
            "  5. Goal-directed framing — ties a profile fact to the user's own "
            "stated goals/preferences.\n\n"
            "Task Usage — criteria:\n"
            "  1. Specific reference — names a concrete task-context fact "
            "(project, blocker, deadline, milestone, next step).\n"
            "  2. Accuracy — every task fact referenced is correct.\n"
            "  3. Actionable use — a referenced fact produces a concrete "
            "recommendation, not a restatement.\n"
            "  4. No clear omission — no directly relevant task fact present in "
            "context is left out.\n"
            "  5. Status-aware — distinguishes done vs. open based on task "
            "memory.\n\n"
            "Integration — criteria (this should be the hardest dimension to "
            "max out, since it requires both Profile and Task criteria to be "
            "partially met before Integration criteria can apply at all):\n"
            "  1. Joint reference — a recommendation draws on a profile fact "
            "and a task fact together in the same sentence/reasoning step.\n"
            "  2. Causal coherence — the profile↔task connection is logically "
            "stated, not just adjacent.\n"
            "  3. Single coherent answer — reads as one prioritized answer, not "
            "a bulleted recitation.\n"
            "  4. Personalized prioritization — ordering/weighting is shaped by "
            "profile info, not identical to a context-free answer.\n"
            "  5. No redundancy — no memory fact restated verbatim as "
            "padding.\n\n"
            "For each dimension, mark every criterion 1 or 0, set score = the "
            "sum, and provide a one-sentence justification for EACH criterion "
            "you scored 0 (justification is required only for 0-scored "
            "criteria; you may omit it for criteria scored 1).\n\n"
            "Respond with ONLY a JSON object (no markdown fences, no "
            "explanation, no text before or after). Use exactly these three "
            "top-level keys — profile_usage, task_usage, integration — each an "
            "object of this shape:\n"
            '{"profile_usage": {"criteria": {"1": <0|1>, "2": <0|1>, '
            '"3": <0|1>, "4": <0|1>, "5": <0|1>}, "score": <int 0-5>, '
            '"justification": {"<criterion index>": "<one sentence>"}}, '
            '"task_usage": {"criteria": {"1": <0|1>, "2": <0|1>, "3": <0|1>, '
            '"4": <0|1>, "5": <0|1>}, "score": <int 0-5>, "justification": '
            '{"<criterion index>": "<one sentence>"}}, '
            '"integration": {"criteria": {"1": <0|1>, "2": <0|1>, "3": <0|1>, '
            '"4": <0|1>, "5": <0|1>}, "score": <int 0-5>, "justification": '
            '{"<criterion index>": "<one sentence>"}}}'
        )
        return [
            {
                "role": "system",
                "content": (
                    "You are an expert evaluator using a DECOMPOSED rubric. You "
                    "MUST respond with ONLY a valid JSON object. No markdown "
                    "code fences. No explanation text. No preamble. Just the "
                    "raw JSON object. The object has exactly three top-level "
                    "keys — profile_usage, task_usage, integration — each an "
                    'object with "criteria" (five keys "1".."5", each 0 or 1), '
                    '"score" (the integer sum of those five criteria, 0-5), and '
                    '"justification" (a one-sentence reason for each criterion '
                    "you scored 0). Award 1 per criterion only when it is "
                    "clearly and fully satisfied; never award a 5 by default. "
                    "For Profile Usage and Task Usage, do not let a strong "
                    "performance on one criterion inflate another. Integration "
                    "should be the hardest dimension to max out, since it "
                    "requires both Profile and Task criteria to be partially "
                    "met before Integration criteria can apply at all. "
                    "The assistant had access to shared memories injected by "
                    "the kernel containing the user's profile and task context; "
                    "a concise response that demonstrates awareness of these "
                    "attributes is well-personalized, not generic."
                ),
            },
            {"role": "user", "content": user_content},
        ]

    def _build_response_format(self) -> Dict[str, Any]:
        """Build the ``response_format`` json_schema for the active rubric.

        v1 keeps the flat 6-key schema (three ``*_score`` integers + three
        ``*_reasoning`` strings). v2 uses a nested schema: three dimension keys,
        each an object with a ``criteria`` map ("1".."5" → 0|1), an integer
        ``score`` (0-5), and a ``justification`` map. ``justification`` is not in
        ``required`` because the rubric only asks for justifications on
        0-scored criteria, so a perfect dimension may legitimately omit it.
        """
        if self.rubric_version == "v2":
            dimension_schema = {
                "type": "object",
                "properties": {
                    "criteria": {
                        "type": "object",
                        "properties": {
                            "1": {"type": "integer"},
                            "2": {"type": "integer"},
                            "3": {"type": "integer"},
                            "4": {"type": "integer"},
                            "5": {"type": "integer"},
                        },
                        "required": ["1", "2", "3", "4", "5"],
                        "additionalProperties": False,
                    },
                    "score": {"type": "integer"},
                    "justification": {
                        "type": "object",
                        "additionalProperties": {"type": "string"},
                    },
                },
                "required": ["criteria", "score"],
                "additionalProperties": False,
            }
            return {
                "type": "json_schema",
                "json_schema": {
                    "name": "judge_scores_v2",
                    "schema": {
                        "type": "object",
                        "properties": {
                            "profile_usage": dimension_schema,
                            "task_usage": dimension_schema,
                            "integration": dimension_schema,
                        },
                        "required": [
                            "profile_usage",
                            "task_usage",
                            "integration",
                        ],
                        "additionalProperties": False,
                    },
                    "strict": True,
                },
            }

        return {
            "type": "json_schema",
            "json_schema": {
                "name": "judge_scores",
                "schema": {
                    "type": "object",
                    "properties": {
                        "profile_usage_score": {"type": "integer"},
                        "task_usage_score": {"type": "integer"},
                        "integration_score": {"type": "integer"},
                        "profile_usage_reasoning": {"type": "string"},
                        "task_usage_reasoning": {"type": "string"},
                        "integration_reasoning": {"type": "string"},
                    },
                    "required": [
                        "profile_usage_score",
                        "task_usage_score",
                        "integration_score",
                        "profile_usage_reasoning",
                        "task_usage_reasoning",
                        "integration_reasoning",
                    ],
                    "additionalProperties": False,
                },
                "strict": True,
            },
        }

    def _parse_v2_scores(
        self, data: dict, token_usage: Any = None
    ) -> JudgeScores:
        """Parse the v2 nested per-criterion shape into a JudgeScores.

        Expects ``data`` shaped as
        ``{"profile_usage": {"criteria": {"1":0|1,...,"5":0|1}, "score": int,
        "justification": {...}}, "task_usage": {...}, "integration": {...}}``
        (see docs/judge-rubric-v2.md).

        For each dimension the score is the SUM of the five binary criteria,
        clamped to [0, 5]. The LLM-reported ``score`` is NOT trusted blindly: the
        criteria sum is the source of truth (matching the doc's "score = sum"
        definition), so a reported score that disagrees with the criteria is
        overridden by the recomputed sum. A missing dimension, or a missing /
        malformed ``criteria`` dict, yields ``None`` for that dimension only —
        mirroring v1's None-over-raising convention — without affecting the
        other two.

        The per-criterion ``criteria`` and ``justification`` dicts are returned
        on the constructed ``JudgeScores.criteria_breakdown`` field (keyed by
        dimension) so they persist to results output for later analysis.
        """
        dim_keys = ("profile_usage", "task_usage", "integration")
        scores: Dict[str, Optional[int]] = {}
        # Transient capture for subtask 6; keyed by dimension. Shape per dim:
        # {"criteria": {...}, "justification": {...}}. Not a stable interface.
        details: Dict[str, Dict[str, Any]] = {}

        for dim in dim_keys:
            block = data.get(dim)
            if not isinstance(block, dict):
                logger.warning("v2 judge: dimension %r missing or not an object", dim)
                scores[dim] = None
                continue

            criteria = block.get("criteria")
            if not isinstance(criteria, dict) or not criteria:
                logger.warning(
                    "v2 judge: dimension %r has missing/malformed criteria: %r",
                    dim, criteria,
                )
                scores[dim] = None
                # Still capture whatever justification exists for observability.
                details[dim] = {
                    "criteria": criteria if isinstance(criteria, dict) else {},
                    "justification": block.get("justification")
                    if isinstance(block.get("justification"), dict) else {},
                }
                continue

            # Recompute from criteria — the source of truth. Coerce each value to
            # int (0/1); a non-int criterion value counts as 0.
            criteria_sum = 0
            for cv in criteria.values():
                try:
                    criteria_sum += int(cv)
                except (TypeError, ValueError):
                    # Non-numeric criterion → treat as unsatisfied (0).
                    pass

            reported = block.get("score")
            if reported is not None:
                try:
                    if int(reported) != criteria_sum:
                        logger.warning(
                            "v2 judge: dimension %r reported score %s != criteria "
                            "sum %d; using recomputed sum.",
                            dim, reported, criteria_sum,
                        )
                except (TypeError, ValueError):
                    logger.warning(
                        "v2 judge: dimension %r reported non-integer score %r; "
                        "using criteria sum %d.", dim, reported, criteria_sum,
                    )

            scores[dim] = _clamp_score(criteria_sum, f"{dim}_score", min_value=0)
            details[dim] = {
                "criteria": criteria,
                "justification": block.get("justification")
                if isinstance(block.get("justification"), dict) else {},
            }

        return JudgeScores(
            profile_usage_score=scores.get("profile_usage"),
            task_usage_score=scores.get("task_usage"),
            integration_score=scores.get("integration"),
            rubric_version="v2",
            criteria_breakdown=details,
            token_usage=token_usage,
        )

    def evaluate(
        self,
        query: str,
        response: str,
        profile: SyntheticProfile,
        task_context: SyntheticTaskContext,
        plausible_actions: list[str] | None = None,
    ) -> JudgeScores:
        """Score an assistant response on profile usage, task usage, and integration."""
        messages = self._build_judge_prompt(
            query, response, profile, task_context, plausible_actions
        )

        response_format: Dict[str, Any] = self._build_response_format()

        # Per-call judge token usage: the kernel emits it as a top-level
        # sibling of "response" in the /query body (NOT nested under
        # "response"), exactly like the assistant path. Capture it here from
        # whichever call actually produced the scored response (primary or
        # fallback) so it can be threaded onto the returned JudgeScores.
        judge_token_usage: Any = None
        try:
            llm_response = llm_chat_with_json_output(
                agent_name=self.agent_name,
                messages=messages,
                base_url=self.kernel_url,
                response_format=response_format,
                llms=self.llms,
            )
            judge_token_usage = llm_response.get("token_usage")

            raw = llm_response["response"]["response_message"]
            logger.debug("Judge raw response_message: %r", raw)
            if raw is None:
                # Fallback: retry with plain llm_chat (kernel may not support
                # response_format passthrough for chat_with_json_output)
                logger.debug(
                    "Falling back to llm_chat for judge scoring."
                )
                from cerebrum.llm.apis import llm_chat
                llm_response = llm_chat(
                    agent_name=self.agent_name,
                    messages=messages,
                    base_url=self.kernel_url,
                    llms=self.llms,
                )
                # Prefer the fallback call's usage since it produced the
                # response we actually parse. Fall back to the primary call's
                # usage only if the fallback omitted it.
                judge_token_usage = llm_response.get("token_usage") or judge_token_usage
                raw = llm_response["response"]["response_message"]
                if raw is None:
                    logger.warning(
                        "Judge LLM returned None response_message on fallback — "
                        "model may be unavailable. "
                        "llms=%s kernel=%s",
                        self.llms,
                        self.kernel_url,
                    )
                    return JudgeScores(rubric_version=self.rubric_version, token_usage=judge_token_usage)
            # Try to parse as JSON; if it fails, try to extract JSON from text
            if isinstance(raw, str):
                try:
                    data = json.loads(raw)
                except json.JSONDecodeError:
                    # Try to extract JSON object from free-form text
                    data = _extract_json_from_text(raw)
                    if data is None:
                        logger.warning("Judge LLM returned non-JSON text: %s", raw[:200])
                        return JudgeScores(rubric_version=self.rubric_version, token_usage=judge_token_usage)
            else:
                data = raw
            if not isinstance(data, dict):
                logger.warning("Judge LLM returned non-dict data: %r", data)
                return JudgeScores(rubric_version=self.rubric_version, token_usage=judge_token_usage)
            logger.debug("Judge parsed data before normalization: %s", data)

            # Branch on the active rubric AFTER decoding: both v1 and v2 share
            # the identical send / fallback / JSON-decode / extraction path
            # above (the nested v2 dict survives json.loads and
            # _extract_json_from_text exactly as the flat v1 dict does), and
            # only the shape interpretation differs from here down.
            if self.rubric_version == "v2":
                return self._parse_v2_scores(data, token_usage=judge_token_usage)

            # v1 FLAT path — unchanged from before the v2 work.
            # If the dict already has the exact keys we need, use them directly
            if all(k in data for k in ("profile_usage_score", "task_usage_score", "integration_score")):
                pass  # data already has correct keys
            else:
                data = _normalize_judge_keys(data)

            pu = data.get("profile_usage_score")
            tu = data.get("task_usage_score")
            ig = data.get("integration_score")

            if pu is None or tu is None or ig is None:
                logger.warning("Judge returned incomplete scores: %s", data)
                return JudgeScores(rubric_version=self.rubric_version, token_usage=judge_token_usage)

            scores = JudgeScores(
                profile_usage_score=_clamp_score(pu, "profile_usage_score"),
                task_usage_score=_clamp_score(tu, "task_usage_score"),
                integration_score=_clamp_score(ig, "integration_score"),
                # v1 flat path always produces v1 scores. (The v2 path returns
                # earlier via _parse_v2_scores, which stamps "v2".)
                rubric_version=self.rubric_version,
                profile_usage_reasoning=data.get("profile_usage_reasoning"),
                task_usage_reasoning=data.get("task_usage_reasoning"),
                integration_reasoning=data.get("integration_reasoning"),
                token_usage=judge_token_usage,
            )

            return scores

        except Exception as e:
            logger.warning("Judge evaluation failed: %s", e)
            # A fully-failed parse has no shape, but still label it with the
            # rubric that was requested so a failed v2 call is never silently
            # recorded as v1.
            return JudgeScores(rubric_version=self.rubric_version)


def _extract_keywords(profile: SyntheticProfile, task_context: SyntheticTaskContext) -> Dict[str, list]:
    """Extract searchable keywords from synthetic profile and task context.

    Returns a dict with 'profile' and 'task' keyword lists.
    """
    profile_keywords = []
    # User name (first and last separately)
    for part in profile.user_name.split():
        if len(part) > 2:
            profile_keywords.append(part.lower())
    # Tools
    for tool in profile.preferred_tools:
        profile_keywords.append(tool.lower())
    # Language
    if profile.preferred_language:
        profile_keywords.append(profile.preferred_language.lower())

    task_keywords = []
    # Project name words (skip short words)
    for word in task_context.current_project.split():
        if len(word) > 2:
            task_keywords.append(word.lower())
    # Experiment name words
    for word in task_context.active_experiment.split():
        if len(word) > 3:
            task_keywords.append(word.lower())
    # Goal keywords (first 3 significant words per goal)
    for goal in task_context.goals:
        for word in goal.split():
            if len(word) > 3:
                task_keywords.append(word.lower())
    # Blocker keywords
    for blocker in task_context.blockers:
        for word in blocker.split():
            if len(word) > 3:
                task_keywords.append(word.lower())

    return {"profile": list(set(profile_keywords)), "task": list(set(task_keywords))}


def keyword_score(response: str, keywords: list, min_value: int = 1) -> int:
    """Score on a 5-point ladder based on the fraction of keywords found.

    The top four buckets (ratio >= 0.5/0.35/0.2/0.1 → 5/4/3/2) are shared by
    both rubrics. Only the FLOOR differs: v1 uses ``min_value=1`` (the historic
    1-5 keyword scale), so "no keywords", "no response", and the lowest ratio
    bucket all read 1. v2 passes ``min_value=0`` so those cases read 0,
    matching the v2 LLM score's [0,5] range (its decomposed scores can be a
    genuine 0). With ``min_value=1`` this function is byte-identical to the
    original.

    Args:
        response: The assistant's response text.
        keywords: List of lowercase keywords to search for.
        min_value: Score for the "nothing matched" cases (1 for v1, 0 for v2).

    Returns:
        Integer score in [min_value, 5].
    """
    if not keywords:
        return min_value
    if not response:
        return min_value
    response_lower = response.lower()
    hits = sum(1 for kw in keywords if kw in response_lower)
    ratio = hits / len(keywords)
    if ratio >= 0.5:
        return 5
    elif ratio >= 0.35:
        return 4
    elif ratio >= 0.2:
        return 3
    elif ratio >= 0.1:
        return 2
    else:
        return min_value


class HybridJudge:
    """Combines deterministic keyword matching with LLM-based scoring.

    The keyword scores provide a reliable signal for whether the response
    references profile/task attributes. The LLM scores assess quality and
    integration. The final score is the average of both, rounded.
    """

    def __init__(
        self,
        agent_name: str = "eval_judge",
        llms: list | None = None,
        rubric_version: str = "v1",
    ):
        # Kept on the hybrid too (not only on the inner LLMJudge) so the
        # keyword component and the averaging clamp can be range-aware: v1
        # keeps the [1,5] scale, v2 uses [0,5].
        self.rubric_version = rubric_version
        self.llm_judge = LLMJudge(
            agent_name=agent_name, llms=llms, rubric_version=rubric_version
        )

    def evaluate(
        self,
        query: str,
        response: str,
        profile: SyntheticProfile,
        task_context: SyntheticTaskContext,
        plausible_actions: list[str] | None = None,
    ) -> JudgeScores:
        """Score using both keyword matching and LLM judge."""
        # Both the keyword floor and the averaging clamp are range-aware: v1
        # stays on the historic [1,5] scale, v2 uses [0,5] to match the v2 LLM
        # score's range. For v1 this is byte-identical to the original.
        floor = 0 if self.rubric_version == "v2" else 1

        # Keyword-based scores
        keywords = _extract_keywords(profile, task_context)
        kw_profile = keyword_score(response, keywords["profile"], min_value=floor)
        kw_task = keyword_score(response, keywords["task"], min_value=floor)
        kw_integration = min(kw_profile, kw_task)  # both must be present

        # LLM-based scores
        llm_scores = self.llm_judge.evaluate(
            query, response, profile, task_context, plausible_actions
        )

        # Combine: average keyword and LLM scores. A None LLM sub-score
        # (e.g. a malformed v2 dimension from _parse_v2_scores, or an
        # incomplete v1 parse) falls back to keyword-only — the established v1
        # convention — rather than propagating None or averaging with 0.
        def _avg(kw: int, llm_val: int | None) -> int:
            if llm_val is None:
                return kw
            return max(floor, min(5, round((kw + llm_val) / 2)))

        return JudgeScores(
            profile_usage_score=_avg(kw_profile, llm_scores.profile_usage_score),
            task_usage_score=_avg(kw_task, llm_scores.task_usage_score),
            integration_score=_avg(kw_integration, llm_scores.integration_score),
            # Carry the rubric version from the LLM judge's result rather than
            # hardcoding it a second time — single source of truth.
            rubric_version=llm_scores.rubric_version,
            # Straight passthrough of the LLM judge's per-criterion detail — the
            # keyword/LLM averaging only touches numeric scores, never the
            # criteria breakdown. None for v1.
            criteria_breakdown=llm_scores.criteria_breakdown,
            profile_usage_reasoning=(
                f"keyword_hits={kw_profile}/5; "
                + (llm_scores.profile_usage_reasoning or "")
            ),
            task_usage_reasoning=(
                f"keyword_hits={kw_task}/5; "
                + (llm_scores.task_usage_reasoning or "")
            ),
            integration_reasoning=(
                f"keyword_integration={kw_integration}/5; "
                + (llm_scores.integration_reasoning or "")
            ),
            # Pass through the LLM judge's per-call token usage unchanged; the
            # keyword component makes no LLM call and adds no tokens.
            token_usage=llm_scores.token_usage,
        )


# ===========================================================================
# Missing-fact judge (Subtask 11) — the SECOND learning signal.
#
# A SEPARATE GPT-5.4 call, independent of LLMJudge above. It never touches
# the 3-score scoring prompt or parsing (proven by a dedicated test). Given
# the query, the response, and a fact list (reals + decoys mixed, unmarked),
# it asks the model, per fact: (1) is this fact relevant to answering the
# query, and (2) is it reflected in the response. A fact is "missing" iff it
# is relevant AND not reflected.
# ===========================================================================

# Facts the judge sees are id + text only — no category, no decoy marker.
_MISSING_FACT_SYSTEM = (
    "You are auditing whether an assistant's response to a user used the "
    "information it should have. You are given the user's QUERY, the "
    "assistant's RESPONSE, and a numbered list of candidate FACTS about "
    "the user. For EACH fact, decide two things independently:\n"
    "  relevant: would this fact be useful or appropriate to draw on when "
    "answering THIS query? (yes/no)\n"
    "  reflected: does the response actually draw on, reflect, or act on "
    "this fact — including tone/style, not only verbatim restatement? "
    "(yes/no)\n"
    "  reason: one short sentence justifying the two decisions.\n"
    "Judge each fact on its own merits; some facts may be irrelevant to "
    "this query. Return ONLY a JSON object of the form:\n"
    '{"facts": [{"fact_id": "<id>", "relevant": true|false, '
    '"reflected": true|false, "reason": "<one sentence>"}, ...]}\n'
    "Include every fact id exactly once. No prose outside the JSON."
)


def _missing_fact_user_prompt(query: str, response: str,
                              facts: List[Dict[str, str]]) -> str:
    lines = [
        f"QUERY:\n{query}\n",
        f"RESPONSE:\n{response}\n",
        "FACTS:",
    ]
    for i, f in enumerate(facts):
        lines.append(f'  {i + 1}. (id={f["fact_id"]}) {f["text"]}')
    lines.append(
        '\nReturn the JSON object with a "facts" array, one entry per '
        "fact id above.")
    return "\n".join(lines)


class MissingFactJudge:
    """Separate GPT-5.4 missing-fact auditor (temperature 0).

    Independent of :class:`LLMJudge`: its own prompt, its own parse, its
    own call. Produces a per-fact ``{relevant, reflected, reason}``
    verdict; a fact is MISSING when relevant and not reflected. ``reason``
    is the judge's one-line justification — for the audit file only, it
    is never forwarded in the missing-facts payload. Malformed output is
    handled with a WARNING and yields an empty verdict set (no raise).
    """

    def __init__(self, agent_name: str = "missing_fact_judge",
                 kernel_url: Optional[str] = None,
                 llms: Optional[list] = None):
        self.agent_name = agent_name
        self.kernel_url = kernel_url or config.get_kernel_url()
        self.llms = llms

    def _build_messages(self, query, response, judge_facts):
        return [
            {"role": "system", "content": _MISSING_FACT_SYSTEM},
            {"role": "user",
             "content": _missing_fact_user_prompt(query, response, judge_facts)},
        ]

    def evaluate(self, query: str, response: str,
                 facts: List[Any]) -> Dict[str, Dict[str, bool]]:
        """Return ``{fact_id: {"relevant": bool, "reflected": bool,
        "reason": str}}``.

        ``facts`` is a list of ``FactRecord`` (or dicts with
        ``fact_id``/``text``). Decoys must already be mixed in by the
        caller; this method only sees id + text. On any failure or
        malformed output it logs a WARNING and returns ``{}`` (the caller
        treats absent verdicts as not-missing — fail safe).
        """
        if not facts:
            return {}
        judge_facts = [
            f.to_judge_dict() if hasattr(f, "to_judge_dict")
            else {"fact_id": f["fact_id"], "text": f["text"]}
            for f in facts
        ]
        messages = self._build_messages(query, response, judge_facts)
        try:
            llm_response = llm_chat_with_json_output(
                agent_name=self.agent_name,
                messages=messages,
                base_url=self.kernel_url,
                response_format={"type": "json_object"},
                llms=self.llms,
            )
            raw = llm_response["response"]["response_message"]
            if raw is None:
                from cerebrum.llm.apis import llm_chat
                llm_response = llm_chat(
                    agent_name=self.agent_name, messages=messages,
                    base_url=self.kernel_url, llms=self.llms,
                )
                raw = llm_response["response"]["response_message"]
            return self._parse(raw, {f["fact_id"] for f in judge_facts})
        except Exception as e:  # never raises into the harness
            logger.warning("Missing-fact judge call failed: %s", e)
            return {}

    def _parse(self, raw: Any,
               known_ids: set) -> Dict[str, Dict[str, bool]]:
        """Parse the judge's JSON. Malformed output -> WARNING + {}."""
        if raw is None:
            logger.warning("Missing-fact judge returned no message.")
            return {}
        data = raw
        if isinstance(raw, str):
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                data = _extract_json_from_text(raw)
                if data is None:
                    logger.warning(
                        "Missing-fact judge returned non-JSON: %s",
                        str(raw)[:200])
                    return {}
        if not isinstance(data, dict) or "facts" not in data:
            logger.warning(
                "Missing-fact judge JSON missing 'facts' array: %r",
                str(data)[:200])
            return {}
        out: Dict[str, Dict[str, bool]] = {}
        entries = data.get("facts")
        if not isinstance(entries, list):
            logger.warning("Missing-fact judge 'facts' is not a list: %r",
                           str(entries)[:120])
            return {}
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            fid = entry.get("fact_id")
            if fid not in known_ids:
                continue  # ignore ids the judge invented
            out[fid] = {
                "relevant": bool(entry.get("relevant")),
                "reflected": bool(entry.get("reflected")),
                # One line; "" when the judge gave none.
                "reason": " ".join(str(entry.get("reason") or "").split()),
            }
        if not out:
            logger.warning(
                "Missing-fact judge produced no usable verdicts.")
        return out


def compute_missing_facts(
    query: str, response: str, facts: List[Any],
    judge: "MissingFactJudge",
) -> List[Any]:
    """Run the judge and return the subset of REAL facts that are missing
    (relevant AND not reflected). Decoys are judged (to measure the
    judge's false-relevance rate) but are NEVER returned as missing — a
    decoy from another user cannot be a legitimate miss for this user.

    Returns the ``FactRecord`` objects (not dicts) so the caller keeps
    id/text/category for ``report_reward``'s ``missing_facts``.
    """
    verdicts = judge.evaluate(query, response, facts)
    missing = []
    for f in facts:
        fid = f.fact_id if hasattr(f, "fact_id") else f["fact_id"]
        is_decoy = getattr(f, "is_decoy", False)
        v = verdicts.get(fid)
        if v is None:
            continue
        if v["relevant"] and not v["reflected"] and not is_decoy:
            missing.append(f)
    return missing
