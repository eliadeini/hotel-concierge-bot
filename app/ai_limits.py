"""Reserve paid chat capacity atomically across workers, before provider I/O."""

import hashlib
import hmac
import ipaddress
import logging
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app import budget_alert
from app.ai_cost import MAX_QUESTION_MICRO_USD, cost_meter
from app.config import settings
from app.engines.base import REVIEW_TIMEOUT_SECONDS
from app.guardrails import is_hebrew
from app.models.ai_usage import AIRequestLease, AIUsageCounter
from app.models.daily_usage import DailyUsage

logger = logging.getLogger(__name__)
LOCK_KEY = "__admission_lock__"
# This counter holds micro-dollars; its window starts on the 1st of the month.
COST_KEY = "global_month_cost"
# Present once this month's budget alert was sent (or is being sent).
ALERT_KEY = "budget_alert_sent"


class ChatLimitExceeded(Exception):
    def __init__(self, detail: str, retry_after: int, status_code: int = 429):
        self.detail = detail
        self.retry_after = retry_after
        self.status_code = status_code
        super().__init__(detail)


def limit_message(question: str, exc: ChatLimitExceeded) -> str:
    """What the visitor sees instead of an answer, in their own language."""
    if is_hebrew(question):
        if exc.status_code == 503:
            text = "יש כרגע עומס ולא הצלחתי לענות. נסו שוב בעוד רגע."
        elif exc.retry_after <= 60:
            text = "נשלחו יותר מדי שאלות בזמן קצר. נסו שוב בעוד דקה."
        elif exc.retry_after > 86400:
            text = "הגענו למכסת השאלות החודשית. נחזור לענות בתחילת החודש הבא."
        else:
            text = "הגענו למכסת השאלות היומית. נסו שוב מחר."
        return text
    if exc.status_code == 503:
        text = "I'm busy right now and couldn't answer. Please try again in a moment."
    elif exc.retry_after <= 60:
        text = "Too many questions in a short time. Please try again in a minute."
    elif exc.retry_after > 86400:
        text = "The monthly question limit has been reached. I'll be back at the start of next month."
    else:
        text = "The daily question limit has been reached. Please try again tomorrow."
    return text


def web_visitor_key(host: str | None) -> str:
    """Groups browser visitors by address. One IPv6 subscriber controls a
    whole /64 and can change address at will, so the network is counted."""
    try:
        address = ipaddress.ip_address(host or "")
    except ValueError:
        return f"web:{host or 'unknown'}"
    if address.version == 6:
        if address.ipv4_mapped:
            address = address.ipv4_mapped
        else:
            address = ipaddress.ip_network((int(address), 64), strict=False)
    return f"web:{address}"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _private_key(scope: str, value: str) -> str:
    digest = hmac.new(
        settings.master_encryption_key.encode(), value.encode(), hashlib.sha256
    ).hexdigest()
    return f"{scope}:{digest}"


def _month(now: datetime) -> tuple[int, int]:
    """Timestamps of the start of this month and of the next one (UTC)."""
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    following = (start + timedelta(days=32)).replace(day=1)
    return int(start.timestamp()), int(following.timestamp())


def _add_cost(db: Session, month: int, micro_usd: int) -> None:
    db.execute(
        update(AIUsageCounter)
        .where(AIUsageCounter.scope_key == COST_KEY, AIUsageCounter.window_start == month)
        .values(count=AIUsageCounter.count + micro_usd)
    )


def _claim_alert(db: Session, month: int) -> int | None:
    """Returns the amount spent if this caller should send the month's alert.
    Call after _add_cost: its write lock lets only one worker claim it."""
    if not budget_alert.is_configured():
        return None
    spent = db.scalar(
        select(AIUsageCounter.count).where(
            AIUsageCounter.scope_key == COST_KEY, AIUsageCounter.window_start == month
        )
    )
    threshold = settings.ai_monthly_budget_usd * 10_000 * settings.budget_alert_percent
    if spent is None or spent < threshold or db.get(AIUsageCounter, (ALERT_KEY, month)):
        return None
    db.add(AIUsageCounter(scope_key=ALERT_KEY, window_start=month, count=1))
    return spent


def _release_alert(bind, month: int) -> None:
    with Session(bind=bind) as db, db.begin():
        db.execute(
            delete(AIUsageCounter).where(
                AIUsageCounter.scope_key == ALERT_KEY, AIUsageCounter.window_start == month
            )
        )


def _lock(db: Session) -> None:
    """Serializes admission. Unlike a Python lock, this pre-seeded row is
    shared by all workers."""
    locked = db.execute(
        update(AIUsageCounter)
        .where(AIUsageCounter.scope_key == LOCK_KEY, AIUsageCounter.window_start == 0)
        .values(count=AIUsageCounter.count)
    )
    if locked.rowcount != 1:
        raise ChatLimitExceeded("Chat capacity is unavailable", 30, 503)


def _count(db: Session, limits, stamp: int) -> None:
    """Adds one to every (key, window start, window seconds, limit) counter,
    or raises if any is full. Call after _lock, in the same transaction."""
    for key, start, seconds, limit in limits:
        counter = db.get(AIUsageCounter, (key, start))
        if counter is not None and counter.count >= limit:
            raise ChatLimitExceeded("Request limit reached; please try again later", start + seconds - stamp)
        if counter is None:
            db.add(AIUsageCounter(scope_key=key, window_start=start, count=1))
        else:
            counter.count += 1


