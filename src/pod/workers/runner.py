"""Spawn N worker processes via `multiprocessing`. Clean SIGINT propagation.

We use plain `multiprocessing.Process` rather than a pool — workers are
long-running with their own state (a persistent browser context), not
short tasks. The parent process waits for SIGINT/SIGTERM and forwards it
to children, then joins.
"""

from __future__ import annotations

import multiprocessing as mp
import os
import signal
import sys
import time
from collections.abc import Sequence
from typing import Any

from pod.logging import configure_logging, get_logger
from pod.workers.gem_worker import run_worker

_log = get_logger(__name__)


def _child_entry(account: str) -> None:
    """Target function for each child process."""
    # Each child needs its own logging setup (configure_logging is idempotent
    # but uses module-level state we don't share across forks anyway).
    configure_logging()
    try:
        run_worker(account)
    except KeyboardInterrupt:
        pass
    except Exception as e:  # noqa: BLE001
        _log.error("worker.crash", account=account, error=str(e))
        sys.exit(1)


def run_pool(accounts: Sequence[str]) -> int:
    """Spawn one process per account and wait. Returns 0 on clean exit."""
    if not accounts:
        _log.warning("workers.pool.no_accounts")
        return 0

    ctx = mp.get_context("spawn")  # spawn is safer with Playwright than fork
    procs: list[Any] = []
    for account in accounts:
        p = ctx.Process(target=_child_entry, args=(account,), name=f"worker-{account}")
        p.start()
        procs.append(p)
        _log.info("workers.pool.spawned", account=account, pid=p.pid)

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
        # Wait for all to exit. Poll so signals are responsive.
        while any(p.is_alive() for p in procs):
            time.sleep(0.5)
    finally:
        for p in procs:
            p.join(timeout=10)
            if p.is_alive():
                _log.warning("workers.pool.force_kill", account=p.name, pid=p.pid)
                try:
                    p.kill()
                except Exception:  # noqa: BLE001
                    pass

    exit_codes = [p.exitcode for p in procs]
    _log.info("workers.pool.done", exit_codes=exit_codes)
    return 0 if all(c == 0 for c in exit_codes) else 1
