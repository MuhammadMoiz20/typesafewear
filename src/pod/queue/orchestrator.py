"""SQLite-backed job-queue operations.

Atomicity contract
------------------
- `claim_next` runs in a single `BEGIN IMMEDIATE` transaction. Two workers
  cannot claim the same row even when racing — SQLite's write-lock under
  WAL serializes the operation. The losing worker either claims a different
  row (if one exists) or gets `None`.
- A worker holds a job via its `worker_heartbeats` row, refreshed
  periodically. If the heartbeat goes stale (default 5 min), `reap_stale`
  resets the job to `pending` so another worker can pick it up.

`complete`, `fail`, `skip` are simple UPDATE statements. `fail` either
puts the job back into `pending` (if attempts remain) or marks it
`failed` (terminal).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from uuid_extensions import uuid7

from pod.db import engine as engine_mod
from pod.db.engine import session_scope
from pod.db.models import Job, WorkerHeartbeat, utcnow
from pod.logging import get_logger
from pod.queue.job import JobType

_log = get_logger(__name__)

# How long a worker's heartbeat can go without updating before we consider
# it dead and reclaim its in-progress jobs.
HEARTBEAT_STALE_SECONDS = 300

# Default max attempts before terminal failure.
DEFAULT_MAX_ATTEMPTS = 3


@dataclass
class ClaimedJob:
    id: str
    job_type: str
    payload_json: str
    idempotency_key: str
    attempts: int


def enqueue(
    job_type: JobType,
    payload_json: str,
    idempotency_key: str,
    *,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
) -> str | None:
    """Insert a new job. Returns the new job id, or None if a job with the
    same idempotency_key already exists.
    """
    job_id = str(uuid7())
    with session_scope() as session:
        try:
            session.add(
                Job(
                    id=job_id,
                    job_type=job_type,
                    payload_json=payload_json,
                    idempotency_key=idempotency_key,
                    status="pending",
                    attempts=0,
                    max_attempts=max_attempts,
                    created_at=utcnow(),
                )
            )
            session.flush()
        except IntegrityError:
            session.rollback()
            _log.debug("queue.enqueue.duplicate", idempotency_key=idempotency_key)
            return None
    return job_id


def claim_next(
    *,
    job_type: JobType,
    worker_id: str,
    account: str,
) -> ClaimedJob | None:
    """Atomically claim a pending (or stale-in-progress) job. Returns None if
    the queue is empty.

    Side effect: also upserts a `worker_heartbeats` row for `worker_id` and
    points its `current_job_id` at the claimed job.
    """
    now = utcnow()
    stale_cutoff = now - timedelta(seconds=HEARTBEAT_STALE_SECONDS)

    # Use a raw engine connection with SERIALIZABLE isolation (SQLAlchemy's
    # SQLite dialect maps this to BEGIN EXCLUSIVE — grabs the write lock at
    # transaction start, serializing the claim across processes). Session
    # autobegin uses DEFERRED, which lets two workers race past the SELECT
    # before either UPDATE lands.
    with engine_mod.engine.connect().execution_options(
        isolation_level="SERIALIZABLE"
    ) as conn:
        with conn.begin():
            row = conn.execute(
                text(
                    """
                    SELECT j.id, j.job_type, j.payload_json, j.idempotency_key,
                           j.attempts, j.max_attempts
                    FROM jobs j
                    LEFT JOIN worker_heartbeats w
                      ON w.current_job_id = j.id
                    WHERE j.job_type = :jt
                      AND j.attempts < j.max_attempts
                      AND (
                        j.status = 'pending'
                        OR (
                          j.status = 'in_progress'
                          AND (w.worker_id IS NULL OR w.last_seen < :cutoff)
                        )
                      )
                    ORDER BY j.created_at
                    LIMIT 1
                    """
                ),
                {"jt": job_type, "cutoff": stale_cutoff},
            ).first()

            if row is None:
                return None

            job_id, jtype, payload, idem_key, attempts, _max = row
            conn.execute(
                text(
                    """
                    UPDATE jobs SET
                        status = 'in_progress',
                        attempts = attempts + 1,
                        started_at = :now,
                        assigned_account = :acct,
                        last_error = NULL
                    WHERE id = :jid
                    """
                ),
                {"now": now, "acct": account, "jid": job_id},
            )
            conn.execute(
                text(
                    """
                    INSERT INTO worker_heartbeats (worker_id, last_seen,
                                                   current_job_id, status)
                    VALUES (:wid, :now, :jid, 'working')
                    ON CONFLICT(worker_id) DO UPDATE SET
                        last_seen = :now,
                        current_job_id = :jid,
                        status = 'working'
                    """
                ),
                {"wid": worker_id, "now": now, "jid": job_id},
            )

    return ClaimedJob(
        id=job_id,
        job_type=jtype,
        payload_json=payload,
        idempotency_key=idem_key,
        attempts=attempts + 1,
    )


def complete(job_id: str, *, worker_id: str) -> None:
    now = utcnow()
    with session_scope() as session:
        session.execute(
            text(
                """
                UPDATE jobs
                SET status = 'done', completed_at = :now, last_error = NULL
                WHERE id = :jid
                """
            ),
            {"now": now, "jid": job_id},
        )
        session.execute(
            text(
                """
                UPDATE worker_heartbeats
                SET current_job_id = NULL, status = 'idle', last_seen = :now
                WHERE worker_id = :wid
                """
            ),
            {"now": now, "wid": worker_id},
        )


def fail(
    job_id: str,
    *,
    worker_id: str,
    error: str,
    terminal: bool = False,
) -> None:
    """Mark a job as failed.

    If `terminal=True` or the job has exhausted its `max_attempts`, the job
    becomes `failed` (terminal). Otherwise it's reset to `pending` and a
    different worker (or the same one later) can retry.
    """
    now = utcnow()
    with session_scope() as session:
        job = session.get(Job, job_id)
        if not job:
            return
        if terminal or job.attempts >= job.max_attempts:
            job.status = "failed"
            job.completed_at = now
        else:
            job.status = "pending"  # retry
            job.assigned_account = None
        job.last_error = error[:4000]  # cap to keep DB sane

        session.execute(
            text(
                """
                UPDATE worker_heartbeats
                SET current_job_id = NULL, status = 'idle', last_seen = :now
                WHERE worker_id = :wid
                """
            ),
            {"now": now, "wid": worker_id},
        )


def skip(job_id: str, *, worker_id: str, reason: str) -> None:
    """Terminally skip a job. Used by the supervisor when retrying would
    waste resources (e.g. source product moved, page permanently broken).
    """
    now = utcnow()
    with session_scope() as session:
        job = session.get(Job, job_id)
        if not job:
            return
        job.status = "skipped"
        job.completed_at = now
        job.last_error = f"skipped: {reason}"[:4000]
        session.execute(
            text(
                """
                UPDATE worker_heartbeats
                SET current_job_id = NULL, status = 'idle', last_seen = :now
                WHERE worker_id = :wid
                """
            ),
            {"now": now, "wid": worker_id},
        )


def heartbeat(worker_id: str, *, status: str = "working", job_id: str | None = None) -> None:
    """Refresh a worker's heartbeat. Cheap, call from inside long operations."""
    now = utcnow()
    with session_scope() as session:
        session.execute(
            text(
                """
                INSERT INTO worker_heartbeats (worker_id, last_seen, current_job_id, status)
                VALUES (:wid, :now, :jid, :st)
                ON CONFLICT(worker_id) DO UPDATE SET
                    last_seen = :now,
                    current_job_id = COALESCE(:jid, worker_heartbeats.current_job_id),
                    status = :st
                """
            ),
            {"wid": worker_id, "now": now, "jid": job_id, "st": status},
        )