def reserve_note(bind, visitor_key: str) -> None:
    """Raises ChatLimitExceeded once the day's notes are used up."""
    stamp = int(_now().timestamp())
    day = stamp // 86400 * 86400
    try:
        with Session(bind=bind) as db, db.begin():
            _lock(db)
            _count(db, (
                (_private_key("visitor_notes", visitor_key), day, 86400, settings.notes_per_visitor_per_day),
                ("global_notes", day, 86400, settings.notes_global_per_day),
            ), stamp)
    except SQLAlchemyError:
        logger.warning("Note admission database unavailable")
        raise ChatLimitExceeded("Notes are unavailable", 30, 503) from None


def _record_usage(db: Session, now: datetime, visitor_key: str, session_day: str) -> None:
    """Adds an admitted question to the day's totals. Call after _count, in
    the same transaction: a chat counter that it has just started at 1 means
    a new chat today. Visitors need a marker of their own, because reading a
    written note uses the visitor's quota without being a question."""
    day = int(now.timestamp()) // 86400 * 86400
    usage = db.get(DailyUsage, now.date())
    if usage is None:
        usage = DailyUsage(day=now.date(), visitors=0, conversations=0, questions=0)
        db.add(usage)
    usage.questions += 1
    marker = _private_key("asked_day", visitor_key)
    if db.get(AIUsageCounter, (marker, day)) is None:
        db.add(AIUsageCounter(scope_key=marker, window_start=day, count=1))
        usage.visitors += 1
    usage.conversations += db.get(AIUsageCounter, (session_day, day)).count == 1


def _reserve(
    bind, hotel_id: str, visitor_key: str, session_key: str | None = None
) -> tuple[str, int]:
    now = _now()
    stamp = int(now.timestamp())
    minute, day = stamp // 60 * 60, stamp // 86400 * 86400
    month, next_month = _month(now)
    budget = round(settings.ai_monthly_budget_usd * 1_000_000)
    limits = [
        (_private_key("visitor_minute", visitor_key), minute, 60, settings.chat_per_visitor_per_minute),
        (_private_key("visitor_day", visitor_key), day, 86400, settings.chat_per_visitor_per_day),
        (_private_key("hotel_day", hotel_id), day, 86400, settings.chat_per_hotel_per_day),
        ("global_day", day, 86400, settings.chat_global_per_day),
    ]
    if session_key is not None:
        session_day = _private_key("session_day", session_key)
        limits += [
            (_private_key("session_minute", session_key), minute, 60, settings.chat_per_session_per_minute),
            (session_day, day, 86400, settings.chat_per_session_per_day),
        ]
    with Session(bind=bind) as db, db.begin():
        # Covers the whole short admission transaction, including the
        # active-lease count. No transaction stays open during provider I/O.
        _lock(db)
        if db.get(AIUsageCounter, (COST_KEY, month)) is None:
            db.add(AIUsageCounter(scope_key=COST_KEY, window_start=month, count=0))
            db.flush()
        expired = db.execute(delete(AIRequestLease).where(AIRequestLease.expires_at <= now)).rowcount
        if expired:
            # A crashed worker never reported its cost; assume the maximum.
            _add_cost(db, month, expired * MAX_QUESTION_MICRO_USD)
        active = db.scalar(select(func.count()).select_from(AIRequestLease))
        if active >= settings.chat_max_concurrent:
            raise ChatLimitExceeded("Chat is busy; please try again shortly", 2, 503)
        spent = db.scalar(
            select(AIUsageCounter.count).where(
                AIUsageCounter.scope_key == COST_KEY, AIUsageCounter.window_start == month
            )
        )
        # Leave room for this question and those still being answered.
        if spent + (active + 1) * MAX_QUESTION_MICRO_USD > budget:
            logger.warning("Monthly AI budget reached: %.2f USD spent", spent / 1_000_000)
            raise ChatLimitExceeded("Chat request limit reached; please try again later", next_month - stamp)
        _count(db, limits, stamp)
        if session_key is not None:
            _record_usage(db, now, visitor_key, session_day)
        db.execute(
            delete(AIUsageCounter).where(
                AIUsageCounter.scope_key.not_in((LOCK_KEY, COST_KEY, ALERT_KEY)),
                AIUsageCounter.window_start < day - 86400,
            )
        )
        lease_id = uuid4().hex
        # At most four answer calls (search retry + closed-business retry),
        # each with an absolute deadline, and one content review. The margin
        # allows local parsing/storage. Expiry recovers slots after a crash.
        lifetime = 4 * settings.ai_call_timeout_seconds + REVIEW_TIMEOUT_SECONDS + 60
        db.add(AIRequestLease(id=lease_id, expires_at=now + timedelta(seconds=lifetime)))
    return lease_id, month


@contextmanager
def reserve_chat(bind, hotel_id: str, visitor_key: str, session_key: str | None = None):
    """Holds capacity for one paid question. `session_key` is the chat it was
    asked in; without one (e.g. reading a note for recommendations) it has no
    per-chat limit and is left out of the daily usage totals."""
    try:
        lease_id, month = _reserve(bind, hotel_id, visitor_key, session_key)
    except SQLAlchemyError:
        # Fail closed: a broken counter must never enable unmetered paid calls.
        logger.warning("Chat admission database unavailable")
        raise ChatLimitExceeded("Chat capacity is unavailable", 30, 503) from None
    costs: list[int] = []
    try:
        with cost_meter() as costs:
            yield
    finally:
        try:
            # One transaction: the cost is recorded exactly when the slot is freed.
            with Session(bind=bind) as db, db.begin():
                _add_cost(db, month, sum(costs))
                db.execute(delete(AIRequestLease).where(AIRequestLease.id == lease_id))
                alert = _claim_alert(db, month)
            if alert is not None:
                budget_alert.send_in_background(alert, lambda: _release_alert(bind, month))
        except SQLAlchemyError:
            logger.warning("Chat lease release failed; slot will expire")
