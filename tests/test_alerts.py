"""Alerts monitor tests."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.orm import Session, sessionmaker

from pod.db.engine import make_engine
from pod.db.models import Base, Job, WorkerHeartbeat
from pod.monitoring import alerts


@pytest.fixture()
def session_factory(tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    db = tmp_path / "alerts.db"
    eng = make_engine(f"sqlite:///{db}")
    Base.metadata.create_all(eng)
    SessionLocal = sessionmaker(eng, expire_on_commit=False, future=True)

    @contextmanager
    def scope() -> Iterator[Session]:
        s = SessionLocal()
        try:
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    from pod.db import engine as engine_mod
    monkeypatch.setattr(engine_mod, "engine", eng)
    monkeypatch.setattr(engine_mod, "SessionLocal", SessionLocal)
    monkeypatch.setattr(engine_mod, "session_scope", scope)
    monkeypatch.setattr(alerts, "session_scope", scope)
    yield SessionLocal


@pytest.fixture()
def captured(monkeypatch):  # type: ignore[no-untyped-def]
    calls: list[tuple[str, str]] = []

    def fake_notify(title: str, message: str, **kwargs: object) -> bool:
        calls.append((title, message))
        return True

    monkeypatch.setattr(alerts, "notify", fake_notify)
    return calls


def _add_worker(SessionLocal, worker_id: str, last_seen: datetime, status: str = "idle") -> None:
    with SessionLocal() as s:
        s.add(
            WorkerHeartbeat(
                worker_id=worker_id, last_seen=last_seen, status=status, current_job_id=None
            )
        )
        s.commit()


def _add_failed_job(SessionLocal, job_id: str, completed_at: datetime) -> None:
    with SessionLocal() as s:
        s.add(
            Job(
                id=job_id,
                job_type="gem_extract",
                payload_json="{}",
                idempotency_key=f"k:{job_id}",
                status="failed",
                attempts=3,
                max_attempts=3,
                last_error="boom" * 50,
                completed_at=completed_at,
            )
        )
        s.commit()


def test_no_signals_no_notifications(session_factory, captured) -> None:  # type: ignore[no-untyped-def]
    state = alerts.AlertState()
    now = datetime.now(timezone.utc)
    assert alerts.check(state, now=now) == 0
    assert captured == []


def test_stale_worker_fires_once(session_factory, captured) -> None:  # type: ignore[no-untyped-def]
    now = datetime.now(timezone.utc)
    _add_worker(session_factory, "gem_1", now - timedelta(minutes=15))
    state = alerts.AlertState()
    assert alerts.check(state, now=now) == 1
    assert len(captured) == 1
    assert "worker stale" in captured[0][0]
    assert "gem_1" in captured[0][1]


def test_stale_worker_suppressed_within_window(session_factory, captured) -> None:  # type: ignore[no-untyped-def]
    now = datetime.now(timezone.utc)
    _add_worker(session_factory, "gem_1", now - timedelta(minutes=15))
    state = alerts.AlertState()
    alerts.check(state, now=now)
    captured.clear()
    later = now + timedelta(minutes=30)
    assert alerts.check(state, now=later) == 0
    assert captured == []


def test_stale_worker_re_alerts_after_window(session_factory, captured) -> None:  # type: ignore[no-untyped-def]
    now = datetime.now(timezone.utc)
    _add_worker(session_factory, "gem_1", now - timedelta(minutes=15))
    state = alerts.AlertState()
    alerts.check(state, now=now)
    captured.clear()
    later = now + timedelta(minutes=61)
    assert alerts.check(state, now=later) == 1


def test_dead_worker_ignored(session_factory, captured) -> None:  # type: ignore[no-untyped-def]
    now = datetime.now(timezone.utc)
    _add_worker(session_factory, "gem_1", now - timedelta(minutes=15), status="dead")
    state = alerts.AlertState()
    assert alerts.check(state, now=now) == 0
    assert captured == []


def test_failed_job_fires_once(session_factory, captured) -> None:  # type: ignore[no-untyped-def]
    now = datetime.now(timezone.utc)
    _add_failed_job(session_factory, "j-aaaaaaaa1111", now - timedelta(minutes=1))
    state = alerts.AlertState()
    assert alerts.check(state, now=now) == 1
    assert "job failed" in captured[0][0]
    assert "gem_extract" in captured[0][1]


def test_failed_job_not_re_alerted(session_factory, captured) -> None:  # type: ignore[no-untyped-def]
    now = datetime.now(timezone.utc)
    _add_failed_job(session_factory, "j-aaaaaaaa1111", now - timedelta(minutes=1))
    state = alerts.AlertState()
    alerts.check(state, now=now)
    captured.clear()
    later = now + timedelta(minutes=5)
    assert alerts.check(state, now=later) == 0
    assert captured == []
