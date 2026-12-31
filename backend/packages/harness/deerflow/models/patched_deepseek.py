"""Adapt DeepSeek thinking and tool calls to the chat completions API.

This module provides a patched version of ChatDeepSeek that properly handles
reasoning_content when sending messages back to the API. The original implementation
stores reasoning_content in additional_kwargs but doesn't include it when making
subsequent API calls, which causes errors with APIs that require reasoning_content
on all assistant messages when thinking mode is enabled.
"""

from typing import Any

from langchain_core.language_models import LanguageModelInput
from langchain_deepseek import ChatDeepSeek

from deerflow.models.assistant_payload_replay import restore_assistant_payloads, restore_reasoning_content


class PatchedChatDeepSeek(ChatDeepSeek):
    """ChatDeepSeek with proper reasoning_content preservation.

    When using thinking/reasoning enabled models, the API expects reasoning_content
    to be present on ALL assistant messages in multi-turn conversations. This patched
    version ensures reasoning_content from additional_kwargs is included in the
    request payload.
    """

    @classmethod
    def is_lc_serializable(cls) -> bool:
        return True

    @property
    def lc_secrets(self) -> dict[str, str]:
        return {"api_key": "DEEPSEEK_API_KEY", "openai_api_key": "DEEPSEEK_API_KEY"}

    def _get_request_payload(
        self,
        input_: LanguageModelInput,
        *,
        stop: list[str] | None = None,
        **kwargs: Any,
    ) -> dict:
        """Preserve reasoning history and send forced tool choices in non-thinking mode."""
        # Get the original messages before conversion
        original_messages = self._convert_input(input_).to_messages()

        # Call parent to get the base payload
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)

        restore_assistant_payloads(
            payload.get("messages", []),
            original_messages,
            restore_reasoning_content,
        )
        extra_body = payload.get("extra_body") or {}
        thinking = (extra_body.get("thinking") or {}).get("type")
        model = payload.get("model", self.model_name).rsplit("/", 1)[-1].lower()
        assistants = [message for message in payload.get("messages", []) if message["role"] == "assistant"]
        # A profile can declare the capability even when a gateway aliases the model.
        thinking_model = (self.profile or {}).get("reasoning_output") or model.startswith("deepseek-v4-") or model in {
            "deepseek-reasoner", "deepseek-flash",
        }
        # An explicit request setting takes precedence over defaults and prior turns.
        thinking_enabled = thinking == "enabled" or (
            thinking is None
            and payload.get("reasoning_effort") != "none"
            and (thinking_model or any("reasoning_content" in message for message in assistants))
        )
        choice = payload.get("tool_choice")
        forced = choice == "required" or (isinstance(choice, dict) and choice.get("type") == "function")
        if forced and model == "deepseek-reasoner":
            raise ValueError("deepseek-reasoner cannot disable thinking for forced tool_choice. Use 'auto' or a model with switchable thinking.")
        if thinking_enabled and forced:
            # DeepSeek rejects forced choices in thinking mode. Keep the choice itself.
            payload["extra_body"] = {**extra_body, "thinking": {"type": "disabled"}}
        elif thinking_enabled and payload.get("tools"):
            # A thinking request with tools still needs the field on history
            # entries produced by non-thinking requests or by orchestration.
            for message in assistants:
                message.setdefault("reasoning_content", "")

        return payload
