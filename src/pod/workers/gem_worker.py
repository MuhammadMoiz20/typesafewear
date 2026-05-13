"""One Gemini account → one worker process → claim/process loop.

Responsibilities:
- Open one persistent browser context for this account.
- Loop: claim → process → complete/fail → heartbeat → human-pause.
- On repeated failure, consult the supervisor.
- Auth-required → ntfy + exit.
- SIGINT/SIGTERM → mark heartbeat dead, close browser, exit cleanly.
"""

from __future__ import annotations

import json
import signal
import threading
import time
from pathlib import Path
from typing import Any

from pod.browser.gem_parser import GemParseError
from pod.browser.gemini_gem import (
    GemAuthRequired,
    human_pause,
    process_gem_extract,
    screenshot,
    start_new_chat,
)
from pod.browser.stealth import launch
from pod.browser.supervisor import consult as supervisor_consult
from pod.config import settings
from pod.db.engine import session_scope
from pod.logging import configure_logging, get_logger
from pod.notify.ntfy import notify
from pod.queue.orchestrator import (
    claim_next,
    complete,
    fail,
    heartbeat,
    mark_dead,
    skip,
)

_log = get_logger(__name__)

# How long to sleep between polls when the queue is empty.
EMPTY_POLL_SECONDS = 15
# Refresh heartbeat at least this often even mid-job.
HEARTBEAT_MAX_INTERVAL = 60


class _HeartbeatThread(threading.Thread):
    """Background heartbeat ticker — keeps the worker alive in the DB while
    the main thread is blocked in Playwright."""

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


def _page_html_excerpt(page: Any, max_chars: int = 6000) -> str:
    try:
        html: str = page.content()
        return html[:max_chars]
    except Exception:  # noqa: BLE001
        return ""


def _process(page: Any, *, worker_id: str, account: str, payload: dict[str, Any]) -> None:
    """Run one gem_extract job. Raises on failure."""
    product_id = payload["product_id"]
    theme_id = payload["theme_id"]
    image_rel = payload["image_path"]
    image_abs = settings.data_dir / image_rel
    if not image_abs.exists():
        raise FileNotFoundError(f"source image missing: {image_abs}")

    rows = process_gem_extract(
        page,
        product_id=product_id,
        image_abs=image_abs,
        theme_id=theme_id,
        account=account,
    )
    with session_scope() as session:
        for r in rows:
            session.add(r)
    _log.info("worker.job.done", worker_id=worker_id, product_id=product_id, prompts=len(rows))


def run_worker(account: str, *, stop_event: threading.Event | None = None) -> None:
    """Entrypoint for one worker process."""
    configure_logging()
    worker_id = f"gem-{account}"
    stop = stop_event or threading.Event()

    def _stop_signal(_sig: int, _frame: Any) -> None:
        _log.info("worker.signal.stop", worker_id=worker_id)
        stop.set()

    signal.signal(signal.SIGINT, _stop_signal)
    signal.signal(signal.SIGTERM, _stop_signal)

    hb = _HeartbeatThread(worker_id)
    hb.start()
    _log.info("worker.start", worker_id=worker_id, account=account)

    try:
        with launch(account) as ctx:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()

            while not stop.is_set():
                heartbeat(worker_id, status="idle", job_id=None)
                job = claim_next(job_type="gem_extract", worker_id=worker_id, account=account)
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
                    _process(page, worker_id=worker_id, account=account, payload=payload)
                except GemAuthRequired as e:
                    shot = screenshot(page, "auth_needed")
                    _log.error("worker.auth_needed", worker_id=worker_id, error=str(e))
                    notify("pod-pipeline: auth required",
                           f"worker={worker_id} needs re-login. screenshot={shot}",
                           tags=["warning"])
                    fail(job.id, worker_id=worker_id,
                         error=f"auth_required: {e}", terminal=False)
                    stop.set()
                    break
                except (GemParseError, TimeoutError, FileNotFoundError) as e:
                    shot = screenshot(page, f"err_{job.id[:8]}")
                    _log.warning("worker.job.failed", worker_id=worker_id,
                                 job_id=job.id, error=str(e), screenshot=str(shot))
                    if job.attempts >= 2:
                        decision = supervisor_consult(
                            worker_id=worker_id,
                            job_type=job.job_type,
                            attempts=job.attempts,
                            last_error=str(e),
                            screenshot_path=shot,
                            html_excerpt=_page_html_excerpt(page),
                        )
                        if decision.decision == "skip":
                            skip(job.id, worker_id=worker_id, reason=decision.reason)
                        elif decision.decision == "needs_human":
                            fail(job.id, worker_id=worker_id,
                                 error=f"supervisor:needs_human: {decision.reason}",
                                 terminal=True)
                            notify("pod-pipeline: needs human",
                                   f"worker={worker_id} job={job.id} reason={decision.reason}",
                                   tags=["warning"])
                            stop.set()
                            break
                        else:  # retry
                            fail(job.id, worker_id=worker_id, error=str(e))
                    else:
                        fail(job.id, worker_id=worker_id, error=str(e))
                    _safe_new_chat(page)
                    continue
                except Exception as e:  # noqa: BLE001
                    shot = screenshot(page, f"exc_{job.id[:8]}")
                    _log.error("worker.job.exception", worker_id=worker_id,
                               job_id=job.id, error=str(e), screenshot=str(shot))
                    fail(job.id, worker_id=worker_id, error=str(e))
                    _safe_new_chat(page)
                    continue

                complete(job.id, worker_id=worker_id)
                _safe_new_chat(page)
                if stop.is_set():
                    break
                _safe_pause(stop)
    finally:
        hb.stop()
        mark_dead(worker_id)
        _log.info("worker.stop", worker_id=worker_id)


def _safe_new_chat(page: Any) -> None:
    try:
        start_new_chat(page)
    except Exception:  # noqa: BLE001
        pass


def _safe_pause(stop_event: threading.Event) -> None:
    """Human-pause but wake up promptly on shutdown."""
    end = time.monotonic() + 0  # placeholder — actual sleep in human_pause()
    del end
    # human_pause uses random.uniform — sleep in chunks so SIGINT lands fast.
    target: float = float(settings.human_delay_min_seconds)
    elapsed: float = 0.0
    while elapsed < target and not stop_event.is_set():
        chunk = min(2.0, target - elapsed)
        if stop_event.wait(chunk):
            return
        elapsed += chunk
    # If we got the full minimum, do the (optionally longer) jittered pause.
    if not stop_event.is_set():
        human_pause()
