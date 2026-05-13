"""Queue orchestrator tests: enqueue idempotency, atomic claim under race,
stale-heartbeat reap, terminal failure after max_attempts."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from sqlalchemy.orm import Session, sessionmaker

from pod.db.engine import make_engine
from pod.db.models import Base, Job, WorkerHeartbeat
from pod.queue import orchestrator as orch
from pod.queue.job import key_gem_extract


@pytest.fixture()
def session_factory(tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    """Isolated DB + patched session_scope across all queue-related modules."""
    db = tmp_path / "q.db"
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
    monkeypatch.setattr(orch, "session_scope", scope)

    yield SessionLocal


def _payload(pid: str) -> str:
    return json.dumps({"product_id": pid, "theme_id": "t", "image_path": "x.jpg"})


def test_enqueue_is_idempotent(session_factory) -> None:  # type: ignore[no-untyped-def]
    a = orch.enqueue("gem_extract", _payload("p1"), key_gem_extract("p1"))
    b = orch.enqueue("gem_extract", _payload("p1"), key_gem_extract("p1"))
    assert a and b is None
    with session_factory() as s:
        assert s.query(Job).count() == 1


def test_claim_marks_in_progress_and_increments_attempts(session_factory) -> None:  # type: ignore[no-untyped-def]
    orch.enqueue("gem_extract", _payload("p1"), key_gem_extract("p1"))
    job = orch.claim_next(job_type="gem_extract", worker_id="w1", account="a1")
    assert job is not None and job.attempts == 1
    with session_factory() as s:
        row = s.get(Job, job.id)
        assert row.status == "in_progress"
        assert row.assigned_account == "a1"
        hb = s.get(WorkerHeartbeat, "w1")
        assert hb and hb.current_job_id == job.id


def test_two_workers_never_claim_the_same_job(session_factory) -> None:  # type: ignore[no-untyped-def]
    # Enqueue 20 jobs, race 2 worker threads. Each job must be claimed exactly once.
    for i in range(20):
        orch.enqueue("gem_extract", _payload(f"p{i}"), key_gem_extract(f"p{i}"))

    claimed: list[str] = []
    lock = threading.Lock()

    def worker(name: str) -> None:
        while True:
            job = orch.claim_next(job_type="gem_extract", worker_id=name, account=name)
            if job is None:
                return
            with lock:
                claimed.append(job.id)
            time.sleep(0.001)
            # Real workers always release before claiming again. The orchestrator's
            # heartbeat tracks one current job per worker; not releasing would
            # orphan the prior in-progress job (visible to reap_stale only).
            orch.complete(job.id, worker_id=name)

    threads = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert len(claimed) == 20
    assert len(set(claimed)) == 20  # no duplicates


def test_fail_with_attempts_remaining_returns_to_pending(session_factory) -> None:  # type: ignore[no-untyped-def]
    orch.enqueue("gem_extract", _payload("p1"), key_gem_extract("p1"), max_attempts=3)
    j1 = orch.claim_next(job_type="gem_extract", worker_id="w1", account="a")
    assert j1
    orch.fail(j1.id, worker_id="w1", error="boom")
    with session_factory() as s:
        row = s.get(Job, j1.id)
        assert row.status == "pending"
        assert row.attempts == 1  # incremented at claim, not reset on fail
    j2 = orch.claim_next(job_type="gem_extract", worker_id="w2", account="b")
    assert j2 and j2.id == j1.id


def test_fail_after_max_attempts_is_terminal(session_factory) -> None:  # type: ignore[no-untyped-def]
    orch.enqueue("gem_extract", _payload("p1"), key_gem_extract("p1"), max_attempts=2)
    # First attempt
    j = orch.claim_next(job_type="gem_extract", worker_id="w1", account="a")
    assert j
    orch.fail(j.id, worker_id="w1", error="e1")
    # Second attempt
    j2 = orch.claim_next(job_type="gem_extract", worker_id="w1", account="a")
    assert j2
    orch.fail(j2.id, worker_id="w1", error="e2")
    # Should now be terminal
    with session_factory() as s:
        row = s.get(Job, j.id)
        assert row.status == "failed"
        assert row.attempts == 2
    # Further claims see nothing
    assert orch.claim_next(job_type="gem_extract", worker_id="w1", account="a") is None


def test_complete(session_factory) -> None:  # type: ignore[no-untyped-def]
    orch.enqueue("gem_extract", _payload("p1"), key_gem_extract("p1"))
    j = orch.claim_next(job_type="gem_extract", worker_id="w1", account="a")
    assert j
    orch.complete(j.id, worker_id="w1")
    with session_factory() as s:
        row = s.get(Job, j.id)
        assert row.status == "done"
        hb = s.get(WorkerHeartbeat, "w1")
        assert hb and hb.status == "idle" and hb.current_job_id is None


def test_reap_resets_in_progress_with_dead_worker(session_factory, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    orch.enqueue("gem_extract", _payload("p1"), key_gem_extract("p1"))
    j = orch.claim_next(job_type="gem_extract", worker_id="w_dead", account="a")
    assert j

    # Backdate heartbeat past the stale cutoff.
    with session_factory() as s:
        from datetime import datetime, timedelta, timezone
        hb = s.get(WorkerHeartbeat, "w_dead")
        assert hb
        hb.last_seen = datetime.now(timezone.utc) - timedelta(hours=1)
        s.commit()

    n = orch.reap_stale()
    assert n == 1
    with session_factory() as s:
        row = s.get(Job, j.id)
        assert row.status == "pending"
        assert row.assigned_account is None
        assert "reaped" in (row.last_error or "")


def test_skip_is_terminal(session_factory) -> None:  # type: ignore[no-untyped-def]
    orch.enqueue("gem_extract", _payload("p1"), key_gem_extract("p1"))
    j = orch.claim_next(job_type="gem_extract", worker_id="w1", account="a")
    assert j
    orch.skip(j.id, worker_id="w1", reason="permanent")
    with session_factory() as s:
        row = s.get(Job, j.id)
        assert row.status == "skipped"
        assert "permanent" in (row.last_error or "")


def test_stats_groups_by_status(session_factory) -> None:  # type: ignore[no-untyped-def]
    for i in range(3):
        orch.enqueue("gem_extract", _payload(f"p{i}"), key_gem_extract(f"p{i}"))
    j = orch.claim_next(job_type="gem_extract", worker_id="w1", account="a")
    assert j
    orch.complete(j.id, worker_id="w1")
    s = orch.stats()
    assert s.done == 1
    assert s.pending == 2
