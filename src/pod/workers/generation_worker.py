"""Generic generation worker — parametrized by model + session factory.

One worker process drives one account against one image-generation surface
(Nano Banana or ChatGPT Image). The lifecycle mirrors `gem_worker.run_worker`
exactly: signal handlers → heartbeat thread → claim → process → complete →
mark_dead in finally. See CLAUDE.md Phase 7 gotchas about
complete-before-claim and the heartbeat-overwrite hazard.

Both Phase 8 model workers (Task 8.5) share this loop by passing different
`session_factory`/`auth_exception`/`job_type` arguments — keeps the
browser-flow-specific bits isolated in `pod.browser.{nano_banana,chatgpt}`.
"""

from __future__ import annotations

import json
import signal
import threading
import time
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any, Callable, Protocol

from typing import cast

from uuid_extensions import uuid7

from pod.browser.supervisor import consult as supervisor_consult
from pod.queue.job import JobType
from pod.config import settings
from pod.db.engine import session_scope
from pod.db.models import Design, Prompt
from pod.logging import configure_logging, get_logger
from pod.notify.ntfy import notify
from pod.queue.enqueue import enqueue_classify
from pod.queue.orchestrator import (
    claim_next,
    complete,
    fail,
    heartbeat,
    mark_dead,
    skip,
)

_log = get_logger(__name__)

EMPTY_POLL_SECONDS = 15
HEARTBEAT_MAX_INTERVAL = 60


class GenerationSession(Protocol):
    def submit_prompt(self, prompt_text: str) -> Path: ...


SessionFactory = Callable[[str], AbstractContextManager[GenerationSession]]


class _TerminalJobError(Exception):
    """Raised by _process_job when the job should be marked terminal-failed
    without retry (e.g. payload references a missing Prompt row)."""


class _HeartbeatThread(threading.Thread):
    """Background heartbeat ticker — duplicated from gem_worker to avoid a
    premature shared-base refactor (see CLAUDE.md: DRY when a 3rd worker
    emerges)."""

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


def _compute_phash(path: Path) -> str | None:
    """Compute pHash if imagehash is importable. Returns None on import or
    runtime failure — pHash is best-effort metadata, not required for
    pipeline correctness."""
    try:
        import imagehash
        from PIL import Image
    except ImportError:
        return None
    try:
        with Image.open(path) as im:
            return str(imagehash.phash(im))
    except Exception as e:  # noqa: BLE001
        _log.warning("worker.generation.phash_failed", path=str(path), error=str(e))
        return None


def _process_job(
    session: GenerationSession,
    *,
    worker_id: str,
    account: str,
    model: str,
    payload: dict[str, Any],
) -> str:
    """Run one generation job. Returns the new design_id. Raises on failure.

    Terminal data errors (missing Prompt) raise `_TerminalJobError`; all
    other exceptions propagate from the underlying session for the worker
    loop to route through retry/supervisor.
    """
    prompt_id = payload["prompt_id"]

    with session_scope() as db:
        prompt = db.get(Prompt, prompt_id)
        if prompt is None:
            raise _TerminalJobError(f"prompt not found: {prompt_id}")
        prompt_text = prompt.prompt_text

    tmp_path = session.submit_prompt(prompt_text)

    design_id: str = cast(str, uuid7().hex)
    designs_dir = settings.data_dir / "designs"
    designs_dir.mkdir(parents=True, exist_ok=True)
    final_abs = designs_dir / f"{design_id}.png"
    tmp_path.rename(final_abs)

    image_rel = f"designs/{design_id}.png"
    image_hash = _compute_phash(final_abs)

    with session_scope() as db:
        db.add(
            Design(
                id=design_id,
                prompt_id=prompt_id,
                model=model,
                account=account,
                image_path=image_rel,
                image_hash=image_hash,
                status="pending_review",
            )
        )

    # Enqueue downstream quality classification AFTER the Design row commits so
    # the classifier can see it. Best-effort: the row is durably saved, and the
    # operator can manually re-enqueue via `pod queue` if this side-effect drops.
    try:
        enqueue_classify(design_id)
    except Exception as e:  # noqa: BLE001 — see rationale above
        _log.warning(
            "worker.generation.enqueue_classify_failed",
            design_id=design_id, error=str(e),
        )

    _log.info(
        "worker.generation.done",
        worker_id=worker_id,
        prompt_id=prompt_id,
        design_id=design_id,
        model=model,
    )
    return design_id


