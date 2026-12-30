import asyncio
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from app import conversation_memory as memory
from app.api.chat import get_engine_factory, get_knowledge_source
from app.engines.base import ChatTurn, compose_messages
from app.main import app
from app.messaging import inbound
from app.models.conversation_log import ConversationLog
from app.models.conversation_turn import ConversationTurn
from app.models.hotel_settings import AIEngineType, HotelSettings
from app.security.crypto import encrypt_key
from app.ui import routes as ui_routes
from tests.conftest import ADMIN_HEADERS, FakeEngine, FakeKnowledgeSource, FakeMessagingProvider


def use_fake_engine():
    engine = FakeEngine()
    app.dependency_overrides[get_knowledge_source] = lambda: FakeKnowledgeSource()
    app.dependency_overrides[get_engine_factory] = lambda: (lambda hotel_id, db: engine)
    return engine


def ask(client, question, session_id=None, hotel_id="h1"):
    response = client.post(
        "/chat",
        headers=ADMIN_HEADERS,
        json={
            "hotel_id": hotel_id,
            "region": "nahariya",
            "question": question,
            "session_id": session_id,
        },
    )
    assert response.status_code == 200
    return response.json()


def test_follow_up_sees_earlier_turns_in_order(client):
    engine = use_fake_engine()
    session_id = ask(client, "Italian restaurant?")["session_id"]
    assert ask(client, "Cheaper?", session_id)["session_id"] == session_id
    ask(client, "How far?", session_id)

    assert engine.calls[0]["history"] == []
    assert engine.calls[2]["history"] == [
        ChatTurn(question="Italian restaurant?", answer="echo: Italian restaurant?"),
        ChatTurn(question="Cheaper?", answer="echo: Cheaper?"),
    ]


def test_sessions_are_isolated(client):
    engine = use_fake_engine()
    first = ask(client, "secret question")["session_id"]
    second = ask(client, "hello")["session_id"]
    assert first != second
    assert engine.calls[1]["history"] == []


def test_session_is_scoped_to_hotel(client):
    engine = use_fake_engine()
    session_id = ask(client, "hi", hotel_id="h1")["session_id"]
    ask(client, "hi", session_id, hotel_id="h2")
    assert engine.calls[1]["history"] == []


def test_history_is_capped(client):
    engine = use_fake_engine()
    session_id = str(uuid4())
    for i in range(memory.MAX_TURNS + 3):
        ask(client, f"q{i}", session_id)
    history = engine.calls[-1]["history"]
    assert len(history) == memory.MAX_TURNS
    assert history[-1].question == f"q{memory.MAX_TURNS + 1}"


def test_expired_turns_are_forgotten_and_unlinked_but_log_is_kept(client, db):
    engine = use_fake_engine()
    session_id = ask(client, "old")["session_id"]
    db.query(ConversationTurn).update(
        {"created_at": datetime.now(timezone.utc) - memory.MEMORY_TTL - timedelta(minutes=1)}
    )
    db.commit()

    ask(client, "new", session_id)

    assert engine.calls[1]["history"] == []
    assert db.query(ConversationTurn).count() == 1
    assert db.query(ConversationLog).count() == 2


def test_malformed_session_id_is_rejected(client):
    use_fake_engine()
    response = client.post(
        "/chat",
        headers=ADMIN_HEADERS,
        json={"hotel_id": "h1", "region": "r", "question": "hi", "session_id": "not-a-uuid"},
    )
    assert response.status_code == 422


def test_website_ask_remembers(client, db, monkeypatch):
    db.add(
        HotelSettings(
            hotel_id=ui_routes.NAHARIYA_GUIDE_HOTEL_ID,
            ai_engine=AIEngineType.openai,
            api_key_encrypted=encrypt_key("k"),
        )
    )
    db.commit()
    engine = FakeEngine()
    monkeypatch.setattr(ui_routes.engine_factory, "get_engine", lambda hotel_id, db: engine)

    first = client.post("/chatbot/nahariya/ask", json={"question": "a", "session_id": None})
    client.post(
        "/chatbot/nahariya/ask",
        json={"question": "b", "session_id": first.json()["session_id"]},
    )
    assert [t.question for t in engine.calls[1]["history"]] == ["a"]


def test_whatsapp_remembers_per_phone_without_storing_it(db, monkeypatch):
    db.add(
        HotelSettings(
            hotel_id="wa", ai_engine=AIEngineType.openai, api_key_encrypted=encrypt_key("k")
        )
    )
    db.commit()
    engine = FakeEngine()
    provider = FakeMessagingProvider()
    monkeypatch.setattr(inbound.engine_factory, "get_engine", lambda hotel_id, db: engine)
    monkeypatch.setattr(
        inbound.messaging_factory, "get_messaging_provider", lambda hotel_id, db: provider
    )

    for phone, text in [("+972500000001", "a"), ("+972500000002", "x"), ("+972500000001", "b")]:
        asyncio.run(inbound.process_inbound_message("wa", phone, text))

    assert engine.calls[1]["history"] == []
    assert [t.question for t in engine.calls[2]["history"]] == ["a"]
    assert all("97250" not in t.session_key for t in db.query(ConversationTurn))


def test_compose_messages_alternates_roles():
    messages = compose_messages("now", [ChatTurn(question="q", answer="a")])
    assert messages == [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "a"},
        {"role": "user", "content": "now"},
    ]
