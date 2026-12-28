import json
import re
from collections.abc import Sequence
from functools import lru_cache

import ftfy
from openai import APITimeoutError, AsyncOpenAI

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

# OpenAI's web_search tool appends "utm_source=openai" to every citation URL
# it returns — an OpenAI-added tracking param, not something the guest's
# knowledge base or the model itself put there, so it's stripped before the
# link ever reaches the guest. Matches "?utm_source=openai" or
# "&utm_source=openai"; when another query param follows, the original
# leading separator ("?" or "&") is kept for it so the query string stays
# valid.
_UTM_SOURCE_RE = re.compile(r"(?P<lead>[?&])utm_source=openai(?P<more>&)?")


def _strip_openai_utm(text: str) -> str:
    return _UTM_SOURCE_RE.sub(lambda m: m.group("lead") if m.group("more") else "", text)


def _clean_reply_text(text: str) -> str:
    """Repairs mojibake and strips the OpenAI tracking param before a reply
    reaches a guest. web_search sometimes scrapes a page whose HTTP response
    doesn't declare its charset cleanly, so OpenAI falls back to decoding it
    as Windows-1252 instead of UTF-8 — the model then echoes that garbled
    text (Hebrew business names/addresses) verbatim into its answer. This is
    an OpenAI-side bug we can't fix at the source, so ftfy.fix_text() repairs
    the common case (it's a no-op on text that isn't already mojibake)."""
    return _strip_openai_utm(ftfy.fix_text(text))

