"""Every admin route, and /chat, sits behind app/api/auth.py::require_admin."""

import os
import subprocess
import sys

import pytest
from fastapi import HTTPException

from app.api.auth import require_admin
from app.api.chat import get_engine_factory, get_knowledge_source, get_messaging_provider_factory
from app.config import Settings, settings
from app.db import Base
from app.main import app
from app.models.conversation_log import ConversationLog
from app.models.hotel_settings import AIEngineType, HotelSettings
from app.models.recommendation import Recommendation
from app.models.user_note import UserNote, UserNoteSentiment
from tests.conftest import ADMIN_HEADERS, FakeEngine, FakeKnowledgeSource, FakeMessagingProvider

WEB_PAGE = {
    "location": "beachtown",
    "slug": "demo",
    "display_name": {"he": "מלון"},
    "tagline": {"he": "תיאור"},
    "page_title": {"he": "כותרת"},
}
# Valid requests: with the right token, each one succeeds against `world`.
ROUTES = [
    ("POST", "/chat", {"hotel_id": "hotel-a", "region": "nahariya", "question": "hi"}),
    ("POST", "/admin/hotels", {"hotel_id": "hotel-b", "ai_engine": "openai", "api_key": "k"}),
    ("POST", "/admin/hotels/hotel-a/guests", {"phone": "+972500000001"}),
    ("PUT", "/admin/hotels/hotel-a/web-page", WEB_PAGE),
    ("GET", "/admin/notes", None),
    ("POST", "/admin/notes/1/resolve", None),
    ("GET", "/admin/recommendations", None),
    ("POST", "/admin/recommendations/1/status", {"status": "approved"}),
]
every_route = pytest.mark.parametrize(
    "method, path, body", ROUTES, ids=[f"{method} {path}" for method, path, _ in ROUTES]
)


@pytest.fixture
def world(client, db):
    """Existing rows for the routes to act on, plus a fake AI and WhatsApp."""
    db.add(HotelSettings(hotel_id="hotel-a", ai_engine=AIEngineType.openai))
    db.add(ConversationLog(
        id=1, hotel_id="hotel-a", region="nahariya", question="q", answer="a",
        found_in_kb=True, ai_engine="fake",
    ))
    db.flush()
    db.add(UserNote(id=1, conversation_log_id=1, channel="website", sentiment=UserNoteSentiment.like))
    db.add(Recommendation(
        id=1, hotel_id="hotel-a", region="nahariya", conversation_log_id=1,
        name="Cafe", category="cafes", details="Good", tags=[],
    ))
    db.commit()
    engine, provider = FakeEngine(), FakeMessagingProvider()
    app.dependency_overrides[get_knowledge_source] = lambda: FakeKnowledgeSource()
    app.dependency_overrides[get_engine_factory] = lambda: lambda hotel_id, db: engine
    app.dependency_overrides[get_messaging_provider_factory] = lambda: lambda hotel_id, db: provider
    return engine, provider


def _all_rows(db):
    db.rollback()  # end the read transaction, so this sees the latest data
    return {t.name: [tuple(row) for row in db.execute(t.select())] for t in Base.metadata.sorted_tables}


@every_route
@pytest.mark.parametrize(
    "configured, headers, status",
    [
        ("", {}, 503),
        ("", ADMIN_HEADERS, 503),
        ("test-admin-token", {}, 401),
        ("test-admin-token", {"X-Admin-Token": "wrong"}, 401),
        # Used to crash the comparison, giving a 500.
        ("test-admin-token", {b"X-Admin-Token": "סוד".encode()}, 401),
    ],
    ids=["unconfigured", "unconfigured-with-token", "missing", "wrong", "non-ascii"],
)
def test_rejected_without_side_effects(
    client, db, world, monkeypatch, method, path, body, configured, headers, status
):
    monkeypatch.setattr(settings, "admin_token", configured)
    engine, provider = world
    before = _all_rows(db)

    assert client.request(method, path, json=body, headers=headers).status_code == status

    assert _all_rows(db) == before
    assert engine.calls == []
    assert provider.sent == []


@every_route
def test_correct_token_is_accepted(client, db, world, method, path, body):
    engine, provider = world
    before = _all_rows(db)

    assert client.request(method, path, json=body, headers=ADMIN_HEADERS).status_code == 200

    # Shows that the checks above would notice a write, a question or a message.
    assert (_all_rows(db) != before) == (method != "GET")
    assert len(engine.calls) == (path == "/chat")
    assert len(provider.sent) == path.endswith("/guests")


@pytest.mark.parametrize("token", ["סוד", "sécret"])
def test_token_comparison_handles_non_ascii(monkeypatch, token):
    monkeypatch.setattr(settings, "admin_token", token)
    require_admin(token)
    for wrong in (token + "x", "אחר", "plain", ""):
        with pytest.raises(HTTPException) as exc:
            require_admin(wrong)
        assert exc.value.status_code == 401


DOCS_PATHS = ("/docs", "/redoc", "/openapi.json")


def test_api_docs_are_hidden_by_default(client):
    assert Settings.model_fields["enable_docs"].default is False
    for path in DOCS_PATHS:
        assert client.get(path).status_code == 404


def test_api_docs_can_be_enabled():
    """In a new process: the setting is read once, when the app is built."""
    code = (
        "from fastapi.testclient import TestClient\n"
        "from app.main import app\n"
        f"print([TestClient(app).get(path).status_code for path in {DOCS_PATHS}])"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "ENABLE_DOCS": "true"}, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "[200, 200, 200]"
