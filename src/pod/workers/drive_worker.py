"""Drive-upload worker — claims `drive_upload` jobs, pushes the design's
PNG to Google Drive, and records `Design.drive_file_id`.

After each successful upload we check whether the design's theme still has
any pending/in-progress generation/classify/upload jobs; if not, we fire a
"theme ready" ntfy so the operator knows the batch is done.

Lifecycle (heartbeat thread / signals / mark_dead) mirrors
`classifier_worker` — no browser, no per-account profile.
"""

from __future__ import annotations

import json
import re
import signal
import threading
import time
from pathlib import Path
from typing import Any

from sqlalchemy import func, select

from pod.config import settings
from pod.db.engine import session_scope
from pod.db.models import Design, Job, Prompt, Theme
from pod.drive.client import DriveClient
from pod.logging import configure_logging, get_logger
from pod.notify.ntfy import notify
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

_SLUG_RE = re.compile(r"[^a-z0-9]+")


class _TerminalJobError(Exception):
    """Job cannot succeed — missing Design, missing image, or 4xx Drive error."""


class _AuthError(Exception):
    """401/403 from Drive — terminal + ntfy auth alert."""


class _HeartbeatThread(threading.Thread):
    """Duplicated from classifier_worker — shared base deferred (see CLAUDE.md)."""

    def __init__(self, worker_id: str) -> None:
        super().__init__(daemon=True, name=f"hb-{worker_id}")
        self.worker_id = worker_id
        self._stop = threading.Event()

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                heartbeat(self.worker_id, status="working")
            except Exception as e:  # noqa: BLE001
                _log.warning("worker.heartbeat.failed", error=str(e))
            self._stop.wait(HEARTBEAT_MAX_INTERVAL)

    def stop(self) -> None:
        self._stop.set()


def _slugify(name: str) -> str:
    s = _SLUG_RE.sub("-", name.lower()).strip("-")
    return s or "untitled"


def _theme_has_pending_work(session: Any, theme_id: str) -> bool:
    """Best-effort scan of jobs whose idempotency_key references this theme's
    prompts or designs. Uses keys (not JSON parsing) since shapes are fixed."""
    prompt_ids = list(
        session.scalars(select(Prompt.id).where(Prompt.theme_id == theme_id))
    )
    if not prompt_ids:
        return False
    design_ids = list(
        session.scalars(
            select(Design.id)
            .join(Prompt, Prompt.id == Design.prompt_id)
            .where(Prompt.theme_id == theme_id)
        )
    )
    keys: list[str] = []
    for p in prompt_ids:
        keys.append(f"generate:{p}:nano_banana")
        keys.append(f"generate:{p}:chatgpt_image_2")
    for d in design_ids:
        keys.append(f"classify:{d}")
        keys.append(f"drive_upload:{d}")
    if not keys:
        return False
    n = session.scalar(
        select(func.count()).select_from(Job).where(
            Job.idempotency_key.in_(keys),
            Job.status.in_(("pending", "in_progress")),
        )
    ) or 0
    return int(n) > 0


def _maybe_notify_theme_done(theme_id: str, theme_name: str) -> None:
    try:
        with session_scope() as db:
            if _theme_has_pending_work(db, theme_id):
                return
        notify(
            "pod-pipeline: theme ready",
            f"{theme_name} — all designs uploaded.",
            tags=["white_check_mark"],
        )
    except Exception as e:  # noqa: BLE001 — notify is best-effort
        _log.warning("worker.drive.notify_failed", error=str(e))


def _classify_http_error(exc: BaseException) -> tuple[str, int | None]:
    """Return ("auth" | "terminal" | "retry", status_code) for an HttpError.
    Falls back to "retry" if the import or attribute access fails."""
    try:
        from googleapiclient.errors import HttpError  # local import
    except Exception:  # noqa: BLE001
        return ("retry", None)
    if not isinstance(exc, HttpError):
        return ("retry", None)
    status = int(getattr(exc.resp, "status", 0) or 0)
    if status in (401, 403):
        return ("auth", status)
    if 500 <= status < 600:
        return ("retry", status)
    if 400 <= status < 500:
        return ("terminal", status)
    return ("retry", status)


