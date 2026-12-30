"""Deterministic guardrails around the AI engine.

The system prompt (rules 11-14 in app/prompts.py) asks the model to stay on
topic and keep its instructions private; the checks here hold even when it
doesn't comply. The closed-business check lives in app/api/chat.py.

review_reply() adds a second model call that screens the finished reply for
offensive content.

Known limit: a leaked instruction that was translated or paraphrased is not
recognized here — only the prompt rule covers that case.
"""

import logging
import re

from app.engines.base import AIEngine, EngineResponse

logger = logging.getLogger(__name__)

# Bounds the cost of a single request to a public, unauthenticated endpoint.
MAX_QUESTION_LENGTH = 1000
# Same as the note box's maxlength in demo.html and website.html.
MAX_NOTE_LENGTH = 1000

# A decline is a sentence or two. Anything longer flagged out_of_scope means
# the model declined in the flag but answered in the text.
_MAX_DECLINE_LENGTH = 400

# Internal names that have no reason to appear in a reply to a guest.
_INTERNAL_MARKERS = (
    "knowledge_base>",
    "hotel_instructions",
    "deterministic_correction",
    "found_in_kb",
    "out_of_scope",
    "message_type",
    "guest_recommendations",
)

# Long enough that a reply echoing one of the prompt's own example sentences
# ("... it's worth double-checking it's open before you go") isn't a leak.
_LEAK_RUN_WORDS = 15

_WORD_RE = re.compile(r"[\w'’]+")
_HEBREW_RE = re.compile(r"[\u0590-\u05FF]")

_DECLINE_HE = (
    "אני כאן כדי לעזור בכל מה שקשור לביקור באזור: מסעדות, אטרקציות, טיולים ועוד. "
    "במה אפשר לעזור?"
)
_DECLINE_EN = (
    "I'm here to help with visiting the area: restaurants, attractions, trips "
    "and more. What would you like to know?"
)


def is_hebrew(text: str) -> bool:
    return bool(_HEBREW_RE.search(text))


def decline_message(question: str) -> str:
    return _DECLINE_HE if is_hebrew(question) else _DECLINE_EN


def _word_runs(text: str) -> set[tuple[str, ...]]:
    words = _WORD_RE.findall(text.lower())
    return {
        tuple(words[i : i + _LEAK_RUN_WORDS])
        for i in range(len(words) - _LEAK_RUN_WORDS + 1)
    }


def leaks_instructions(text: str, base_prompt: str) -> bool:
    lowered = text.lower()
    if any(marker in lowered for marker in _INTERNAL_MARKERS):
        return True
    return not _word_runs(text).isdisjoint(_word_runs(base_prompt))


def _declined(result: EngineResponse, question: str) -> EngineResponse:
    return result.model_copy(
        update={
            "text": decline_message(question),
            "found_in_kb": False,
            "out_of_scope": True,
        }
    )


def guard_reply(
    result: EngineResponse, question: str, base_prompt: str, hotel_id: str
) -> EngineResponse:
    """Replaces a reply that leaks the instructions, or that answers an
    off-topic request anyway, with a fixed decline."""
    if leaks_instructions(result.text, base_prompt):
        reason = "leaked its instructions"
    elif result.out_of_scope and (
        len(result.text) > _MAX_DECLINE_LENGTH or "```" in result.text
    ):
        reason = "answered an out-of-scope request"
    else:
        return result

    logger.warning("Reply for hotel_id=%s %s; replaced with a decline", hotel_id, reason)
    return _declined(result, question)


def review_reply(
    engine: AIEngine, result: EngineResponse, question: str, hotel_id: str
) -> EngineResponse:
    """Replaces a reply the reviewing model finds offensive with a fixed
    decline. If the review itself fails, the reply is sent unreviewed: an
    outage of this extra check shouldn't take the whole bot down."""
    try:
        review = engine.review(result.text)
    except Exception:
        logger.exception("Reply review failed for hotel_id=%s; sending unreviewed", hotel_id)
        return result
    if not review.offensive:
        return result

    logger.warning(
        "Reply for hotel_id=%s judged offensive (%s); replaced with a decline",
        hotel_id, review.reason,
    )
    return _declined(result, question)
