from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import ai_limits
from app.ai_cost import MAX_QUESTION_MICRO_USD, UNKNOWN_CALL_MICRO_USD, cost_meter, record_call
from app.ai_limits import COST_KEY, ChatLimitExceeded, reserve_chat
from app.config import settings
from app.db import _make_engine, init_db
from app.engines import claude_engine, openai_engine
from app.models import AIRequestLease, AIUsageCounter


@pytest.fixture
def bind(tmp_path):
    engine = _make_engine(f"sqlite:///{(tmp_path / 'budget.db').as_posix()}")
    init_db(engine)
    yield engine
    engine.dispose()


def spent(bind):
    with Session(bind) as db:
        return list(db.scalars(
            select(AIUsageCounter.count)
            .where(AIUsageCounter.scope_key == COST_KEY)
            .order_by(AIUsageCounter.window_start)
        ))


def ask(bind, searches=0):
    with reserve_chat(bind, "hotel", "visitor"):
        record_call("gpt-5.6-luna", uncached_input=0, output=0, searches=searches)


def test_budget_blocks_until_next_month(bind, monkeypatch):
    now = datetime(2026, 12, 30, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(ai_limits, "_now", lambda: now)
    monkeypatch.setattr(settings, "ai_monthly_budget_usd", 0.20)
    ask(bind, searches=6)  # $0.06, so the next question could pass $0.20
    with pytest.raises(ChatLimitExceeded) as exc:
        ask(bind)
    assert exc.value.status_code == 429
    assert exc.value.retry_after == 36 * 3600
    now += timedelta(days=1)  # daily counters reset, the budget doesn't
    with pytest.raises(ChatLimitExceeded):
        ask(bind)
    now += timedelta(days=1)
    ask(bind)
    assert spent(bind) == [60_000, 0]


def test_budget_survives_daily_counter_pruning(bind, monkeypatch):
    now = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(ai_limits, "_now", lambda: now)
    ask(bind, searches=1)
    now += timedelta(days=20)
    ask(bind, searches=1)
    assert spent(bind) == [20_000]


def test_questions_in_progress_hold_back_budget(bind, monkeypatch):
    monkeypatch.setattr(settings, "ai_monthly_budget_usd", 0.20)
    with reserve_chat(bind, "hotel", "a"):
        with pytest.raises(ChatLimitExceeded):
            ask(bind)
    ask(bind)


def test_failed_question_and_crashed_worker_are_charged(bind):
    with pytest.raises(RuntimeError):
        with reserve_chat(bind, "hotel", "visitor"):
            record_call("gpt-5.6-luna", uncached_input=0, output=0, searches=1)
            raise RuntimeError("failed after a paid call")
    assert spent(bind) == [10_000]
    with Session(bind) as db, db.begin():
        db.add(AIRequestLease(id="crashed", expires_at=ai_limits._now() - timedelta(seconds=1)))
    ask(bind)
    assert spent(bind) == [10_000 + MAX_QUESTION_MICRO_USD]


def test_unlisted_model_is_charged_at_a_high_rate():
    with cost_meter() as costs:
        record_call("future-model", uncached_input=1000, output=1000)
    assert costs == [35_000]


def test_engines_report_real_usage(monkeypatch):
    openai_response = SimpleNamespace(
        usage=SimpleNamespace(
            input_tokens=10_000, output_tokens=1_000,
            input_tokens_details=SimpleNamespace(cached_tokens=4_000, cache_write_tokens=2_000),
        ),
        output=[SimpleNamespace(type="web_search_call"), SimpleNamespace(type="message")],
    )
    claude_response = SimpleNamespace(usage=SimpleNamespace(
        input_tokens=1_000, output_tokens=100,
        cache_read_input_tokens=None, cache_creation_input_tokens=None,
    ))
    monkeypatch.setattr(openai_engine, "run_with_deadline", lambda *a: openai_response)
    monkeypatch.setattr(claude_engine, "run_with_deadline", lambda *a: claude_response)
    with cost_meter() as costs:
        openai_engine.OpenAIAdapter("k", "gpt-5.6-luna")._create(timeout=1)
        claude_engine.ClaudeAdapter("k", "claude-haiku-4-5-20251001")._create(timeout=1)
    # 4000*0.20 + 4000*0.02 + 2000*0.25 + 1000*1.20 + one search; 1000*1 + 100*5
    assert costs == [12_580, 1_500]


@pytest.mark.parametrize("module,adapter", [
    (openai_engine, openai_engine.OpenAIAdapter), (claude_engine, claude_engine.ClaudeAdapter),
])
def test_timeout_is_charged_an_estimate(monkeypatch, module, adapter):
    def timeout(*args):
        raise TimeoutError

    monkeypatch.setattr(module, "run_with_deadline", timeout)
    with cost_meter() as costs, pytest.raises(TimeoutError):
        adapter("k")._create(timeout=1)
    assert costs == [UNKNOWN_CALL_MICRO_USD]
