"""Quality-classifier worker — claims `classify_quality` jobs and writes
`Design.quality_score` / `quality_notes`.

No browser, no per-account profile — one foreground process is enough for
solo-operator volume. Lifecycle mirrors `gem_worker`/`generation_worker`
(heartbeat thread, SIGINT/SIGTERM, mark_dead in finally) minus the
browser-context cost.
"""

from __future__ import annotations

import json
import signal
import threading
import time
from typing import Any

from pod.config import settings
from pod.db.engine import session_scope
from pod.db.models import Design, Prompt
from pod.logging import configure_logging, get_logger
from pod.quality.classifier import classify
from pod.queue.orchestrator import (
    claim_next,
    complete,
    fail,
    heartbeat,
    mark_dead,
)

_log = get_logger(__name__)

EMPTY_POLL_SECONDS = 15
HEARTBEAT_MAX_INTERVAL = 60


class _TerminalJobError(Exception):
    """Job cannot succeed — missing Design or missing image file. No retry."""


class _HeartbeatThread(threading.Thread):
    """Duplicated from gem/generation worker — see CLAUDE.md note about
    deferring the shared-base refactor until churn settles."""

    def __init__(self, worker_id: str) -> None:
        super().__init__(daemon=True, name=f"hb-{worker_id}")
        self.worker_id = worker_id
        self._stop = threading.Event()

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                heartbeat(self.worker_id, status="working")
            except Exception as e:  # noqa: BLE001 — heartbeat is best-effort
                _log.warning("worker.heartbeat.failed", error=str(e))
            self._stop.wait(HEARTBEAT_MAX_INTERVAL)

    def stop(self) -> None:
        self._stop.set()


def _process_job(payload: dict[str, Any], *, worker_id: str) -> None:
    """Run one classify_quality job. classify() never raises (9.1 contract),
    so the only error paths are missing rows / files which are terminal."""
    design_id = payload["design_id"]

    with session_scope() as db:
        design = db.get(Design, design_id)
        if design is None:
            raise _TerminalJobError(f"design not found: {design_id}")
        prompt = db.get(Prompt, design.prompt_id)
        if prompt is None:
            raise _TerminalJobError(f"prompt not found: {design.prompt_id}")
        image_rel = design.image_path
        prompt_text = prompt.prompt_text

    if not image_rel:
        raise _TerminalJobError(f"design has no image_path: {design_id}")
    abs_path = settings.data_dir / image_rel
    if not abs_path.exists():
        raise _TerminalJobError(f"design image missing: {abs_path}")

    verdict = classify(abs_path, prompt_text)

    with session_scope() as db:
        design = db.get(Design, design_id)
        if design is None:
            # Race: someone deleted the row between our two transactions.
            raise _TerminalJobError(f"design vanished mid-classify: {design_id}")
        design.quality_score = verdict.score
        design.quality_notes = verdict.notes

    _log.info(
        "worker.classifier.done",
        worker_id=worker_id, design_id=design_id,
        score=verdict.score, notes=verdict.notes,
    )


def run_classifier_worker(
    *,
    worker_id: str = "classifier-1",
    stop_event: threading.Event | None = None,
) -> None:
    """Entrypoint for the classifier worker process."""
    configure_logging()
    stop = stop_event or threading.Event()

    def _stop_signal(_sig: int, _frame: Any) -> None:
        _log.info("worker.signal.stop", worker_id=worker_id)
        stop.set()

    signal.signal(signal.SIGINT, _stop_signal)
    signal.signal(signal.SIGTERM, _stop_signal)

    hb = _HeartbeatThread(worker_id)
    hb.start()
    _log.info("worker.start", worker_id=worker_id, kind="classifier")

    try:
        while not stop.is_set():
            heartbeat(worker_id, status="idle", job_id=None)
            job = claim_next(
                job_type="classify_quality",
                worker_id=worker_id,
                account=worker_id,
            )
            if not job:
                if stop.wait(EMPTY_POLL_SECONDS):
                    break
                continue

            _log.info(
                "worker.job.claim",
                worker_id=worker_id, job_id=job.id, attempt=job.attempts,
            )
            try:
                payload = json.loads(job.payload_json)
                _process_job(payload, worker_id=worker_id)
            except _TerminalJobError as e:
                _log.error("worker.job.terminal", worker_id=worker_id,
                           job_id=job.id, error=str(e))
                fail(job.id, worker_id=worker_id, error=str(e), terminal=True)
                continue
            except Exception as e:  # noqa: BLE001
                # classify() never raises, so this is genuinely unexpected
                # (DB error, disk full, etc.). Let attempts/last_error handle it.
                _log.error("worker.job.exception", worker_id=worker_id,
                           job_id=job.id, error=str(e))
                fail(job.id, worker_id=worker_id, error=str(e))
                continue

            complete(job.id, worker_id=worker_id)
            if stop.is_set():
                break
            # Classifier doesn't need human-pause jitter — no browser surface.
            time.sleep(0)
    finally:
        hb.stop()
        mark_dead(worker_id)
        _log.info("worker.stop", worker_id=worker_id)