def run_generation_worker(
    *,
    account: str,
    model: str,
    job_type: str,
    session_factory: SessionFactory,
    auth_exception: type[BaseException],
    stop_event: threading.Event | None = None,
) -> None:
    """Entrypoint for one generation worker process."""
    configure_logging()
    worker_id = f"{model}-{account}"
    stop = stop_event or threading.Event()

    def _stop_signal(_sig: int, _frame: Any) -> None:
        _log.info("worker.signal.stop", worker_id=worker_id)
        stop.set()

    signal.signal(signal.SIGINT, _stop_signal)
    signal.signal(signal.SIGTERM, _stop_signal)

    hb = _HeartbeatThread(worker_id)
    hb.start()
    _log.info("worker.start", worker_id=worker_id, account=account, model=model)

    try:
        with session_factory(account) as session:
            while not stop.is_set():
                heartbeat(worker_id, status="idle", job_id=None)
                job = claim_next(job_type=cast(JobType, job_type),
                                 worker_id=worker_id, account=account)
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
                    _process_job(
                        session,
                        worker_id=worker_id,
                        account=account,
                        model=model,
                        payload=payload,
                    )
                except _TerminalJobError as e:
                    _log.error("worker.job.terminal", worker_id=worker_id,
                               job_id=job.id, error=str(e))
                    fail(job.id, worker_id=worker_id, error=str(e), terminal=True)
                    continue
                except auth_exception as e:
                    _log.error("worker.auth_needed", worker_id=worker_id, error=str(e))
                    notify("pod-pipeline: auth required",
                           f"worker={worker_id} needs re-login. error={e}",
                           tags=["warning"])
                    fail(job.id, worker_id=worker_id,
                         error=f"auth_required: {e}", terminal=False)
                    stop.set()
                    break
                except (TimeoutError, FileNotFoundError) as e:
                    _log.warning("worker.job.failed", worker_id=worker_id,
                                 job_id=job.id, error=str(e))
                    _route_failure(job, worker_id=worker_id, error=str(e), stop=stop)
                    continue
                except Exception as e:  # noqa: BLE001
                    _log.error("worker.job.exception", worker_id=worker_id,
                               job_id=job.id, error=str(e))
                    _route_failure(job, worker_id=worker_id, error=str(e), stop=stop)
                    continue

                complete(job.id, worker_id=worker_id)
                if stop.is_set():
                    break
                _safe_pause(stop)
    finally:
        hb.stop()
        mark_dead(worker_id)
        _log.info("worker.stop", worker_id=worker_id)


def _route_failure(job: Any, *, worker_id: str, error: str, stop: threading.Event) -> None:
    """Apply the supervisor-escalation policy: at attempt>=2, consult; otherwise
    plain fail-with-retry. Mirrors gem_worker's branches."""
    if job.attempts >= 2:
        decision = supervisor_consult(
            worker_id=worker_id,
            job_type=job.job_type,
            attempts=job.attempts,
            last_error=error,
            screenshot_path=None,  # session already screenshotted internally
            html_excerpt="",
        )
        if decision.decision == "skip":
            skip(job.id, worker_id=worker_id, reason=decision.reason)
            return
        if decision.decision == "needs_human":
            fail(job.id, worker_id=worker_id,
                 error=f"supervisor:needs_human: {decision.reason}",
                 terminal=True)
            notify("pod-pipeline: needs human",
                   f"worker={worker_id} job={job.id} reason={decision.reason}",
                   tags=["warning"])
            stop.set()
            return
    fail(job.id, worker_id=worker_id, error=error)


def _safe_pause(stop_event: threading.Event) -> None:
    """Human-pause but wake up promptly on shutdown. Mirrors gem_worker."""
    target: float = float(settings.human_delay_min_seconds)
    elapsed: float = 0.0
    while elapsed < target and not stop_event.is_set():
        chunk = min(2.0, target - elapsed)
        if stop_event.wait(chunk):
            return
        elapsed += chunk
    if not stop_event.is_set():
        time.sleep(0)  # placeholder — real human_pause jitter lives in the model module
