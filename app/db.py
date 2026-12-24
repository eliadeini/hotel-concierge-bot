import os

from sqlalchemy import create_engine, select
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings


class Base(DeclarativeBase):
    pass


def _make_engine(url: str):
    kwargs = {}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
        # In-memory SQLite must share a single connection or tables vanish
        # between sessions (used by the test suite).
        if url == "sqlite://" or ":memory:" in url:
            kwargs["poolclass"] = StaticPool
    return create_engine(url, **kwargs)


engine = _make_engine(settings.database_url)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def init_db(bind=None) -> None:
    import app.models  # noqa: F401 — registers tables on Base.metadata
    from app.models.ai_usage import AIUsageCounter

    target = bind if bind is not None else engine
    if target.dialect.name == "sqlite" and target.url.database:
        directory = os.path.dirname(target.url.database)
        if directory:
            os.makedirs(directory, exist_ok=True)
    with target.connect() as connection:
        if target.dialect.name == "sqlite":
            # SQLite's legacy transaction mode does not begin a transaction
            # for DDL. Explicitly serialize check-and-create across processes.
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        elif target.dialect.name == "postgresql":
            connection.exec_driver_sql("SELECT pg_advisory_xact_lock(741908235)")
        Base.metadata.create_all(bind=connection)
        table = AIUsageCounter.__table__
        lock_key = "__admission_lock__"
        exists = connection.scalar(select(table.c.count).where(table.c.scope_key == lock_key))
        if exists is None:
            connection.execute(table.insert().values(scope_key=lock_key, window_start=0, count=0))
        connection.commit()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
