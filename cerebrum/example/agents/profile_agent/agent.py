import os
import json
import logging

from cerebrum.llm.apis import llm_chat_with_json_output
from cerebrum.memory.apis import create_memory, update_memory, search_memories_raw
from cerebrum.config.config_manager import config

from cerebrum.example.agents.shared_memory_utils import (
    upsert_single_memory,
    FIELD_SHARING_POLICY,
    MEMORY_TYPE_PROFILE,
    POLICY_PRIVATE,
    POLICY_SHARED,
)

aios_kernel_url = config.get_kernel_url()

logger = logging.getLogger(__name__)


class ProfileAgent:
    """Agent that extracts and stores user profile attributes.

    Analyzes user input to identify stable attributes such as name,
    preferred tools, preferred programming language, and response style.
    Uses llm_chat_with_json_output for structured extraction and
    upserts profile memories via the kernel memory layer.
    """

    def __init__(self, agent_name: str):
        self.agent_name = agent_name
        self.config = self.load_config()
        self.messages = []
        self.rounds = 0

    def load_config(self) -> dict:
        """Load agent configuration from config.json in the agent's directory."""
        script_path = os.path.abspath(__file__)
        script_dir = os.path.dirname(script_path)
        config_file = os.path.join(script_dir, "config.json")

        with open(config_file, "r") as f:
            config = json.load(f)
        return config

    def run(self, task_input: str) -> dict:
        """Extract and store user profile attributes from input.

        Args:
            task_input: User input text to extract profile from.

        Returns:
            Dict with agent_name, result, and rounds.
        """
        try:
            # Extract structured profile from input
            profile_data = self._extract_profile(task_input)
            self.rounds += 1

            # Upsert profile memory using explicit request-scoped user_id only
            user_id = getattr(self, 'user_id', None)
            if not user_id or not str(user_id).strip():
                logger.warning(
                    "Skipping memory write: no explicit user_id provided to ProfileAgent"
                )
                result_summary = (
                    f"Extracted profile (memory write skipped — no user_id): "
                    f"tools={profile_data.get('preferred_tools', [])}, "
                    f"language={profile_data.get('preferred_language', '')}, "
                    f"style={profile_data.get('response_style', '')}"
                )
                return {
                    "agent_name": self.agent_name,
                    "result": result_summary,
                    "rounds": self.rounds,
                }
            user_id = str(user_id).strip()
            memory_ids = self._upsert_profile_memory(user_id, profile_data)

            result_summary = (
                f"Extracted profile for {user_id}: "
                f"tools={profile_data.get('preferred_tools', [])}, "
                f"language={profile_data.get('preferred_language', '')}, "
                f"style={profile_data.get('response_style', '')}. "
                f"Memory IDs: {memory_ids}"
            )

            return {
                "agent_name": self.agent_name,
                "result": result_summary,
                "rounds": self.rounds,
            }

        except Exception as e:
            return {
                "agent_name": self.agent_name,
                "result": f"Error: {e}",
                "rounds": self.rounds,
            }

    def _extract_profile(self, task_input: str) -> dict:
        """Use llm_chat_with_json_output to extract structured profile.

        Args:
            task_input: Raw user input text.

        Returns:
            Dict with keys: user_name, preferred_tools,
            preferred_language, response_style.
        """
        system_instruction = "".join(self.config.get("description", []))
        self.messages = [
            {"role": "system", "content": system_instruction},
            {"role": "user", "content": task_input},
        ]

        response_format = {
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

        response = llm_chat_with_json_output(
            agent_name=self.agent_name,
            messages=self.messages,
            base_url=aios_kernel_url,
            llms=getattr(self, 'llms', None),
            response_format=response_format,
        )

        response_message = response["response"]["response_message"]
        if isinstance(response_message, str):
            profile_data = json.loads(response_message)
        else:
            profile_data = response_message

        return profile_data

    def _upsert_profile_memory(self, user_id: str, profile_data: dict) -> list:
        """Write the user's single profile memory: update it if it
        exists, otherwise create it.

        The content is normalized to the schema keys first. The
        existence check uses the gate-bypassing raw retrieval (a strict
        retrieve gate must not hide the existing record) and asks for
        every memory of the user, filtered by memory type.

        Args:
            user_id: Identifier for the user this memory pertains to.
            profile_data: Extracted profile dict to store.

        Returns:
            List with the memory ID that was created or updated.
        """
        return upsert_single_memory(
            self, user_id, MEMORY_TYPE_PROFILE, profile_data,
            search=search_memories_raw,
            update=update_memory,
            create=create_memory,
            base_url=aios_kernel_url,
        )

    def share_memory(self, memory_id: str) -> None:
        """Phase 2: Mark a profile memory as shared.

        Sets the sharing_policy metadata to "shared" on an already-stored
        memory so that other agents can discover it via search_memories.

        Args:
            memory_id: ID of the memory to share.
        """
        update_memory(
            agent_name=self.agent_name,
            memory_id=memory_id,
            metadata={FIELD_SHARING_POLICY: POLICY_SHARED},
            base_url=aios_kernel_url,
        )

    def revoke_sharing(self, memory_id: str) -> None:
        """Phase 2: Revoke sharing on a profile memory.

        Sets the sharing_policy metadata back to "private" so that the
        memory is no longer visible to other agents.

        Args:
            memory_id: ID of the memory to make private.
        """
        update_memory(
            agent_name=self.agent_name,
            memory_id=memory_id,
            metadata={FIELD_SHARING_POLICY: POLICY_PRIVATE},
            base_url=aios_kernel_url,
        )
