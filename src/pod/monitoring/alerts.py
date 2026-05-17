"""Periodic alerts loop.

Polls the DB on a fixed interval and fires ntfy notifications for:
  - Stale worker heartbeats (last_seen > 10min, not already 'dead').
  - Terminally failed jobs (status=failed AND attempts>=max_attempts).

State (which workers/jobs we've already alerted on) is kept in memory and
deliberately resets on process restart — the supervisor + dashboards are
the source of truth, this loop is just a nudge.
"""

from __future__ import annotations

import signal
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from pod.db.engine import session_scope
from pod.db.models import Job, WorkerHeartbeat
from pod.logging import get_logger
from pod.notify.ntfy import notify

_log = get_logger(__name__)

STALE_THRESHOLD_SECONDS = 10 * 60
STALE_RE_ALERT_SECONDS = 60 * 60
# Bound the in-memory set so a long-running monitor doesn't leak unbounded.
FAILED_ID_CACHE_MAX = 1000


@dataclass
class AlertState:
    """Mutable in-process state — survives across check() ticks but not process restarts."""

    stale_alerted_at: dict[str, datetime] = field(default_factory=dict)
    failed_job_ids_alerted: set[str] = field(default_factory=set)
    last_tick: datetime | None = None


def _safe_notify(title: str, message: str, *, tags: list[str] | None = None) -> bool:
    """Wrap notify so a transport blowup never aborts the alert pass."""
    try:
        return notify(title, message, tags=tags)
    except Exception as e:  # noqa: BLE001 — notifications are best-effort (CLAUDE.md rule 7).
        _log.error("alerts.notify_failed", error=str(e), title=title)
        return False


def _check_stale_workers(state: AlertState, now: datetime) -> int:
    cutoff = now - timedelta(seconds=STALE_THRESHOLD_SECONDS)
    re_alert_cutoff = now - timedelta(seconds=STALE_RE_ALERT_SECONDS)
    fired = 0
    with session_scope() as s:
        rows = s.execute(
            select(WorkerHeartbeat).where(
                WorkerHeartbeat.last_seen < cutoff,
                WorkerHeartbeat.status != "dead",
            )
        ).scalars().all()
        stale = [(w.worker_id, w.last_seen) for w in rows]

    for worker_id, last_seen in stale:
        prev = state.stale_alerted_at.get(worker_id)
        if prev is not None and prev > re_alert_cutoff:
            continue
        msg = f"{worker_id} last_seen={last_seen.isoformat()}"
        if _safe_notify("pod-pipeline: worker stale", msg, tags=["warning"]):
            state.stale_alerted_at[worker_id] = now
            fired += 1
    return fired


def _check_failed_jobs(state: AlertState, now: datetime, since: datetime) -> int:
    fired = 0
    with session_scope() as s:
        rows = s.execute(
            select(Job).where(
                Job.status == "failed",
                Job.attempts >= Job.max_attempts,
                Job.completed_at.is_not(None),
                Job.completed_at > since,
            )
        ).scalars().all()
        snapshot = [(j.id, j.job_type, j.last_error or "") for j in rows]

    for job_id, job_type, last_error in snapshot:
        if job_id in state.failed_job_ids_alerted:
            continue
        msg = f"{job_type} {job_id[:8]} — {last_error[:120]}"
        if _safe_notify("pod-pipeline: job failed", msg, tags=["x"]):
            state.failed_job_ids_alerted.add(job_id)
            fired += 1

    # Cheap bound: drop arbitrary entries once over cap. We don't need LRU
    # semantics — anything already in the set won't re-alert, and a job re-
    # appearing after eviction is acceptable (and exceedingly unlikely).
    if len(state.failed_job_ids_alerted) > FAILED_ID_CACHE_MAX:
        overflow = len(state.failed_job_ids_alerted) - FAILED_ID_CACHE_MAX
        for _ in range(overflow):
            state.failed_job_ids_alerted.pop()
    return fired


def check(state: AlertState, *, now: datetime | None = None) -> int:
    """Run one alert pass. Returns number of notifications fired."""
    now = now or datetime.now(timezone.utc)
    # We track failed jobs by id-set, but also accept a "since" window to avoid
    # scanning the entire failed-job history forever. First tick has no prior.
    since = state.last_tick or (now - timedelta(days=1))
    fired = 0
    fired += _check_stale_workers(state, now)
    fired += _check_failed_jobs(state, now, since)
    state.last_tick = now
    return fired


def run_loop(
    interval_seconds: int = 60,
    stop_event: threading.Event | None = None,
) -> None:
    """Run check() forever every interval_seconds. SIGINT/SIGTERM → graceful exit."""
    stop = stop_event or threading.Event()

    def _handle(signum: int, _frame: object) -> None:
        _log.info("alerts.signal", signum=signum)
        stop.set()

    # Only install signal handlers when running in the main thread; tests that
    # invoke run_loop on a worker thread would otherwise crash.
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGINT, _handle)
        signal.signal(signal.SIGTERM, _handle)

    state = AlertState()
    _log.info("alerts.loop_start", interval=interval_seconds)
    while not stop.is_set():
        try:
            fired = check(state)
            _log.info("alerts.tick", fired=fired)
        except Exception as e:  # noqa: BLE001 — keep the loop alive across DB blips.
            _log.error("alerts.tick_failed", error=str(e))
        # Use Event.wait so SIGTERM unblocks immediately instead of sleeping full interval.
        stop.wait(interval_seconds)
    _log.info("alerts.loop_stop")