def mark_dead(worker_id: str) -> None:
    """Mark a worker dead — used on clean shutdown."""
    with session_scope() as session:
        wh = session.get(WorkerHeartbeat, worker_id)
        if wh:
            wh.status = "dead"
            wh.current_job_id = None
            wh.last_seen = utcnow()


@dataclass
class QueueStats:
    pending: int
    in_progress: int
    done: int
    failed: int
    skipped: int
    needs_retry: int


def stats(job_type: JobType | None = None) -> QueueStats:
    with session_scope() as session:
        clause = "WHERE job_type = :jt" if job_type else ""
        params = {"jt": job_type} if job_type else {}
        result = session.execute(
            text(f"SELECT status, COUNT(*) FROM jobs {clause} GROUP BY status"),
            params,
        ).all()
        rows: dict[str, int] = {str(r[0]): int(r[1]) for r in result}
    return QueueStats(
        pending=int(rows.get("pending", 0)),
        in_progress=int(rows.get("in_progress", 0)),
        done=int(rows.get("done", 0)),
        failed=int(rows.get("failed", 0)),
        skipped=int(rows.get("skipped", 0)),
        needs_retry=int(rows.get("needs_retry", 0)),
    )


def reap_stale(*, stale_seconds: int = HEARTBEAT_STALE_SECONDS) -> int:
    """Reset in-progress jobs whose worker is dead to pending. Returns count."""
    cutoff = utcnow() - timedelta(seconds=stale_seconds)
    with session_scope() as session:
        result = session.execute(
            text(
                """
                UPDATE jobs
                SET status = 'pending', assigned_account = NULL,
                    last_error = COALESCE(last_error, '') || ' [reaped: worker died]'
                WHERE status = 'in_progress'
                  AND id IN (
                    SELECT j.id FROM jobs j
                    LEFT JOIN worker_heartbeats w ON w.current_job_id = j.id
                    WHERE j.status = 'in_progress'
                      AND (w.worker_id IS NULL OR w.last_seen < :cutoff)
                  )
                """
            ),
            {"cutoff": cutoff},
        )
        n = result.rowcount if hasattr(result, "rowcount") else 0
    n = int(n or 0)
    if n:
        _log.warning("queue.reap.stale", count=n)
    return n


def _utcnow_naive() -> datetime:
    """Helper for testing — DB columns are timezone-naive in SQLite."""
    return datetime.now(timezone.utc).replace(tzinfo=None)
