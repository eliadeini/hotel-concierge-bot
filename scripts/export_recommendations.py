"""Export approved guest recommendations to a file.

    markdown  the app/knowledge/files/ format, for the bot's knowledge or a skill
    jsonl     one {id, text, metadata} document per line, for a RAG index

Usage (from the project root, venv active):
    python -m scripts.export_recommendations markdown recommendations.md
    python -m scripts.export_recommendations jsonl recommendations.jsonl --hotel-id nahariya-guide

A Markdown file placed in a region folder under app/knowledge/files/ is used
by the bot as trusted local knowledge, so read it first.
"""

import argparse
from pathlib import Path

from app.db import SessionLocal, init_db
from app.models.recommendation import Recommendation, RecommendationStatus
from app.recommendations import to_jsonl, to_markdown

_FORMATS = {"markdown": to_markdown, "jsonl": to_jsonl}


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Export approved guest recommendations.")
    parser.add_argument("format", choices=_FORMATS)
    parser.add_argument("output", type=Path)
    parser.add_argument("--hotel-id", help="only this hotel's recommendations")
    args = parser.parse_args(argv)

    init_db()
    db = SessionLocal()
    try:
        query = db.query(Recommendation).filter_by(status=RecommendationStatus.approved)
        if args.hotel_id:
            query = query.filter_by(hotel_id=args.hotel_id)
        rows = query.order_by(Recommendation.id).all()
        args.output.write_text(_FORMATS[args.format](rows), encoding="utf-8")
    finally:
        db.close()
    print(f"Exported {len(rows)} recommendation(s) to {args.output}")


if __name__ == "__main__":
    main()
