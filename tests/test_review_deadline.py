import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.engines import claude_engine, openai_engine
from app.engines.base import EngineResponse
from app.engines.deadline import run_with_deadline
from app.guardrails import review_reply


@pytest.fixture
def slow_provider():
    """Real HTTP chunks arrive faster than read timeout, but exceed deadline."""
    stopped, started, drip, disconnected = (threading.Event() for _ in range(4))
    errors = []
    bodies = {
        "openai": {
            "id":"resp_fixture", "object":"response", "created_at":0, "model":"fixture",
            "output":[{"type":"message", "id":"msg_fixture", "role":"assistant", "status":"completed",
                       "content":[{"type":"output_text", "text":json.dumps({"reason":"fine", "offensive":False}), "annotations":[]}]}],
        },
        "claude": {
            "id":"msg_fixture", "type":"message", "role":"assistant", "model":"fixture",
            "content":[{"type":"tool_use", "id":"tool_fixture", "name":"review_result",
                        "input":{"reason":"fine", "offensive":False}}],
            "stop_reason":"tool_use", "stop_sequence":None,
            "usage":{"input_tokens":1, "output_tokens":1},
        },
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            try:
                self.rfile.read(int(self.headers["Content-Length"]))
                body = json.dumps(bodies["claude" if self.path.endswith("/messages") else "openai"]).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                started.set()
                if not drip.is_set():
                    self.wfile.write(body)
                    return
                for offset in range(0, len(body), 8):
                    self.wfile.write(body[offset:offset + 8])
                    self.wfile.flush()
                    if stopped.wait(0.02):
                        break
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                disconnected.set()  # cancellation actually closes the socket
            except Exception as exc:
                errors.append(exc)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}/v1", started, drip, disconnected
    stopped.set()
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)
    assert not errors


@pytest.mark.parametrize("module,adapter_type", [
    (openai_engine, openai_engine.OpenAIAdapter),
    (claude_engine, claude_engine.ClaudeAdapter),
])
@pytest.mark.parametrize("inside_event_loop", [False, True])
def test_dripping_http_response_cannot_extend_review_deadline(
    slow_provider, monkeypatch, module, adapter_type, inside_event_loop
):
    url, started, drip, disconnected = slow_provider
    adapter = adapter_type(api_key="local-test-placeholder", model="fixture", base_url=url)
    # Warm SDK metadata/SSL initialization against this local server so the
    # measured request specifically exercises continuous body chunks.
    assert adapter.review("warmup").offensive is False
    started.clear()
    drip.set()
    monkeypatch.setattr(module, "REVIEW_TIMEOUT_SECONDS", 0.35)
    original = EngineResponse(text="Travel reply", found_in_kb=True)

    def check():
        start = time.monotonic()
        result = review_reply(adapter, original, "hello", "fixture")
        assert result is original  # the deliberately retained fail-open policy
        assert time.monotonic() - start < 0.9
        assert started.is_set()  # used real SDK and socket, not a mocked timeout
        assert disconnected.wait(1)  # no request left running after fail-open

    if inside_event_loop:
        async def scenario():
            check()

        asyncio.run(scenario())
    else:
        check()


def test_deadline_cancels_operation_and_runs_cleanup():
    cleaned = threading.Event()

    async def operation():
        try:
            await asyncio.sleep(30)
        finally:
            cleaned.set()

    with pytest.raises(TimeoutError):
        run_with_deadline(operation, 0.02)
    assert cleaned.wait(1)


def test_synchronous_sdk_startup_cannot_block_the_caller_past_deadline():
    finished = threading.Event()

    async def blocking_startup():
        try:
            time.sleep(0.15)  # deliberately blocks the I/O loop, like SDK startup
            await asyncio.sleep(30)
        finally:
            finished.set()

    start = time.monotonic()
    with pytest.raises(TimeoutError):
        run_with_deadline(blocking_startup, 0.03)
    assert time.monotonic() - start < 0.12
    assert finished.wait(1)
