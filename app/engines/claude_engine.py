from collections.abc import Sequence
from functools import lru_cache

import anthropic

from app.ai_cost import record_call, record_unknown_call
from app.config import settings
from app.engines.deadline import run_with_deadline
from app.engines.base import (
    CLASSIFICATION_PROPERTIES,
    RECOMMENDATION_PROMPT,
    RECOMMENDATION_PROPERTIES,
    RECOMMENDATION_SCHEMA,
    REVIEW_PROMPT,
    REVIEW_SCHEMA,
    REVIEW_TIMEOUT_SECONDS,
    AIEngine,
    ChatTurn,
    EngineError,
    EngineResponse,
    GuestRecommendation,
    ReplyReview,
    compose_messages,
    compose_note,
    compose_system,
    parse_recommendations,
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
            **RECOMMENDATION_PROPERTIES,
        },
        "required": [
            *CLASSIFICATION_PROPERTIES, "text", "found_in_kb", *RECOMMENDATION_PROPERTIES
        ],
        "additionalProperties": False,
    },
}

_REVIEW_TOOL = {
    "name": "review_result",
    "description": "Deliver the review of the reply.",
    "input_schema": REVIEW_SCHEMA,
}

_RECOMMENDATION_TOOL = {
    "name": "note_recommendations",
    "description": "Deliver the recommendations found in the note.",
    "input_schema": RECOMMENDATION_SCHEMA,
}


@lru_cache(maxsize=32)
def _shared_client(api_key: str, base_url: str | None):
    """One client per key and process: building one takes over 100 ms, and
    reuse keeps the connection open between calls. Safe to share because all
    provider I/O runs on the single loop in app/engines/deadline.py."""
    return anthropic.AsyncAnthropic(api_key=api_key, base_url=base_url, max_retries=0)


class ClaudeAdapter(AIEngine):
    provider_name = "claude"

    def __init__(self, api_key: str, model: str | None = None, *, base_url: str | None = None):
        self._client = _shared_client(api_key, base_url)
        self._model = model or settings.claude_model

    def _create(self, *, timeout: float, **kwargs):
        try:
            response = run_with_deadline(
                lambda: self._client.messages.create(timeout=timeout, **kwargs), timeout
            )
        except (TimeoutError, anthropic.APITimeoutError):
            record_unknown_call()
            raise
        self._record_cost(response)
        return response

    def _record_cost(self, response) -> None:
        usage = getattr(response, "usage", None)
        if usage is None:
            record_unknown_call()
            return
        record_call(
            self._model,
            uncached_input=usage.input_tokens,
            cached_input=usage.cache_read_input_tokens or 0,
            cache_write=usage.cache_creation_input_tokens or 0,
            output=usage.output_tokens,
        )

    def ask(
        self,
        system_prompt: str,
        context: str,
        question: str,
        history: Sequence[ChatTurn] = (),
    ) -> EngineResponse:
        response = self._create(
            timeout=settings.ai_call_timeout_seconds,
            model=self._model,
            max_tokens=settings.ai_max_output_tokens,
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
            guest_recommendations=parse_recommendations(data),
            raw_provider_response=response.model_dump(),
        )

    def review(self, reply: str) -> ReplyReview:
        response = self._create(
            timeout=REVIEW_TIMEOUT_SECONDS,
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

    def extract_recommendations(
        self, note: str, question: str, answer: str
    ) -> list[GuestRecommendation]:
        response = self._create(
            timeout=settings.ai_call_timeout_seconds,
            model=self._model,
            max_tokens=2048,
            system=RECOMMENDATION_PROMPT,
            messages=[{"role": "user", "content": compose_note(note, question, answer)}],
            tools=[_RECOMMENDATION_TOOL],
            tool_choice={"type": "tool", "name": "note_recommendations"},
        )
        data = next(
            (block.input for block in response.content if block.type == "tool_use"),
            None,
        )
        if data is None:
            raise EngineError("Claude did not return the recommendations tool call")
        return parse_recommendations(data)
