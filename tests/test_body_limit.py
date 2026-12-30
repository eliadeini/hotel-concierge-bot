import pytest

from app.body_limit import MAX_BODY_BYTES, BodyLimitMiddleware

JSON = {"Content-Type": "application/json"}


def _body(size: int) -> bytes:
    return b'{"question": "' + b"a" * (size - 16) + b'"}'


def _chunks(body: bytes):
    for start in range(0, len(body), 65536):
        yield body[start : start + 65536]


@pytest.mark.parametrize("path", ["/notes", "/demo/ask", "/webhook/whatsapp", "/admin/hotels"])
@pytest.mark.parametrize("chunked", [False, True])
def test_oversized_request_is_refused(client, path, chunked):
    body = _body(MAX_BODY_BYTES + 1)
    response = client.post(path, content=_chunks(body) if chunked else body, headers=JSON)
    assert response.status_code == 413


@pytest.mark.parametrize("chunked", [False, True])
def test_largest_allowed_request_reaches_the_app_whole(client, chunked):
    body = _body(MAX_BODY_BYTES)
    response = client.post("/demo/ask", content=_chunks(body) if chunked else body, headers=JSON)
    assert response.status_code == 422
    assert response.json()["detail"][0]["type"] == "string_too_long"


@pytest.mark.parametrize("headers, expected_reads", [([(b"content-length", b"9" * 30)], 0), ([], 17)])
def test_stops_reading_once_too_big(headers, expected_reads):
    """An endless body: read only up to the limit, or not at all when its
    declared length is already too big."""
    import asyncio

    reads, sent = [], []

    async def receive():
        reads.append(1)
        return {"type": "http.request", "body": b"a" * 65536, "more_body": True}

    async def send(message):
        sent.append(message)

    async def app(scope, receive, send):
        raise AssertionError("must not reach the app")

    scope = {"type": "http", "headers": headers}
    asyncio.run(BodyLimitMiddleware(app)(scope, receive, send))
    assert len(reads) == expected_reads
    assert sent[0]["status"] == 413
