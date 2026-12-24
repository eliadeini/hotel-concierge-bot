from datetime import datetime, timezone

from sqlalchemy import DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class ConversationTurn(Base):
    """Short-lived link between one chat session and a ConversationLog row —
    the bot's conversation memory (see app/conversation_memory.py).

    A separate table rather than a column on ConversationLog, so the
    permanent log stays anonymous: these links are deleted after
    MEMORY_TTL, and nothing then ties one logged exchange to another.
    """

    __tablename__ = "conversation_turn"

    id: Mapped[int] = mapped_column(primary_key=True)
    hotel_id: Mapped[str] = mapped_column(String(64))
    # A random UUID (browser) or a keyed hash of the phone number
    # (WhatsApp) — never the phone number itself.
    session_key: Mapped[str] = mapped_column(String(64), index=True)
    conversation_log_id: Mapped[int] = mapped_column(
        ForeignKey("conversation_log.id", ondelete="CASCADE"), unique=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, index=True
    )

    conversation: Mapped["ConversationLog"] = relationship()  # noqa: F821
