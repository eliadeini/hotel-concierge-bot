"""Admin endpoints for reviewing guest recommendations."""

import secrets

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.models.recommendation import Recommendation, RecommendationStatus


def _require_admin(x_admin_token: str = Header(default="")) -> None:
    if not settings.admin_token:
        raise HTTPException(status_code=503, detail="Admin endpoint not configured")
    if not secrets.compare_digest(x_admin_token, settings.admin_token):
        raise HTTPException(status_code=401, detail="Invalid admin token")


router = APIRouter(prefix="/admin/recommendations", dependencies=[Depends(_require_admin)])


class StatusUpdate(BaseModel):
    status: RecommendationStatus


@router.get("")
def list_recommendations(
    status: RecommendationStatus | None = None, db: Session = Depends(get_db)
) -> list[dict]:
    """Newest first, each with the guest's original words for checking."""
    query = db.query(Recommendation)
    if status is not None:
        query = query.filter_by(status=status)
    return [
        {
            "id": row.id,
            "status": row.status.value,
            "hotel_id": row.hotel_id,
            "region": row.region,
            "name": row.name,
            "category": row.category,
            "details": row.details,
            "tags": row.tags,
            "source": "note" if row.note else "chat",
            "guest_text": row.note.message if row.note else row.conversation.question,
            "conversation_id": row.conversation_log_id,
            "created_at": row.created_at.isoformat(),
        }
        for row in query.order_by(Recommendation.id.desc())
    ]


@router.post("/{recommendation_id}/status")
def set_status(
    recommendation_id: int, req: StatusUpdate, db: Session = Depends(get_db)
) -> dict:
    row = db.get(Recommendation, recommendation_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Unknown recommendation id")
    row.status = req.status
    db.commit()
    return {"id": row.id, "status": row.status.value}
