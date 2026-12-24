from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.orm import Session

from app import ai_limits, budget_alert
from app.ai_cost import record_call
from app.ai_limits import ALERT_KEY, reserve_chat
from app.config import settings
from app.db import _make_engine, init_db
from app.models import AIUsageCounter


class ImmediateThread:
    def __init__(self, target, name=None):
        self.start = target


@pytest.fixture
def bind(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "ai_monthly_budget_usd", 1.0)
    monkeypatch.setattr(settings, "budget_alert_email", "owner@example.com")
    monkeypatch.setattr(settings, "smtp_user", "bot@example.com")
    monkeypatch.setattr(settings, "smtp_password", "test-placeholder")
    monkeypatch.setattr(budget_alert, "Thread", ImmediateThread)
    engine = _make_engine(f"sqlite:///{(tmp_path / 'alert.db').as_posix()}")
    init_db(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def sent(monkeypatch):
    amounts = []
    monkeypatch.setattr(budget_alert, "send_alert", amounts.append)
    return amounts


def spend(bind, cents):
    with reserve_chat(bind, "hotel", "visitor"):
        record_call("gpt-5.6-luna", uncached_input=0, output=0, searches=cents)


def test_alert_is_sent_once_a_month_at_80_percent(bind, sent, monkeypatch):
    now = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(ai_limits, "_now", lambda: now)
    spend(bind, 79)
    assert sent == []
    spend(bind, 1)
    assert sent == [800_000]
    now += timedelta(days=20)  # daily counter pruning must not forget the alert
    spend(bind, 1)
    spend(bind, 1)
    assert sent == [800_000]
    now += timedelta(days=20)
    spend(bind, 85)
    assert sent == [800_000, 850_000]


def test_failed_email_does_not_break_the_answer_and_is_retried(bind, monkeypatch):
    attempts = []

    def flaky(amount):
        attempts.append(amount)
        if len(attempts) == 1:
            raise OSError("mail server unavailable")

    monkeypatch.setattr(budget_alert, "send_alert", flaky)
    for cents in (80, 1, 1):
        spend(bind, cents)
    assert attempts == [800_000, 810_000]


def test_unconfigured_alert_is_not_marked_as_sent(bind, sent, monkeypatch):
    monkeypatch.setattr(settings, "smtp_password", "")
    spend(bind, 80)
    with Session(bind) as db:
        assert db.query(AIUsageCounter).filter_by(scope_key=ALERT_KEY).count() == 0
    monkeypatch.setattr(settings, "smtp_password", "test-placeholder")
    spend(bind, 1)
    assert sent == [810_000]


def test_email_content_and_encryption(bind, monkeypatch):
    events = []

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            events.append((host, port))

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def starttls(self, context):
            events.append("tls")

        def login(self, user, password):
            events.append("login")

        def send_message(self, message):
            events.append(message)

    monkeypatch.setattr(budget_alert.smtplib, "SMTP", FakeSMTP)
    budget_alert.send_alert(800_000)
    assert events[:3] == [("smtp.gmail.com", 587), "tls", "login"]
    assert events[3]["To"] == "owner@example.com"
    assert "80%" in events[3]["Subject"]
    assert "$0.80 of its $1.00" in events[3].get_content()
