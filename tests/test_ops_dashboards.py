"""Tests for /jobs and /workers operational dashboards (Phase 11)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker
from uuid_extensions import uuid7

from pod.db.engine import make_engine
from pod.db.models import Base, Job, WorkerHeartbeat


@pytest.fixture()
def client(tmp_path, monkeypatch) -> Iterator[TestClient]:  # type: ignore[no-untyped-def]
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    from pod import config as config_mod
    from pod.db import engine as engine_mod

    monkeypatch.setattr(config_mod.settings, "data_dir", data_dir)
    monkeypatch.setattr(config_mod.settings, "db_path", data_dir / "p.db")

    eng = make_engine(f"sqlite:///{data_dir}/p.db")
    Base.metadata.create_all(eng)
    SessionLocal = sessionmaker(eng, expire_on_commit=False, future=True)
    monkeypatch.setattr(engine_mod, "engine", eng)
    monkeypatch.setattr(engine_mod, "SessionLocal", SessionLocal)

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

    monkeypatch.setattr(engine_mod, "session_scope", scope)
    # Routes captured `session_scope` at import time — re-bind those, too.
    from pod.dashboard.routes import jobs as jobs_routes
    from pod.dashboard.routes import workers as workers_routes
    monkeypatch.setattr(jobs_routes, "session_scope", scope)
    monkeypatch.setattr(workers_routes, "session_scope", scope)

    from pod.dashboard.app import create_app
    yield TestClient(create_app())


def _seed_jobs() -> tuple[str, str]:
    from pod.db.engine import session_scope
    now = datetime.now(timezone.utc)
    failed_key = "gem_extract:abc123"
    done_key = "generate:xyz:nano_banana"
    with session_scope() as s:
        s.add(Job(
            id=str(uuid7()), job_type="gem_extract", payload_json="{}",
            idempotency_key=failed_key, status="failed",
            attempts=3, max_attempts=3, assigned_account="acct-1",
            last_error="selector timeout: button[role=submit]" * 4,
            created_at=now - timedelta(minutes=5),
        ))
        s.add(Job(
            id=str(uuid7()), job_type="generate_nano_banana", payload_json="{}",
            idempotency_key=done_key, status="done",
            attempts=1, max_attempts=3, assigned_account="acct-2",
            created_at=now - timedelta(minutes=1),
        ))
        s.add(Job(
            id=str(uuid7()), job_type="generate_nano_banana", payload_json="{}",
            idempotency_key="generate:other:nano_banana", status="pending",
            attempts=0, max_attempts=3,
            created_at=now,
        ))
    return failed_key, done_key


def test_jobs_index_lists_seeded(client: TestClient) -> None:
    failed_key, done_key = _seed_jobs()
    r = client.get("/jobs")
    assert r.status_code == 200
    assert failed_key in r.text
    assert done_key in r.text
    # Stats strip rendered.
    assert "pending" in r.text and "failed" in r.text


def test_jobs_filter_by_status(client: TestClient) -> None:
    failed_key, done_key = _seed_jobs()
    r = client.get("/jobs?status=failed")
    assert r.status_code == 200
    assert failed_key in r.text
    assert done_key not in r.text


def test_jobs_filter_by_q_substring(client: TestClient) -> None:
    _seed_jobs()
    r = client.get("/jobs?q=abc123")
    assert r.status_code == 200
    assert "abc123" in r.text
    assert "generate:xyz" not in r.text


def test_workers_index_and_stale_flag(client: TestClient) -> None:
    from pod.db.engine import session_scope
    now = datetime.now(timezone.utc)
    with session_scope() as s:
        s.add(WorkerHeartbeat(
            worker_id="fresh-1", last_seen=now, status="working",
            current_job_id="job-aaa",
        ))
        s.add(WorkerHeartbeat(
            worker_id="stale-2", last_seen=now - timedelta(minutes=10),
            status="idle",
        ))
    r = client.get("/workers")
    assert r.status_code == 200
    assert "fresh-1" in r.text
    assert "stale-2" in r.text
    assert "stale" in r.text  # badge appears for stale worker
    assert "job-aaa" in r.text


def test_workers_rows_partial(client: TestClient) -> None:
    from pod.db.engine import session_scope
    with session_scope() as s:
        s.add(WorkerHeartbeat(
            worker_id="w-x", last_seen=datetime.now(timezone.utc),
            status="working",
        ))
    r = client.get("/workers/rows")
    assert r.status_code == 200
    assert "w-x" in r.text
    # Partial: no full document chrome.
    assert "<html" not in r.text.lower()
    assert "<tr" in r.text
