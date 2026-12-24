"""Add up what each question's AI calls cost, in micro-dollars (1 USD = 1,000,000).

app/ai_limits.py opens a meter around each question; the engine adapters
report every call to it. Outside a meter (scripts, tests) nothing is recorded.
"""

import logging
from contextlib import contextmanager
from contextvars import ContextVar

logger = logging.getLogger(__name__)

# USD per million tokens (which equals micro-dollars per token):
# input, cached input, cache write, output. Update when changing model or when
# the provider changes its prices.
_PRICES = {
    "gpt-5.6-luna": (0.20, 0.02, 0.25, 1.20),
    "claude-haiku-4-5-20251001": (1.00, 0.10, 1.25, 5.00),
}
# Deliberately expensive, so an unlisted model stops early, not late.
_UNKNOWN_MODEL = (5.00, 5.00, 6.25, 30.00)

SEARCH_MICRO_USD = 10_000
# A call that timed out may still be billed, but reports no usage.
UNKNOWN_CALL_MICRO_USD = 35_000
# Roughly the most one question can cost: four answer calls with two searches
# each, plus the review. Held back for each question still being answered.
MAX_QUESTION_MICRO_USD = 150_000

_meter: ContextVar[list[int] | None] = ContextVar("ai_cost_meter", default=None)


@contextmanager
def cost_meter():
    costs: list[int] = []
    token = _meter.set(costs)
    try:
        yield costs
    finally:
        _meter.reset(token)


def record_call(
    model: str,
    *,
    uncached_input: int,
    cached_input: int = 0,
    cache_write: int = 0,
    output: int,
    searches: int = 0,
) -> None:
    costs = _meter.get()
    if costs is None:
        return
    prices = _PRICES.get(model)
    if prices is None:
        logger.warning("No price listed for AI model %s; assuming an expensive one", model)
        prices = _UNKNOWN_MODEL
    tokens = (uncached_input, cached_input, cache_write, output)
    cost = sum(count * price for count, price in zip(tokens, prices))
    costs.append(round(cost) + searches * SEARCH_MICRO_USD)


def record_unknown_call() -> None:
    costs = _meter.get()
    if costs is not None:
        costs.append(UNKNOWN_CALL_MICRO_USD)
