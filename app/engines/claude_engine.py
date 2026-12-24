from collections.abc import Sequence

import anthropic

from app.config import settings
from app.engines.base import (
    CLASSIFICATION_PROPERTIES,
    REVIEW_PROMPT,
    REVIEW_SCHEMA,
    REVIEW_TIMEOUT_SECONDS,
    AIEngine,
    ChatTurn,
    EngineError,
    EngineResponse,
    ReplyReview,
    compose_messages,
    compose_system,
)

# Forced tool use gives the same guaranteed structured output as OpenAI's
# json_schema response format.
_REPLY_TOOL = {
    "name": "concierge_reply",
    "description": "Deliver the final reply to the hotel guest.",
    "input_schema": {
        "type": "object",
        "properties": {
            **CLASSIFICATION_PROPERTIES,
            "text": {
                "type": "string",
                "description": "The reply to the guest, in the guest's language.",
            },
            "found_in_kb": {
                "type": "boolean",
                "description": (
                    "True only if information from the provided knowledge base "
                    "was actually used in the reply."
                ),
            },
        },
        "required": [*CLASSIFICATION_PROPERTIES, "text", "found_in_kb"],
        "additionalProperties": False,
    },
}

_REVIEW_TOOL = {
    "name": "review_result",
    "description": "Deliver the review of the reply.",
    "input_schema": REVIEW_SCHEMA,
}


class ClaudeAdapter(AIEngine):
    provider_name = "claude"

    def __init__(self, api_key: str, model: str | None = None):
        self._client = anthropic.Anthropic(api_key=api_key)
        self._model = model or settings.claude_model

    def ask(
        self,
        system_prompt: str,
        context: str,
        question: str,
        history: Sequence[ChatTurn] = (),
    ) -> EngineResponse:
        response = self._client.messages.create(
            model=self._model,
            max_tokens=4096,
            system=compose_system(system_prompt, context),
            messages=compose_messages(question, history),
            tools=[_REPLY_TOOL],
            tool_choice={"type": "tool", "name": "concierge_reply"},
        )
        data = next(
            (block.input for block in response.content if block.type == "tool_use"),
            None,
        )
        if data is None:
            raise EngineError("Claude did not return the structured reply tool call")
        return EngineResponse(
            text=str(data["text"]),
            found_in_kb=bool(data["found_in_kb"]),
            out_of_scope=data.get("message_type") == "out_of_scope",
            raw_provider_response=response.model_dump(),
        )

    def review(self, reply: str) -> ReplyReview:
        client = self._client.with_options(timeout=REVIEW_TIMEOUT_SECONDS, max_retries=0)
        response = client.messages.create(
            model=self._model,
            max_tokens=300,
            system=REVIEW_PROMPT,
            messages=[{"role": "user", "content": reply}],
            tools=[_REVIEW_TOOL],
            tool_choice={"type": "tool", "name": "review_result"},
        )
        data = next(
            (block.input for block in response.content if block.type == "tool_use"),
            None,
        )
        if data is None:
            raise EngineError("Claude did not return the review tool call")
        return ReplyReview.model_validate(data)