def _process_job(payload: dict[str, Any], drive_client: DriveClient,
                 *, worker_id: str) -> None:
    design_id = payload["design_id"]

    with session_scope() as db:
        design = db.get(Design, design_id)
        if design is None:
            raise _TerminalJobError(f"design not found: {design_id}")
        prompt = db.get(Prompt, design.prompt_id)
        if prompt is None:
            raise _TerminalJobError(f"prompt not found: {design.prompt_id}")
        theme: Theme | None = None
        theme_name: str
        if prompt.theme_id:
            theme = db.get(Theme, prompt.theme_id)
        if theme is not None:
            theme_name = theme.name or f"cluster-{theme.cluster_label}"
            theme_id = theme.id
        else:
            theme_name = "orphan"
            theme_id = ""
        image_rel = design.image_path
        model = design.model

    if not image_rel:
        raise _TerminalJobError(f"design has no image_path: {design_id}")
    local_abs: Path = settings.data_dir / image_rel
    if not local_abs.exists():
        raise _TerminalJobError(f"design image missing: {local_abs}")

    folder_path = f"POD_Designs/{_slugify(theme_name)}/{design_id}"
    folder_id = drive_client.ensure_folder(folder_path)
    file_id = drive_client.upload(local_abs, folder_id, f"{model}.png")

    with session_scope() as db:
        design = db.get(Design, design_id)
        if design is None:
            raise _TerminalJobError(f"design vanished mid-upload: {design_id}")
        design.drive_file_id = file_id

    _log.info(
        "worker.drive.done",
        worker_id=worker_id, design_id=design_id,
        file_id=file_id, folder=folder_path,
    )

    if theme_id:
        _maybe_notify_theme_done(theme_id, theme_name)


def run_drive_worker(
    *,
    worker_id: str = "drive-1",
    stop_event: threading.Event | None = None,
) -> None:
    """Entrypoint for the drive-upload worker process."""
    configure_logging()
    stop = stop_event or threading.Event()

    if settings.google_drive_parent_folder_id is None:
        _log.error(
            "worker.drive.misconfigured",
            reason="GOOGLE_DRIVE_PARENT_FOLDER_ID is not set",
        )
        return

    def _stop_signal(_sig: int, _frame: Any) -> None:
        _log.info("worker.signal.stop", worker_id=worker_id)
        stop.set()

    signal.signal(signal.SIGINT, _stop_signal)
    signal.signal(signal.SIGTERM, _stop_signal)

    # One client per process — the underlying discovery service + creds are
    # expensive to build; cache lives for the worker lifetime.
    drive_client = DriveClient(
        credentials_path=settings.google_drive_credentials_path,
        parent_folder_id=settings.google_drive_parent_folder_id,
    )

    hb = _HeartbeatThread(worker_id)
    hb.start()
    _log.info("worker.start", worker_id=worker_id, kind="drive")

    try:
        while not stop.is_set():
            heartbeat(worker_id, status="idle", job_id=None)
            job = claim_next(
                job_type="drive_upload",
                worker_id=worker_id,
                account=worker_id,
            )
            if not job:
                if stop.wait(EMPTY_POLL_SECONDS):
                    break
                continue

            _log.info("worker.job.claim", worker_id=worker_id,
                      job_id=job.id, attempt=job.attempts)
            try:
                payload = json.loads(job.payload_json)
                _process_job(payload, drive_client, worker_id=worker_id)
            except _TerminalJobError as e:
                _log.error("worker.job.terminal", worker_id=worker_id,
                           job_id=job.id, error=str(e))
                fail(job.id, worker_id=worker_id, error=str(e), terminal=True)
                continue
            except Exception as e:  # noqa: BLE001
                kind, status = _classify_http_error(e)
                err = f"{type(e).__name__}: {e}"
                if kind == "auth":
                    _log.error("worker.drive.auth", worker_id=worker_id,
                               job_id=job.id, status=status)
                    try:
                        notify(
                            "pod-pipeline: drive auth",
                            f"Drive {status} on job {job.id} — reauth needed.",
                            tags=["lock"],
                        )
                    except Exception as ne:  # noqa: BLE001
                        _log.warning("worker.drive.notify_failed", error=str(ne))
                    fail(job.id, worker_id=worker_id, error=err, terminal=True)
                    continue
                if kind == "terminal":
                    _log.error("worker.drive.http_4xx", worker_id=worker_id,
                               job_id=job.id, status=status)
                    fail(job.id, worker_id=worker_id, error=err, terminal=True)
                    continue
                # retry — 5xx or unknown
                _log.warning("worker.job.exception", worker_id=worker_id,
                             job_id=job.id, status=status, error=err)
                fail(job.id, worker_id=worker_id, error=err)
                continue

            complete(job.id, worker_id=worker_id)
            if stop.is_set():
                break
            time.sleep(0)
    finally:
        hb.stop()
        mark_dead(worker_id)
        _log.info("worker.stop", worker_id=worker_id)


__all__ = ["run_drive_worker", "_process_job", "_slugify",
           "_theme_has_pending_work", "_TerminalJobError"]
