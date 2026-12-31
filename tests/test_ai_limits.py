import asyncio
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier, Event
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app import ai_limits, recommendations
from app.ai_limits import ChatLimitExceeded, reserve_chat
from app.api.chat import answer_question, get_engine_factory, get_knowledge_source
from app.config import settings
from app.db import _make_engine, init_db
from app.main import app
from app.messaging import inbound
from app.models import (
    AIEngineType, AIRequestLease, AIUsageCounter, ConversationLog, HotelSettings, UserNote,
)
from app.ui import routes as ui_routes
from tests.conftest import ADMIN_HEADERS, FakeEngine, FakeKnowledgeSource, FakeMessagingProvider


@pytest.fixture
def shared_engine(tmp_path):
    engine = _make_engine(f"sqlite:///{(tmp_path / 'limits.db').as_posix()}")
    init_db(engine)
    yield engine
    engine.dispose()


def test_public_ip_limit_survives_new_session_hotel_and_spoofed_header(client, monkeypatch):
    monkeypatch.setattr(settings, "chat_per_visitor_per_minute", 1)
    fake = FakeEngine()
    app.dependency_overrides[get_knowledge_source] = lambda: FakeKnowledgeSource()
    app.dependency_overrides[get_engine_factory] = lambda: (lambda *args: fake)
    first = client.post("/chat", headers=ADMIN_HEADERS, json={"hotel_id":"h1", "region":"r", "question":"hi"})
    assert first.status_code == 200
    second = client.post("/chat", headers={**ADMIN_HEADERS, "X-Forwarded-For": "203.0.113.55"}, json={
        "hotel_id":"h2", "region":"r", "question":"again", "session_id":str(uuid4()),
    })
    assert second.status_code == 429
    assert 1 <= int(second.headers["Retry-After"]) <= 60
    assert len(fake.calls) == 1


def test_website_and_api_share_ip_quota(client, db, monkeypatch):
    monkeypatch.setattr(settings, "chat_per_visitor_per_minute", 1)
    db.add(HotelSettings(hotel_id=ui_routes.NAHARIYA_GUIDE_HOTEL_ID, ai_engine=AIEngineType.openai))
    db.commit()
    fake = FakeEngine()
    monkeypatch.setattr(ui_routes.engine_factory, "get_engine", lambda *args: fake)
    app.dependency_overrides[get_knowledge_source] = lambda: FakeKnowledgeSource()
    app.dependency_overrides[get_engine_factory] = lambda: (lambda *args: fake)
    assert client.post("/chatbot/nahariya/ask", json={"question":"hi"}).status_code == 200
    assert client.post("/chat", headers=ADMIN_HEADERS, json={"hotel_id":"h2", "region":"r", "question":"hi"}).status_code == 429
    assert len(fake.calls) == 1


def test_quota_database_failure_blocks_paid_work(client, monkeypatch):
    fake = FakeEngine()
    app.dependency_overrides[get_knowledge_source] = lambda: FakeKnowledgeSource()
    app.dependency_overrides[get_engine_factory] = lambda: (lambda *args: fake)

    def broken(*args):
        raise OperationalError("fixture", {}, Exception("unavailable"))

    monkeypatch.setattr(ai_limits, "_reserve", broken)
    response = client.post("/chat", headers=ADMIN_HEADERS, json={"hotel_id":"h1", "region":"r", "question":"hi"})
    assert response.status_code == 503
    assert not fake.calls
    # Emergency questions use the original chat path and the same admission limits.
    emergency = client.post("/chat", headers=ADMIN_HEADERS, json={
        "hotel_id":"h1", "region":"r", "question":"אבא שלי לא נושם",
    })
    assert emergency.status_code == 503
    assert not fake.calls


def test_shared_global_budget_survives_engine_restart(shared_engine, monkeypatch):
    monkeypatch.setattr(settings, "chat_global_per_day", 1)
    with reserve_chat(shared_engine, "a", "203.0.113.1"):
        pass
    restarted = _make_engine(str(shared_engine.url))
    try:
        with pytest.raises(ChatLimitExceeded) as exc:
            with reserve_chat(restarted, "b", "203.0.113.2"):
                pytest.fail("Global budget must cover every hotel and worker")
        assert exc.value.status_code == 429
        with Session(restarted) as db:
            assert all("203.0.113" not in row.scope_key for row in db.scalars(select(AIUsageCounter)))
    finally:
        restarted.dispose()


