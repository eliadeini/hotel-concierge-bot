import multiprocessing

from sqlalchemy import inspect, select
from sqlalchemy.orm import Session

from app.db import Base, _make_engine, init_db
from app.models import AIUsageCounter, ConversationLog


def _start_worker(url, gate, result):
    engine = _make_engine(url)
    try:
        gate.wait(timeout=20)
        init_db(engine)
        result.put(None)
    except Exception as exc:
        result.put(f"{type(exc).__name__}: {exc}")
    finally:
        engine.dispose()


def test_two_processes_upgrade_existing_database_without_schema_race(tmp_path):
    url = f"sqlite:///{(tmp_path / 'production.db').as_posix()}"
    engine = _make_engine(url)
    old_tables = [
        table for table in Base.metadata.sorted_tables
        if table.name not in {
            "conversation_turn", "ai_usage_counter", "ai_request_lease", "recommendation",
            "daily_usage",
        }
    ]
    Base.metadata.create_all(engine, tables=old_tables)
    with Session(engine) as db, db.begin():
        db.add(ConversationLog(
            hotel_id="legacy", region="r", question="old question", answer="old answer",
            found_in_kb=True, ai_engine="fake",
        ))

    context = multiprocessing.get_context("spawn")
    gate, result = context.Barrier(3), context.Queue()
    workers = [context.Process(target=_start_worker, args=(url, gate, result)) for _ in range(2)]
    try:
        for worker in workers:
            worker.start()
        gate.wait(timeout=30)
        outcomes = [result.get(timeout=30) for _ in workers]
        assert outcomes == [None, None]
        for worker in workers:
            worker.join(timeout=10)
            assert worker.exitcode == 0
        init_db(engine)  # repeated worker/preflight startup remains idempotent
        with Session(engine) as db:
            assert db.scalar(select(ConversationLog)).answer == "old answer"
            assert len(list(db.scalars(select(AIUsageCounter)))) == 1
        inspector = inspect(engine)
        assert {
            "conversation_turn", "ai_usage_counter", "ai_request_lease", "recommendation",
            "daily_usage",
        } <= set(inspector.get_table_names())
        assert {index["name"] for index in inspector.get_indexes("conversation_turn")} >= {
            "ix_conversation_turn_session_key", "ix_conversation_turn_created_at",
        }
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join(timeout=5)
        result.close()
        engine.dispose()
