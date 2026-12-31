"""Admin endpoint for the daily usage totals."""

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.api.auth import require_admin
from app.db import get_db
from app.models.daily_usage import DailyUsage

router = APIRouter(prefix="/admin/stats", dependencies=[Depends(require_admin)])


@router.get("")
def usage_stats(db: Session = Depends(get_db)) -> dict:
    """Newest day first. There is deliberately no total of visitors: someone
    who came on three days would be counted three times."""
    rows = db.query(DailyUsage).order_by(DailyUsage.day.desc()).all()
    return {
        "total_conversations": sum(row.conversations for row in rows),
        "total_questions": sum(row.questions for row in rows),
        "average_daily_visitors": (
            round(sum(row.visitors for row in rows) / len(rows), 1) if rows else 0
        ),
        "days_with_visitors": len(rows),
        "days": [
            {
                "day": row.day.isoformat(),
                "visitors": row.visitors,
                "conversations": row.conversations,
                "questions": row.questions,
            }
            for row in rows
        ],
    }
