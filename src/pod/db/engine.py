"""SQLAlchemy engine + session factory.

WAL mode + foreign keys enabled. WAL is critical: multiple worker
processes will read/write the DB concurrently; without WAL, writers
block all readers.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from pod.config import settings


def make_engine(url: str | None = None) -> Engine:
    db_url = url or settings.database_url
    eng = create_engine(db_url, future=True, echo=False)

    @event.listens_for(eng, "connect")
    def _on_connect(dbapi_conn, _conn_record):  # type: ignore[no-untyped-def]
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()
        # Hand transaction control back to us so we can issue BEGIN EXCLUSIVE
        # when needed. With Python's sqlite3 default, the driver implicitly
        # begins a DEFERRED transaction before any non-SELECT, which lets
        # racing workers slip past our intended IMMEDIATE/EXCLUSIVE locks.
        dbapi_conn.isolation_level = None

    @event.listens_for(eng, "begin")
    def _on_begin(conn):  # type: ignore[no-untyped-def]
        # When the connection's isolation_level execution option is set to
        # SERIALIZABLE, start a BEGIN EXCLUSIVE — strongest SQLite lock,
        # used by the job-queue claim path.
        iso = conn.get_execution_options().get("isolation_level")
        if iso == "SERIALIZABLE":
            conn.exec_driver_sql("BEGIN EXCLUSIVE")
        else:
            conn.exec_driver_sql("BEGIN")

    return eng


engine: Engine = make_engine()
SessionLocal = sessionmaker(engine, expire_on_commit=False, future=True)


@contextmanager
def session_scope() -> Iterator[Session]:
    s = SessionLocal()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()