def test_emergency_uses_existing_global_budget(client, monkeypatch):
    monkeypatch.setattr(settings, "chat_global_per_day", 1)
    fake = FakeEngine()
    app.dependency_overrides[get_knowledge_source] = lambda: FakeKnowledgeSource()
    app.dependency_overrides[get_engine_factory] = lambda: (lambda *args: fake)
    body = {"hotel_id":"h1", "region":"r", "question":"hello"}
    assert client.post("/chat", headers=ADMIN_HEADERS, json=body).status_code == 200
    assert client.post("/chat", headers=ADMIN_HEADERS, json=body).status_code == 429
    body["question"] = "There is a fire in my building"
    emergency = client.post("/chat", headers=ADMIN_HEADERS, json=body)
    assert emergency.status_code == 429
    assert len(fake.calls) == 1


@pytest.mark.parametrize("setting", ["chat_per_visitor_per_day", "chat_per_hotel_per_day"])
def test_daily_limits_reset_and_failed_admission_is_atomic(shared_engine, monkeypatch, setting):
    monkeypatch.setattr(settings, setting, 1)
    now = datetime(2026, 12, 24, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(ai_limits, "_now", lambda: now)
    with reserve_chat(shared_engine, "hotel", "visitor"):
        pass
    now += timedelta(minutes=2)
    with pytest.raises(ChatLimitExceeded):
        with reserve_chat(shared_engine, "hotel", "visitor"):
            pass
    with Session(shared_engine) as db:
        counter = db.scalar(select(AIUsageCounter).where(AIUsageCounter.scope_key == "global_day"))
        assert counter.count == 1
    now += timedelta(days=1)
    with reserve_chat(shared_engine, "hotel", "visitor"):
        pass


def test_parallel_admission_cannot_exceed_shared_capacity(shared_engine, monkeypatch):
    monkeypatch.setattr(settings, "chat_max_concurrent", 2)
    gate, release = Barrier(9), Event()

    def attempt(index):
        # Independent engine/connection, as in separate production workers.
        engine = _make_engine(str(shared_engine.url))
        try:
            try:
                with reserve_chat(engine, "hotel", f"visitor-{index}"):
                    gate.wait(timeout=10)
                    assert release.wait(10)
                    return True
            except ChatLimitExceeded as exc:
                assert exc.status_code == 503
                gate.wait(timeout=10)
                return False
        finally:
            engine.dispose()

    with ThreadPoolExecutor(8) as pool:
        futures = [pool.submit(attempt, index) for index in range(8)]
        try:
            gate.wait(timeout=10)
        finally:
            release.set()
        assert sum(f.result(timeout=10) for f in futures) == 2
    with Session(shared_engine) as db:
        assert not list(db.scalars(select(AIRequestLease)))


def test_no_connection_is_held_while_waiting(shared_engine, monkeypatch):
    """Otherwise a burst of visitors uses up the pool and they all get errors."""
    held = []
    reserve, fake = ai_limits._reserve, FakeEngine()
    ask = fake.ask

    def spy(name, call):
        def wrapper(*args, **kwargs):
            held.append((name, shared_engine.pool.checkedout()))
            return call(*args, **kwargs)
        return wrapper

    monkeypatch.setattr(ai_limits, "_reserve", spy("reserve", reserve))
    monkeypatch.setattr(fake, "ask", spy("ask", ask))
    monkeypatch.setattr(fake, "review", spy("review", fake.review))
    with Session(shared_engine, autoflush=False, expire_on_commit=False) as db:
        db.add(HotelSettings(hotel_id="h1", ai_engine=AIEngineType.openai))
        db.commit()

        def engine_factory(hotel_id, db):
            assert db.scalar(select(HotelSettings.id)) is not None
            return fake

        answer_question("h1", "r", "hi", "", db, engine_factory, session_key="s")
    assert held == [("reserve", 0), ("ask", 0), ("review", 0)]


def test_no_connection_is_held_while_reading_a_note(shared_engine, monkeypatch):
    held, fake = [], FakeEngine()

    def extract(*args):
        held.append(shared_engine.pool.checkedout())
        return []

    monkeypatch.setattr(fake, "extract_recommendations", extract)
    monkeypatch.setattr(recommendations.engine_factory, "get_engine", lambda *args: fake)
    monkeypatch.setattr(
        recommendations, "SessionLocal",
        lambda: Session(shared_engine, autoflush=False, expire_on_commit=False),
    )
    with Session(shared_engine) as db:
        note = UserNote(channel="website", message="Try the cafe", conversation=ConversationLog(
            hotel_id="h1", region="r", question="q", answer="a", found_in_kb=True, ai_engine="fake",
        ))
        db.add(note)
        db.commit()
        note_id = note.id
    recommendations.collect_from_note(note_id, "web:a")
    assert held == [0]


def test_failure_releases_capacity_but_does_not_refund_paid_budget(shared_engine, monkeypatch):
    monkeypatch.setattr(settings, "chat_max_concurrent", 1)
    with pytest.raises(RuntimeError):
        with reserve_chat(shared_engine, "hotel", "visitor"):
            raise RuntimeError("provider failed after accepting request")
    with reserve_chat(shared_engine, "hotel", "visitor"):
        pass
    with Session(shared_engine) as db:
        counter = db.scalar(select(AIUsageCounter).where(AIUsageCounter.scope_key == "global_day"))
        assert counter.count == 2


def test_expired_crash_lease_recovers_capacity(shared_engine, monkeypatch):
    monkeypatch.setattr(settings, "chat_max_concurrent", 1)
    with Session(shared_engine) as db, db.begin():
        db.add(AIRequestLease(id="crashed-worker", expires_at=ai_limits._now() - timedelta(seconds=1)))
    with reserve_chat(shared_engine, "hotel", "visitor"):
        pass
    with Session(shared_engine) as db:
        assert not list(db.scalars(select(AIRequestLease)))


def test_unknown_hotel_uses_no_quota(client, db):
    app.dependency_overrides[get_knowledge_source] = lambda: FakeKnowledgeSource()
    for index in range(3):
        body = {"hotel_id": f"missing-{index}", "region": "r", "question": "hi"}
        assert client.post("/chat", headers=ADMIN_HEADERS, json=body).status_code == 404
    assert list(db.scalars(select(AIUsageCounter.scope_key))) == [ai_limits.LOCK_KEY]


@pytest.mark.parametrize("host,expected", [
    ("203.0.113.7", "web:203.0.113.7"),
    ("::ffff:203.0.113.7", "web:203.0.113.7"),
    ("2001:db8:1:2:aaaa::1", "web:2001:db8:1:2::/64"),
    ("2001:db8:1:2:bbbb::9", "web:2001:db8:1:2::/64"),
    ("2001:db8:1:3::1", "web:2001:db8:1:3::/64"),
    ("fe80::1%eth0", "web:fe80::/64"),
    ("testclient", "web:testclient"),
    (None, "web:unknown"),
])
def test_web_visitor_key(host, expected):
    assert ai_limits.web_visitor_key(host) == expected


@pytest.mark.parametrize("question,phrase", [
    ("איפה החוף?", "נסו שוב|נחזור לענות"),
    ("Where is the beach?", "try again|be back"),
])
@pytest.mark.parametrize("setting,limit,status", [
    ("chat_per_visitor_per_minute", 1, 429),
    ("chat_global_per_day", 1, 429),
    ("ai_monthly_budget_usd", 0, 429),
    ("chat_max_concurrent", 0, 503),
])
def test_refusal_is_in_guest_language(
    client, monkeypatch, question, phrase, setting, limit, status
):
    monkeypatch.setattr(settings, setting, limit)
    now = datetime(2026, 12, 24, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(ai_limits, "_now", lambda: now)
    fake = FakeEngine()
    app.dependency_overrides[get_knowledge_source] = lambda: FakeKnowledgeSource()
    app.dependency_overrides[get_engine_factory] = lambda: (lambda *args: fake)
    body = {"hotel_id": "h1", "region": "r", "question": question}
    for _ in range(limit):
        assert client.post("/chat", headers=ADMIN_HEADERS, json=body).status_code == 200
    response = client.post("/chat", headers=ADMIN_HEADERS, json=body)
    assert response.status_code == status
    assert "Retry-After" in response.headers  # the web pages rely on this marker
    detail = response.json()["detail"]
    assert re.search(phrase, detail)
    assert "101" not in detail
    assert len(fake.calls) == limit


@pytest.mark.parametrize("retry_after,status,expected", [
    (30, 429, "in a minute"),
    (3600, 429, "tomorrow"),
    (5 * 86400, 429, "next month"),
    (2, 503, "in a moment"),
])
def test_limit_message_says_when_to_return(retry_after, status, expected):
    exc = ChatLimitExceeded("internal", retry_after, status)
    assert expected in ai_limits.limit_message("hi", exc)


def test_whatsapp_guest_gets_localized_refusal(db, monkeypatch):
    monkeypatch.setattr(settings, "ai_monthly_budget_usd", 0)
    db.add(HotelSettings(hotel_id="wa-limit", ai_engine=AIEngineType.openai))
    db.commit()
    provider, fake = FakeMessagingProvider(), FakeEngine()
    monkeypatch.setattr(inbound.messaging_factory, "get_messaging_provider", lambda *args: provider)
    monkeypatch.setattr(inbound.engine_factory, "get_engine", lambda *args: fake)
    asyncio.run(inbound.process_inbound_message("wa-limit", "+972500000000", "איפה החוף?"))
    [(_, text)] = provider.sent
    assert "הגענו למכסת השאלות" in text
    assert not fake.calls
