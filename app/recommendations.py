"""Places guests recommend to us, collected from chat messages and notes.

Chat: the model lists them in the same structured reply that answers the
guest, so there is no extra AI call. Notes: one small AI call, made in the
background after the note is saved.

Rows start as `new`. Once approved (app/api/recommendations.py) they can be
exported with scripts/export_recommendations.py.
"""

import json
import logging
from collections.abc import Iterable

import yaml
from sqlalchemy.orm import Session

from app.ai_limits import ChatLimitExceeded, reserve_chat
from app.db import SessionLocal
from app.engines import factory as engine_factory
from app.engines.base import GuestRecommendation
from app.models.conversation_log import ConversationLog
from app.models.recommendation import Recommendation
from app.models.user_note import UserNote

logger = logging.getLogger(__name__)


def store_recommendations(
    db: Session,
    conversation: ConversationLog,
    items: Iterable[GuestRecommendation],
    note: UserNote | None = None,
) -> None:
    """`conversation` must already have an id. The caller commits."""
    for item in items:
        db.add(
            Recommendation(
                hotel_id=conversation.hotel_id,
                region=conversation.region,
                conversation_log_id=conversation.id,
                user_note_id=note.id if note else None,
                name=item.name,
                category=item.category,
                details=item.details,
                tags=item.tags,
            )
        )


def collect_from_note(note_id: int, visitor_key: str) -> None:
    """Background task with its own DB session. Uses the same limits and
    budget as a chat question, because /notes is public too. On any failure
    the note itself is still saved and listed in GET /admin/notes."""
    db = SessionLocal()
    try:
        note = db.get(UserNote, note_id)
        if note is None or not note.message:
            return
        conversation = note.conversation
        engine = engine_factory.get_engine(conversation.hotel_id, db)
        db.commit()  # holds no connection meanwhile, see answer_question()
        with reserve_chat(db.get_bind(), conversation.hotel_id, visitor_key):
            items = engine.extract_recommendations(
                note.message, conversation.question, conversation.answer
            )
        store_recommendations(db, conversation, items, note)
        db.commit()
    except ChatLimitExceeded as exc:
        logger.warning("Note %s not checked for recommendations: %s", note_id, exc.detail)
    except Exception:
        logger.exception("Could not collect recommendations from note %s", note_id)
    finally:
        db.close()


def to_markdown(rows: Iterable[Recommendation]) -> str:
    """The format of app/knowledge/files/, readable by MarkdownFileSource."""
    entries = []
    for row in rows:
        meta = yaml.safe_dump(
            {
                "region": row.region,
                "category": row.category,
                "name": row.name,
                "tags": row.tags,
                "updated": row.created_at.date(),
            },
            allow_unicode=True,
            sort_keys=False,
        )
        entries.append(f"---\n{meta}---\n{row.details}\n")
    return "\n".join(entries)


def to_jsonl(rows: Iterable[Recommendation]) -> str:
    """One document per line: `text` to embed, `metadata` to filter on."""
    lines = []
    for row in rows:
        document = {
            "id": f"recommendation-{row.id}",
            "text": f"{row.name}\n{row.details}".strip(),
            "metadata": {
                "hotel_id": row.hotel_id,
                "region": row.region,
                "category": row.category,
                "name": row.name,
                "tags": row.tags,
                "source": "note" if row.user_note_id else "chat",
                "created_at": row.created_at.isoformat(),
            },
        }
        lines.append(json.dumps(document, ensure_ascii=False) + "\n")
    return "".join(lines)
