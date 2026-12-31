from datetime import date

from sqlalchemy import Date
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class DailyUsage(Base):
    """How much the chatbot was used on one UTC day, all hotels together.
    Kept forever, so it holds totals only: nothing here identifies anyone.

    Written by app/ai_limits.py, read by GET /admin/stats.
    """

    __tablename__ = "daily_usage"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    # Different network addresses that asked something. A household or a
    # mobile carrier's shared address counts once; a visitor who returns on
    # another day counts again, so never add days up into "users".
    visitors: Mapped[int] = mapped_column(default=0)
    # Chats in which something was asked. A page refresh starts a new one.
    conversations: Mapped[int] = mapped_column(default=0)
    questions: Mapped[int] = mapped_column(default=0)
