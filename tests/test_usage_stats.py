"""Per-chat limits and the daily usage totals (app/ai_limits.py)."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.orm import Session

from app import ai_limits
from app.ai_limits import ChatLimitExceeded, reserve_chat
from app.config import settings
from app.db import _make_engine, init_db
from app.models import AIEngineType, DailyUsage, HotelSettings
from app.ui import routes as ui_routes
from tests.conftest import ADMIN_HEADERS, FakeEngine

ASK = "/chatbot/nahariya/ask"


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """Midday, so that no test crosses a minute or a day by accident."""
    now = [datetime(2026, 12, 24, 12, tzinfo=timezone.utc)]
    monkeypatch.setattr(ai_limits, "_now", lambda: now[0])
    return now


@pytest.fixture
def site(client, db, monkeypatch):
    db.add(HotelSettings(hotel_id=ui_routes.NAHARIYA_GUIDE_HOTEL_ID, ai_engine=AIEngineType.openai))
    db.commit()
    fake = FakeEngine()
    monkeypatch.setattr(ui_routes.engine_factory, "get_engine", lambda *args: fake)
    return client


def ask(bind, visitor, session):
    with reserve_chat(bind, "hotel", visitor, session):
        pass


def stats(client):
    response = client.get("/admin/stats", headers=ADMIN_HEADERS)
    assert response.status_code == 200
    return response.json()


@pytest.mark.parametrize("setting", ["chat_per_session_per_minute", "chat_per_session_per_day"])
def test_full_chat_does_not_block_others_at_the_same_address(site, monkeypatch, setting):
    monkeypatch.setattr(settings, setting, 2)
    first = site.post(ASK, json={"question": "hi"})
    session = first.json()["session_id"]
    assert site.post(ASK, json={"question": "hi", "session_id": session}).status_code == 200
    assert site.post(ASK, json={"question": "hi", "session_id": session}).status_code == 429
    assert site.post(ASK, json={"question": "hi"}).status_code == 200


def test_new_chats_cannot_get_past_the_address_limit(site, monkeypatch):
    monkeypatch.setattr(settings, "chat_per_visitor_per_day", 2)
    codes = [site.post(ASK, json={"question": "hi"}).status_code for _ in range(3)]
    assert codes == [200, 200, 429]


def test_a_household_can_ask_more_than_one_chat_may(db):
    for session in range(3):
        for _ in range(settings.chat_per_session_per_minute):
            ask(db.get_bind(), "web:home", f"chat-{session}")


def test_daily_totals(client, db, clock):
    bind = db.get_bind()
    ask(bind, "web:a", "a1")
    ask(bind, "web:a", "a1")
    ask(bind, "web:a", "a2")
    ask(bind, "web:b", "b1")
    with reserve_chat(bind, "hotel", "web:c"):  # a note being read, not a question
        pass
    clock[0] += timedelta(days=1)
    ask(bind, "web:a", "a3")
    assert stats(client) == {
        "total_conversations": 4,
        "total_questions": 5,
        "average_daily_visitors": 1.5,
        "days_with_visitors": 2,
        "days": [
            {"day": "2026-12-25", "visitors": 1, "conversations": 1, "questions": 1},
            {"day": "2026-12-24", "visitors": 2, "conversations": 3, "questions": 4},
        ],
    }


def test_totals_outlive_the_pruned_counters(client, db, clock):
    ask(db.get_bind(), "web:a", "a1")
    clock[0] += timedelta(days=10)
    ask(db.get_bind(), "web:a", "a2")
    assert [day["day"] for day in stats(client)["days"]] == ["2027-01-03", "2026-12-24"]


def test_refused_question_is_not_counted(client, db, monkeypatch):
    monkeypatch.setattr(settings, "chat_per_hotel_per_day", 1)
    ask(db.get_bind(), "web:a", "a1")
    with pytest.raises(ChatLimitExceeded):
        ask(db.get_bind(), "web:b", "b1")
    assert stats(client)["days"] == [
        {"day": "2026-12-24", "visitors": 1, "conversations": 1, "questions": 1}
    ]


def test_note_before_the_first_question_does_not_hide_the_visitor(client, db):
    with reserve_chat(db.get_bind(), "hotel", "web:a"):
        pass
    ask(db.get_bind(), "web:a", "a1")
    assert stats(client)["days"] == [
        {"day": "2026-12-24", "visitors": 1, "conversations": 1, "questions": 1}
    ]


def test_failed_answer_and_a_chat_past_midnight_are_counted(client, db, clock):
    ask(db.get_bind(), "web:a", "a1")
    clock[0] += timedelta(days=1)
    with pytest.raises(RuntimeError):
        with reserve_chat(db.get_bind(), "hotel", "web:a", "a1"):
            raise RuntimeError("AI call failed")
    assert [
        (day["visitors"], day["conversations"], day["questions"]) for day in stats(client)["days"]
    ] == [(1, 1, 1), (1, 1, 1)]


def test_simultaneous_questions_are_all_counted(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "chat_max_concurrent", 32)
    url = f"sqlite:///{(tmp_path / 'usage.db').as_posix()}"
    init_db(_make_engine(url))

    def visit(index):
        engine = _make_engine(url)  # its own connections, like another worker
        try:
            ask(engine, f"web:{index % 2}", f"chat-{index % 4}")
        finally:
            engine.dispose()

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(visit, range(16)))
    engine = _make_engine(url)
    with Session(engine) as db:
        [day] = db.query(DailyUsage).all()
        assert (day.visitors, day.conversations, day.questions) == (2, 4, 16)
    engine.dispose()


def test_stats_before_any_visit(client):
    assert stats(client)["days"] == []


def test_stats_need_the_admin_token(client):
    assert client.get("/admin/stats").status_code == 401
