"""Spawn worker processes via `multiprocessing`. Clean SIGINT propagation.

Workers are long-running with their own browser state, so we use plain
`multiprocessing.Process` (spawn context — Phase 7 gotcha: fork breaks
pyobjc/Cocoa on macOS). The parent process forwards SIGINT/SIGTERM to
children and joins.

A `WorkerSpec` describes one child: its kind (`gem` | `nano_banana` |
`chatgpt_image_2`), account name, and the top-level target function the
spawned interpreter will import + invoke. Targets are module-level so they
remain picklable across `spawn`.
"""

from __future__ import annotations

import multiprocessing as mp
import os
import signal
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from pod.config import settings
from pod.logging import configure_logging, get_logger
from pod.workers.classifier_worker import run_classifier_worker
from pod.workers.drive_worker import run_drive_worker
from pod.workers.gem_worker import run_worker
from pod.workers.generation_worker import run_generation_worker

_log = get_logger(__name__)


@dataclass(frozen=True)
class WorkerSpec:
    kind: str
    account: str
    target: Callable[[str], None]


def _gem_entry(account: str) -> None:
    configure_logging()
    try:
        run_worker(account)
    except KeyboardInterrupt:
        pass
    except Exception as e:  # noqa: BLE001
        _log.error("worker.crash", kind="gem", account=account, error=str(e))
        sys.exit(1)


def _nano_banana_entry(account: str) -> None:
    # Imported inside to keep `runner` import cheap when the browser extra
    # isn't installed (tests, CI base env). The spawned child has its own
    # interpreter; cost amortises across the worker lifetime.
    from pod.browser.nano_banana import NanoBananaAuthRequired, NanoBananaSession

    configure_logging()
    profile_root = settings.browser_profile_dir

    def factory(acct: str) -> NanoBananaSession:
        return NanoBananaSession(acct, profile_root / acct)

    try:
        run_generation_worker(
            account=account,
            model="nano_banana",
            job_type="generate_nano_banana",
            session_factory=factory,
            auth_exception=NanoBananaAuthRequired,
        )
    except KeyboardInterrupt:
        pass
    except Exception as e:  # noqa: BLE001
        _log.error("worker.crash", kind="nano_banana", account=account, error=str(e))
        sys.exit(1)


def _chatgpt_entry(account: str) -> None:
    from pod.browser.chatgpt_image import ChatGPTAuthRequired, ChatGPTImageSession

    configure_logging()
    profile_root = settings.browser_profile_dir

    def factory(acct: str) -> ChatGPTImageSession:
        return ChatGPTImageSession(acct, profile_root / acct)

    try:
        run_generation_worker(
            account=account,
            model="chatgpt_image_2",
            job_type="generate_chatgpt",
            session_factory=factory,
            auth_exception=ChatGPTAuthRequired,
        )
    except KeyboardInterrupt:
        pass
    except Exception as e:  # noqa: BLE001
        _log.error("worker.crash", kind="chatgpt_image_2", account=account, error=str(e))
        sys.exit(1)


def _classifier_entry(account: str) -> None:
    # `account` is the worker_id placeholder ("classifier-1") — the classifier
    # has no per-account browser state, but WorkerSpec is account-shaped.
    configure_logging()
    try:
        run_classifier_worker(worker_id=account)
    except KeyboardInterrupt:
        pass
    except Exception as e:  # noqa: BLE001
        _log.error("worker.crash", kind="classifier", account=account, error=str(e))
        sys.exit(1)


def _drive_entry(account: str) -> None:
    # `account` is the worker_id placeholder ("drive-1") — Drive has no
    # per-account browser state but WorkerSpec is account-shaped.
    configure_logging()
    try:
        run_drive_worker(worker_id=account)
    except KeyboardInterrupt:
        pass
    except Exception as e:  # noqa: BLE001
        _log.error("worker.crash", kind="drive", account=account, error=str(e))
        sys.exit(1)


_KIND_TARGETS: dict[str, Callable[[str], None]] = {
    "gem": _gem_entry,
    "nano_banana": _nano_banana_entry,
    "chatgpt_image_2": _chatgpt_entry,
    "classifier": _classifier_entry,
    "drive": _drive_entry,
}


def build_specs_from_settings() -> list[WorkerSpec]:
    """Materialize WorkerSpec list from the three account settings."""
    specs: list[WorkerSpec] = []
    for account in settings.gemini_accounts:
        specs.append(WorkerSpec(kind="gem", account=account, target=_gem_entry))
    for account in settings.nano_banana_accounts:
        specs.append(
            WorkerSpec(kind="nano_banana", account=account, target=_nano_banana_entry)
        )
    for account in settings.chatgpt_accounts:
        specs.append(
            WorkerSpec(kind="chatgpt_image_2", account=account, target=_chatgpt_entry)
        )
    # One classifier per pool — solo-operator volume doesn't justify multiple.
    specs.append(
        WorkerSpec(kind="classifier", account="classifier-1", target=_classifier_entry)
    )
    # Single drive worker — uploads are I/O-bound and Drive itself rate-limits.
    specs.append(
        WorkerSpec(kind="drive", account="drive-1", target=_drive_entry)
    )
    return specs


def run_pool(specs: Sequence[WorkerSpec]) -> int:
    """Spawn one process per spec and wait. Returns 0 on clean exit."""
    if not specs:
        _log.warning("workers.pool.no_specs")
        return 0

    ctx = mp.get_context("spawn")  # Phase 7 gotcha — fork breaks Playwright on macOS
    procs: list[Any] = []
    for spec in specs:
        name = f"worker-{spec.kind}-{spec.account}"
        p = ctx.Process(target=spec.target, args=(spec.account,), name=name)
        p.start()
        procs.append(p)
        _log.info("workers.pool.spawned", kind=spec.kind, account=spec.account, pid=p.pid)

    shutting_down = {"flag": False}

    def _on_signal(sig: int, _frame: Any) -> None:
        if shutting_down["flag"]:
            return
        shutting_down["flag"] = True
        _log.info("workers.pool.signal", signal=sig)
        for p in procs:
            if p.is_alive():
                try:
                    os.kill(p.pid, signal.SIGTERM)
                except (ProcessLookupError, OSError):
                    pass

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    try:
        while any(p.is_alive() for p in procs):
            time.sleep(0.5)
    finally:
        for p in procs:
            p.join(timeout=10)
            if p.is_alive():
                _log.warning("workers.pool.force_kill", name=p.name, pid=p.pid)
                try:
                    p.kill()
                except Exception:  # noqa: BLE001
                    pass

    exit_codes = [p.exitcode for p in procs]
    _log.info("workers.pool.done", exit_codes=exit_codes)
    return 0 if all(c == 0 for c in exit_codes) else 1