# Structured output schema — guarantees `text` and `found_in_kb` always come
# back typed, regardless of prompt content. This is the Responses API shape
# (nested under the `text` request param), not the older Chat Completions
# `response_format` shape.
_TEXT_FORMAT = {
    "format": {
        "type": "json_schema",
        "name": "concierge_reply",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                **CLASSIFICATION_PROPERTIES,
                "text": {
                    "type": "string",
                    "description": (
                        "The reply to the user, in the user's language. If you "
                        "reference a source/link, write it inline using exactly "
                        "this Markdown syntax, in this order: [label](https://url) "
                        "— label in square brackets first, then the URL in "
                        "parentheses immediately after. Never reverse that order "
                        "and never wrap a link in any other punctuation."
                    ),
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
    },
}

_REVIEW_FORMAT = {
    "format": {
        "type": "json_schema",
        "name": "review_result",
        "strict": True,
        "schema": REVIEW_SCHEMA,
    },
}

_RECOMMENDATION_FORMAT = {
    "format": {
        "type": "json_schema",
        "name": "note_recommendations",
        "strict": True,
        "schema": RECOMMENDATION_SCHEMA,
    },
}

# The model decides per-question whether it needs current web info (e.g.
# "what events are on this week?") — unlike Chat Completions' search-preview
# models, which force a search on every single call. Costs nothing extra on
# questions the model answers without searching (KB hits, general chat).
# This is why OpenAIAdapter uses the Responses API instead of Chat
# Completions: Chat Completions has no equivalent model-decides-when option.
_TOOLS = [{"type": "web_search"}]

# In practice "auto" tool choice is not reliable enough on its own: the model
# sometimes answers found_in_kb=false (nothing in the knowledge base) without
# ever calling web_search, and falls back to a vague "check reviews yourself"
# non-answer — exactly what rule 3 of the system prompt forbids. When that
# happens we give it one explicit nudge to actually search before accepting
# the answer, instead of forcing tool_choice on every call (which some
# models reject for built-in tools, and which would add cost/latency even to
# plain knowledge-base hits).
_SEARCH_NUDGE = (
    "You did not call web_search before answering, but you also found "
    "nothing relevant in the knowledge base. Per rule 3 of your "
    "instructions: actually call web_search now and try to find a real, "
    "current answer before falling back to a general answer. This message "
    "is in English, but your reply must still be in the same language as "
    "the guest's most recent question (per rule 1) — do not switch to English "
    "just because this instruction is in English."
)


@lru_cache(maxsize=32)
def _shared_client(api_key: str, base_url: str | None):
    """One client per key and process: building one takes over 100 ms, and
    reuse keeps the connection open between calls. Safe to share because all
    provider I/O runs on the single loop in app/engines/deadline.py."""
    return AsyncOpenAI(api_key=api_key, base_url=base_url, max_retries=0)


class OpenAIAdapter(AIEngine):
    provider_name = "openai"

    def __init__(self, api_key: str, model: str | None = None, *, base_url: str | None = None):
        self._client = _shared_client(api_key, base_url)
        self._model = model or settings.openai_model

    def _create(self, *, timeout: float, **kwargs):
        try:
            response = run_with_deadline(
                lambda: self._client.responses.create(timeout=timeout, **kwargs), timeout
            )
        except (TimeoutError, APITimeoutError):
            record_unknown_call()
            raise
        self._record_cost(response)
        return response

    def _record_cost(self, response) -> None:
        usage = getattr(response, "usage", None)
        if usage is None:
            record_unknown_call()
            return
        details = usage.input_tokens_details
        cached = getattr(details, "cached_tokens", 0) or 0
        written = getattr(details, "cache_write_tokens", 0) or 0
        record_call(
            self._model,
            uncached_input=max(0, usage.input_tokens - cached - written),
            cached_input=cached,
            cache_write=written,
            output=usage.output_tokens,
            searches=sum(item.type == "web_search_call" for item in response.output),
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
            input=[
                {"role": "system", "content": compose_system(system_prompt, context)},
                *compose_messages(question, history),
            ],
            tools=_TOOLS,
            max_output_tokens=settings.ai_max_output_tokens,
            max_tool_calls=settings.ai_max_search_calls,
            text=_TEXT_FORMAT,
        )
        data, searched = self._parse(response)
        # Read before the nudge below, which becomes the latest user message.
        recommendations = parse_recommendations(data)

        # Only real requests are worth searching for: nudging a declined
        # message, a "thank you", or an emergency only delays and muddles the
        # reply.
        is_request = data.get("message_type", "request") == "request"
        if not data["found_in_kb"] and not searched and is_request:
            response = self._create(
                timeout=settings.ai_call_timeout_seconds,
                model=self._model,
                previous_response_id=response.id,
                input=[{"role": "user", "content": _SEARCH_NUDGE}],
                tools=_TOOLS,
                max_output_tokens=settings.ai_max_output_tokens,
                max_tool_calls=settings.ai_max_search_calls,
                text=_TEXT_FORMAT,
            )
            data, _ = self._parse(response)

        return EngineResponse(
            text=_clean_reply_text(str(data["text"])),
            found_in_kb=bool(data["found_in_kb"]),
            out_of_scope=data.get("message_type") == "out_of_scope",
            guest_recommendations=recommendations,
            raw_provider_response=response.model_dump(),
        )

    def review(self, reply: str) -> ReplyReview:
        response = self._create(
            timeout=REVIEW_TIMEOUT_SECONDS,
            model=self._model,
            # Includes hidden reasoning tokens. Reaching the cap would fail the
            # review, and a failed review lets the reply through.
            max_output_tokens=2048,
            input=[
                {"role": "system", "content": REVIEW_PROMPT},
                {"role": "user", "content": reply},
            ],
            text=_REVIEW_FORMAT,
        )
        data, _ = self._parse(response)
        return ReplyReview.model_validate(data)

    def extract_recommendations(
        self, note: str, question: str, answer: str
    ) -> list[GuestRecommendation]:
        response = self._create(
            timeout=settings.ai_call_timeout_seconds,
            model=self._model,
            max_output_tokens=2048,  # includes hidden reasoning tokens
            input=[
                {"role": "system", "content": RECOMMENDATION_PROMPT},
                {"role": "user", "content": compose_note(note, question, answer)},
            ],
            text=_RECOMMENDATION_FORMAT,
        )
        data, _ = self._parse(response)
        return parse_recommendations(data)

    @staticmethod
    def _parse(response) -> tuple[dict, bool]:
        # response.output is a list that may include web_search_call items
        # (when the model searched) alongside the final message — find the
        # message explicitly rather than assuming a fixed position/index.
        message = next((item for item in response.output if item.type == "message"), None)
        content = message.content[0] if message and message.content else None

        if content is None:
            raise EngineError("OpenAI returned no message output")
        if content.type == "refusal":
            raise EngineError(f"OpenAI refused to answer: {content.refusal}")

        try:
            data = json.loads(content.text)
        except json.JSONDecodeError as exc:
            raise EngineError("OpenAI response was not valid JSON") from exc

        searched = any(item.type == "web_search_call" for item in response.output)
        return data, searched
