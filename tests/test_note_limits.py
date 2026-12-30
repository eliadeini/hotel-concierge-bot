"""The daily limits on POST /notes (app/ai_limits.py::reserve_note)."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from time import sleep

import pytest
from sqlalchemy import delete, event, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app import ai_limits
from app.ai_limits import ChatLimitExceeded, reserve_note
from app.config import settings
from app.db import _make_engine, init_db
from app.guardrails import MAX_NOTE_LENGTH
from app.models import AIUsageCounter
from app.models.conversation_log import ConversationLog
from app.models.user_note import UserNote
from app.ui import routes as ui_routes


@pytest.fixture
def shared_engine(tmp_path):
    engine = _make_engine(f"sqlite:///{(tmp_path / 'limits.db').as_posix()}")
    init_db(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def conversation_id(db):
    row = ConversationLog(
        hotel_id="h1", region="r", question="q", answer="a", found_in_kb=True, ai_engine="fake"
    )
    db.add(row)
    db.commit()
    return row.id


@pytest.fixture
def extractions(monkeypatch):
    """Records the AI extractions that POST /notes schedules, without running them."""
    scheduled = []
    monkeypatch.setattr(ui_routes, "collect_from_note", lambda note_id, key: scheduled.append(note_id))
    return scheduled


def _counters(bind) -> dict:
    with Session(bind) as db:
        return {
            (row.scope_key, row.window_start): row.count
            for row in db.scalars(select(AIUsageCounter))
            if row.scope_key != ai_limits.LOCK_KEY
        }


def test_counter_database_failure_saves_nothing(client, db, conversation_id, extractions, monkeypatch):
    def broken(*args):
        raise OperationalError("fixture", {}, Exception("unavailable"))

    body = {"conversation_id": conversation_id, "message": "hello"}
    with monkeypatch.context() as patch:
        patch.setattr(ai_limits, "_count", broken)
        response = client.post("/notes", json=body)
    assert response.status_code == 503
    assert int(response.headers["Retry-After"]) > 0
    assert db.query(UserNote).count() == 0
    assert extractions == []

    # The same note goes through once the database is back.
    assert client.post("/notes", json=body).status_code == 200
    assert db.query(UserNote).count() == len(extractions) == 1


def test_missing_lock_row_fails_closed(shared_engine):
    with Session(shared_engine) as db, db.begin():
        db.execute(delete(AIUsageCounter).where(AIUsageCounter.scope_key == ai_limits.LOCK_KEY))
    with pytest.raises(ChatLimitExceeded) as exc:
        reserve_note(shared_engine, "visitor")
    assert exc.value.status_code == 503
    assert exc.value.retry_after > 0
    assert _counters(shared_engine) == {}


def test_parallel_notes_cannot_exceed_global_limit(shared_engine, monkeypatch):
    monkeypatch.setattr(settings, "notes_global_per_day", 3)
    gate = Barrier(8)

    def attempt(index):
        # Independent engine/connection, as in separate production workers.
        engine = _make_engine(str(shared_engine.url))

        @event.listens_for(engine, "after_cursor_execute")
        def pause_after_read(conn, cursor, statement, *args):
            # Without the lock, others would read the same count meanwhile.
            if statement.startswith("SELECT"):
                sleep(0.02)

        try:
            gate.wait(timeout=10)
            reserve_note(engine, f"visitor-{index}")
            return 200
        except ChatLimitExceeded as exc:
            return exc.status_code
        finally:
            engine.dispose()

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(attempt, range(8)))
    assert sorted(results) == [200] * 3 + [429] * 5
    assert [n for (key, _), n in _counters(shared_engine).items() if key == "global_notes"] == [3]


def test_rejected_note_rolls_back_its_counters(shared_engine, monkeypatch):
    monkeypatch.setattr(settings, "notes_global_per_day", 1)
    reserve_note(shared_engine, "a")
    before = _counters(shared_engine)
    assert sorted(before.values()) == [1, 1]
    # The visitor's counter comes first: "a" would increment it, "b" insert it.
    for visitor in ("a", "b"):
        with pytest.raises(ChatLimitExceeded):
            reserve_note(shared_engine, visitor)
        assert _counters(shared_engine) == before


@pytest.mark.parametrize("setting", ["notes_per_visitor_per_day", "notes_global_per_day"])
def test_limits_reset_at_midnight_utc(shared_engine, monkeypatch, setting):
    monkeypatch.setattr(settings, setting, 1)
    now = datetime(2026, 12, 24, 23, 59, 50, tzinfo=timezone.utc)
    monkeypatch.setattr(ai_limits, "_now", lambda: now)
    reserve_note(shared_engine, "visitor")
    now += timedelta(seconds=9)
    with pytest.raises(ChatLimitExceeded) as exc:
        reserve_note(shared_engine, "visitor")
    assert (exc.value.status_code, exc.value.retry_after) == (429, 1)
    now += timedelta(seconds=1)
    reserve_note(shared_engine, "visitor")


@pytest.mark.parametrize("kinds", [("message", "sentiment"), ("sentiment", "message")])
def test_notes_and_reactions_share_a_limit(client, db, conversation_id, extractions, monkeypatch, kinds):
    monkeypatch.setattr(settings, "notes_per_visitor_per_day", 1)
    values = {"message": "hello", "sentiment": "like"}
    statuses = [
        client.post("/notes", json={"conversation_id": conversation_id, kind: values[kind]}).status_code
        for kind in kinds
    ]
    assert statuses == [200, 429]
    assert db.query(UserNote).count() == 1


def test_reactions_do_not_use_chat_quota(client, db, conversation_id):
    body = {"conversation_id": conversation_id, "sentiment": "like"}
    assert client.post("/notes", json=body).status_code == 200
    scopes = {key.split(":")[0] for key, _ in _counters(db.get_bind())}
    assert scopes == {"visitor_notes", "global_notes"}


def test_note_length_boundary(client, db, conversation_id, extractions):
    assert MAX_NOTE_LENGTH == 1000
    for length, status in ((1001, 422), (1000, 200)):
        body = {"conversation_id": conversation_id, "message": "א" * length}
        assert client.post("/notes", json=body).status_code == status
    assert [len(note.message) for note in db.query(UserNote)] == [1000]


def test_unknown_conversation_still_uses_the_limit(client, conversation_id, monkeypatch):
    """Accepted behaviour: the limit is counted before the note is looked at."""
    monkeypatch.setattr(settings, "notes_per_visitor_per_day", 1)
    assert client.post("/notes", json={"conversation_id": 999999, "sentiment": "like"}).status_code == 404
    body = {"conversation_id": conversation_id, "sentiment": "like"}
    assert client.post("/notes", json=body).status_code == 429
