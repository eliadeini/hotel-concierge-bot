"""Conversation memory: lets the model see the earlier turns of the same chat.

Stored in the DB rather than in process memory because production runs
several uvicorn workers, and read back from our own log rather than sent by
the browser, so a visitor can't forge "earlier answers" the bot never gave.
"""

import hashlib
import hmac
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.config import settings
from app.engines.base import ChatTurn
from app.models.conversation_log import ConversationLog
from app.models.conversation_turn import ConversationTurn

# How many previous question+answer pairs the model sees.
MAX_TURNS = 6

# Older turns are forgotten, and their session links deleted.
MEMORY_TTL = timedelta(hours=2)


def _cutoff() -> datetime:
    return datetime.now(timezone.utc) - MEMORY_TTL


def whatsapp_session_key(hotel_id: str, phone: str) -> str:
    """Keyed hash, so the phone number can't be recovered from the table."""
    return hmac.new(
        settings.master_encryption_key.encode(),
        f"{hotel_id}:{phone}".encode(),
        hashlib.sha256,
    ).hexdigest()


def load_history(db: Session, hotel_id: str, session_key: str) -> list[ChatTurn]:
    """The session's most recent turns, oldest first. Scoped to hotel_id, so
    a session can never read another tenant's conversation."""
    rows = (
        db.query(ConversationLog)
        .join(ConversationTurn, ConversationTurn.conversation_log_id == ConversationLog.id)
        .filter(
            ConversationTurn.hotel_id == hotel_id,
            ConversationTurn.session_key == session_key,
            ConversationTurn.created_at >= _cutoff(),
        )
        .order_by(ConversationTurn.id.desc())
        .limit(MAX_TURNS)
        .all()
    )
    return [ChatTurn(question=row.question, answer=row.answer) for row in reversed(rows)]


def remember_turn(
    db: Session, hotel_id: str, session_key: str, conversation: ConversationLog
) -> None:
    """Links an already-flushed log row to its session and drops every
    expired link. The caller commits."""
    db.query(ConversationTurn).filter(ConversationTurn.created_at < _cutoff()).delete(
        synchronize_session=False
    )
    db.add(
        ConversationTurn(
            hotel_id=hotel_id,
            session_key=session_key,
            conversation_log_id=conversation.id,
        )
    )
