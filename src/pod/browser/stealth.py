"""Shared rebrowser-playwright launch helper.

One persistent context per account. Headed by default (per spec — Google
detects headless aggressively). Profile dirs live under
`settings.browser_profile_dir/{account}`, so login state survives.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from pod.config import settings
from pod.logging import get_logger

_log = get_logger(__name__)


def profile_dir_for(account: str) -> Path:
    d = settings.browser_profile_dir / account
    d.mkdir(parents=True, exist_ok=True)
    return d


@contextmanager
def launch(account: str) -> Iterator[Any]:
    """Yield a Playwright BrowserContext for `account`. Closes on exit.

    Imports rebrowser-playwright lazily so non-browser commands work without
    the extra installed.
    """
    try:
        from rebrowser_playwright.sync_api import sync_playwright
    except ImportError as e:
        raise RuntimeError(
            "rebrowser-playwright not installed. Run `uv sync --extra browser` "
            "and then `uv run rebrowser_playwright install chromium`."
        ) from e

    profile = profile_dir_for(account)
    _log.info("browser.launch", account=account, profile=str(profile),
              headless=settings.browser_headless)
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir=str(profile),
            headless=settings.browser_headless,
            viewport={"width": 1400, "height": 900},
            locale="en-US",
        )
        try:
            yield ctx
        finally:
            ctx.close()
