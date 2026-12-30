"""Refuses oversized requests before the app reads them into memory.

Done here and not in Apache: its LimitRequestBody had no effect on requests
it proxies to the app.
"""

from starlette.responses import JSONResponse

# Real requests are a few KB. Raise this only for a route that accepts files.
MAX_BODY_BYTES = 1024 * 1024


class BodyLimitMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        declared = dict(scope["headers"]).get(b"content-length", b"")
        too_big = declared.isdigit() and int(declared[:20]) > MAX_BODY_BYTES

        # Content-Length can be missing (chunked requests), so count as well.
        messages = []
        size = 0
        while not too_big:
            message = await receive()
            messages.append(message)
            size += len(message.get("body", b""))
            too_big = size > MAX_BODY_BYTES
            if not message.get("more_body", False):
                break

        if too_big:
            response = JSONResponse({"detail": "Request too large"}, status_code=413)
            await response(scope, receive, send)
            return

        async def replay():
            return messages.pop(0) if messages else await receive()

        await self.app(scope, replay, send)
