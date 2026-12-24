"""Run cancellable provider I/O behind the synchronous engine interface."""

import asyncio
from collections.abc import Awaitable, Callable
from concurrent.futures import TimeoutError as FutureTimeoutError
from threading import Lock, Thread
from typing import TypeVar

T = TypeVar("T")
_loop = None
_lock = Lock()


def _provider_loop():
    global _loop
    with _lock:
        if _loop is None:
            _loop = asyncio.new_event_loop()
            # One shared I/O loop per process, not one abandoned thread per
            # timed-out request. The adapters' shared clients live on it.
            Thread(target=_loop.run_forever, name="ai-provider-io", daemon=True).start()
        return _loop


def run_with_deadline(operation: Callable[[], Awaitable[T]], seconds: float) -> T:
    async def run() -> T:
        # Includes connecting, all response chunks and parsing. Cancellation
        # reaches the async SDK and closes its network connection.
        return await asyncio.wait_for(operation(), timeout=seconds)

    # The outer timeout also covers synchronous SDK startup work, which cannot
    # be interrupted by an event-loop timer, and does not wait for unrelated
    # SDK metadata executor jobs to finish. This works from sync web routes
    # and from the existing async WhatsApp handler without nesting its loop.
    future = asyncio.run_coroutine_threadsafe(run(), _provider_loop())
    try:
        return future.result(timeout=seconds)
    except FutureTimeoutError:
        future.cancel()  # propagate cancellation into SDK I/O
        raise TimeoutError("AI provider total deadline exceeded") from None
