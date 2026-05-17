"""Drive Gemini's image-generation surface (Nano Banana) via headed browser.

Phase 8 sibling to `gemini_gem.py`. Where the Gem flow uploads an image and
parses a 4-variation text response, this flow submits a text prompt and saves
the resulting generated image.

The task spec requires a class with `__enter__` / `__exit__` so the worker
loop (Task 8.3) can hold a single persistent context across many prompts. The
underlying persistent-context machinery is borrowed from `pod.browser.stealth`
but launched inline here because the caller passes an explicit `user_data_dir`
(spec: one dir per account, but workers may want to override for tests).

Selectors are intentionally role-based (CLAUDE.md rule #9). They are *initial
guesses* — the actual gemini.google.com DOM will need verification on first
live run, same situation as the Phase 5 Gem flow. The brittle spots are
flagged with WHY comments below.
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from types import TracebackType
from typing import Any

from uuid_extensions import uuid7

from pod.config import settings
from pod.logging import get_logger

_log = get_logger(__name__)

# How long to wait for the generated image element to render in the chat.
# Nano Banana commonly takes 20-60s; 180s leaves headroom for slow runs.
IMAGE_GEN_TIMEOUT_S = 180

# How long to wait for the prompt composer to attach.
COMPOSER_TIMEOUT_MS = 15_000


class NanoBananaAuthRequired(RuntimeError):
    """Raised when the page redirected to a Google login flow mid-submit."""


def _tmp_image_path() -> Path:
    """Build a unique temp path under data/designs/tmp/.

    The worker (Task 8.3) will move this to its final design_id-keyed location
    after the row is inserted. We use uuid7 so concurrent workers never collide
    and the names sort by time for debugging.
    """
    d = settings.data_dir / "designs" / "tmp"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{uuid7()}.png"


def _screenshot(page: Any, worker: str, label: str) -> Path:
    """Best-effort screenshot per CLAUDE.md rule #10. Never raises."""
    ts = time.strftime("%Y%m%dT%H%M%S")
    d = settings.data_dir / "debug" / "screenshots"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{ts}_{worker}_{label}.png"
    try:
        page.screenshot(path=str(p), full_page=True)
    except Exception:  # noqa: BLE001 — never let a failed screenshot mask the real error
        pass
    return p


def _check_login(page: Any) -> None:
    url = page.url
    if "accounts.google.com" in url or "ServiceLogin" in url:
        raise NanoBananaAuthRequired(f"redirected to {url}")


class NanoBananaSession:
    """Persistent headed Gemini session for image generation.

    Usage:
        with NanoBananaSession("nano_banana_1", profile_dir) as s:
            for prompt in prompts:
                tmp_png = s.submit_prompt(prompt)
                # caller moves tmp_png to its final design path
    """

    def __init__(self, account: str, user_data_dir: Path) -> None:
        self.account = account
        self.user_data_dir = user_data_dir
        self._pw: Any = None
        self._ctx: Any = None
        self._page: Any = None

    def __enter__(self) -> NanoBananaSession:
        try:
            from rebrowser_playwright.sync_api import sync_playwright
        except ImportError as e:
            raise RuntimeError(
                "rebrowser-playwright not installed. Run `uv sync --extra browser` "
                "and then `uv run rebrowser_playwright install chromium`."
            ) from e

        self.user_data_dir.mkdir(parents=True, exist_ok=True)
        _log.info("nano_banana.launch", account=self.account,
                  profile=str(self.user_data_dir), headless=settings.browser_headless)
        self._pw = sync_playwright().start()
        self._ctx = self._pw.chromium.launch_persistent_context(
            user_data_dir=str(self.user_data_dir),
            headless=settings.browser_headless,
            viewport={"width": 1400, "height": 900},
            locale="en-US",
        )
        self._page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        try:
            if self._ctx is not None:
                self._ctx.close()
        finally:
            if self._pw is not None:
                self._pw.stop()
            self._ctx = None
            self._pw = None
            self._page = None

    def submit_prompt(self, prompt_text: str) -> Path:
        """Submit `prompt_text` to Nano Banana; return path to saved PNG.

        On any exception, screenshot first per CLAUDE.md rule #10, then re-raise.
        The job machinery (Task 8.3 worker + Phase 7 queue) handles retries.
        """
        page = self._page
        if page is None:
            raise RuntimeError("NanoBananaSession not entered")

        try:
            return self._do_submit(page, prompt_text)
        except NanoBananaAuthRequired:
            _screenshot(page, self.account, "auth_needed")
            raise
        except Exception:
            _screenshot(page, self.account, "submit_failed")
            raise

    def _do_submit(self, page: Any, prompt_text: str) -> Path:
        _check_login(page)

        gem_url = settings.gemini_gem_url
        # Only navigate if we're not already on a Gemini page — keeps the
        # context warm across many prompts in the same session.
        if gem_url and "gemini.google.com" not in page.url:
            page.goto(gem_url, wait_until="domcontentloaded", timeout=60_000)
            _check_login(page)

        # WHY: Gemini's composer is a contenteditable with role="textbox".
        # There can be multiple textboxes on the page (e.g. a search bar in
        # the side panel); `.last` consistently matches the chat composer in
        # the Gem flow today. Operator should verify on first live run.
        composer = page.get_by_role("textbox").last
        composer.wait_for(state="visible", timeout=COMPOSER_TIMEOUT_MS)
        composer.click(timeout=COMPOSER_TIMEOUT_MS)
        composer.type(prompt_text, delay=20)

        # Enter submits — more robust than chasing a localized send-button name.
        page.keyboard.press("Enter")
        _log.info("nano_banana.prompt.sent", account=self.account,
                  chars=len(prompt_text))

        # WHY: the generated image renders inside the chat thread as an <img>
        # whose accessible name (derived from alt) describes the prompt or
        # contains "Generated image". We use the role-based API with a
        # case-insensitive regex on the name and take the LAST match — the
        # newest response. If Gemini changes the alt text this will need
        # refinement; that's expected.
        image = page.get_by_role("img", name=re.compile("enerated", re.I)).last
        image.wait_for(state="visible", timeout=IMAGE_GEN_TIMEOUT_S * 1000)

        # Brief settle pause — the <img> can appear before the bitmap finishes
        # decoding, which would produce a partial screenshot.
        time.sleep(1.5)

        out_path = _tmp_image_path()
        # `locator.screenshot` captures the rendered pixels of just that element;
        # robust to whether the src is a blob:, data:, or http: URL.
        image.screenshot(path=str(out_path))
        _log.info("nano_banana.image.saved", account=self.account,
                  path=str(out_path))
        return out_path
