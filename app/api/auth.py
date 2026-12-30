"""The shared admin check, as a FastAPI dependency."""

import secrets

from fastapi import Header, HTTPException

from app.config import settings


def require_admin(x_admin_token: str = Header(default="")) -> None:
    if not settings.admin_token:
        raise HTTPException(status_code=503, detail="Admin endpoint not configured")
    if not secrets.compare_digest(x_admin_token.encode(), settings.admin_token.encode()):
        raise HTTPException(status_code=401, detail="Invalid admin token")
