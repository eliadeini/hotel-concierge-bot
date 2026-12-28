import enum
from datetime import datetime, timezone

from sqlalchemy import JSON, DateTime, Enum, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


class RecommendationStatus(str, enum.Enum):
    new = "new"
    approved = "approved"
    rejected = "rejected"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Recommendation(Base):
    """A place or activity a guest recommended, in chat or in a note — see
    app/recommendations.py. One row per mention, so several guests
    recommending the same place stays visible.

    Anyone can write to the public chat, so nothing here is trusted until it
    is approved by hand; only approved rows are exported.
    """

    __tablename__ = "recommendation"

    id: Mapped[int] = mapped_column(primary_key=True)
    hotel_id: Mapped[str] = mapped_column(String(64), index=True)
    region: Mapped[str] = mapped_column(String(64))
    # The exchange it came from; holds the guest's original words.
    conversation_log_id: Mapped[int] = mapped_column(
        ForeignKey("conversation_log.id", ondelete="CASCADE"), index=True
    )
    # Set when it came from a note rather than from the chat itself.
    user_note_id: Mapped[int | None] = mapped_column(
        ForeignKey("user_note.id", ondelete="CASCADE"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(200))
    category: Mapped[str] = mapped_column(String(64))
    details: Mapped[str] = mapped_column(Text)
    tags: Mapped[list[str]] = mapped_column(JSON, default=list)
    status: Mapped[RecommendationStatus] = mapped_column(
        Enum(RecommendationStatus, values_callable=lambda e: [m.value for m in e]),
        default=RecommendationStatus.new,
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    conversation: Mapped["ConversationLog"] = relationship()  # noqa: F821
    note: Mapped["UserNote | None"] = relationship()  # noqa: F821
