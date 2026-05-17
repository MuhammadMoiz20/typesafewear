"""Drive ChatGPT Image 2 (chatgpt.com web UI) via headed browser.

Phase 8 sibling to `nano_banana.py`. Operator confirmed they use the regular
chatgpt.com web UI with the "ChatGPT Image 2" model selected; this module
submits a text prompt and saves the resulting generated image.

Selectors are role-based per CLAUDE.md rule #9, and are *initial guesses*
that will need verification on first live run. Brittle spots flagged with
WHY comments below.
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

# ChatGPT Image 2 commonly takes 30-90s; 180s leaves headroom for slow runs.
IMAGE_GEN_TIMEOUT_S = 180

# Composer attach timeout — chatgpt.com sometimes hydrates slowly.
COMPOSER_TIMEOUT_MS = 15_000

# Operator confirmed they use the regular chatgpt.com web UI.
CHATGPT_URL = "https://chatgpt.com/"


class ChatGPTAuthRequired(RuntimeError):
    """Raised when the page redirected to OpenAI's login flow mid-submit."""


def _tmp_image_path() -> Path:
    """Build a unique temp path under data/designs/tmp/.

    Same contract as `nano_banana._tmp_image_path` — caller (Task 8.3 worker)
    moves to the final design_id-keyed location after the row is inserted.
    uuid7 prevents concurrent-worker collisions and sorts by time for
    debugging.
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
    # ASSUMPTION (flag for operator on first live run): OpenAI's login flow
    # redirects to auth.openai.com or a path containing `/auth/login`. If the
    # actual redirect host differs (e.g. login.openai.com), extend this check.
    url = page.url
    if "auth.openai.com" in url or "/auth/login" in url:
        raise ChatGPTAuthRequired(f"redirected to {url}")


class ChatGPTImageSession:
    """Persistent headed chatgpt.com session for ChatGPT Image 2 generation.

    Usage:
        with ChatGPTImageSession("chatgpt_1", profile_dir) as s:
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

    def __enter__(self) -> ChatGPTImageSession:
        try:
            from rebrowser_playwright.sync_api import sync_playwright
        except ImportError as e:
            raise RuntimeError(
                "rebrowser-playwright not installed. Run `uv sync --extra browser` "
                "and then `uv run rebrowser_playwright install chromium`."
            ) from e

        self.user_data_dir.mkdir(parents=True, exist_ok=True)
        _log.info("chatgpt_image.launch", account=self.account,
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
        """Submit `prompt_text` to ChatGPT Image 2; return path to saved PNG.

        On any exception, screenshot first per CLAUDE.md rule #10, then re-raise.
        The job machinery (Task 8.3 worker + Phase 7 queue) handles retries.
        """
        page = self._page
        if page is None:
            raise RuntimeError("ChatGPTImageSession not entered")

        try:
            return self._do_submit(page, prompt_text)
        except ChatGPTAuthRequired:
            _screenshot(page, self.account, "auth_needed")
            raise
        except Exception:
            _screenshot(page, self.account, "submit_failed")
            raise

    def _do_submit(self, page: Any, prompt_text: str) -> Path:
        _check_login(page)

        # Only navigate if we're not already on chatgpt.com — keeps the
        # context (and any selected model/conversation) warm across prompts.
        if "chatgpt.com" not in page.url:
            page.goto(CHATGPT_URL, wait_until="domcontentloaded", timeout=60_000)
            _check_login(page)

        # WHY: chatgpt.com's composer is a contenteditable with role="textbox".
        # Multiple textboxes can exist (sidebar search etc.); `.last` matches
        # the chat composer today. ASSUMPTION — operator to verify live.
        composer = page.get_by_role("textbox").last
        composer.wait_for(state="visible", timeout=COMPOSER_TIMEOUT_MS)
        composer.click(timeout=COMPOSER_TIMEOUT_MS)
        composer.type(prompt_text, delay=20)

        # Enter submits — more robust than chasing a localized send-button name.
        page.keyboard.press("Enter")
        _log.info("chatgpt_image.prompt.sent", account=self.account,
                  chars=len(prompt_text))

        # WHY: the generated image renders as an <img> inside the assistant
        # message. Its accessible name typically contains "generated" or
        # "image". Case-insensitive regex; `.last` grabs the newest. If the
        # alt text differs in production this will need refinement.
        # ASSUMPTION — operator to verify on first live run.
        image = page.get_by_role("img", name=re.compile("generated|image", re.I)).last
        image.wait_for(state="visible", timeout=IMAGE_GEN_TIMEOUT_S * 1000)

        # Brief settle pause — <img> can appear before bitmap decode completes,
        # producing a partial screenshot otherwise.
        time.sleep(1.5)

        out_path = _tmp_image_path()
        # `locator.screenshot` captures rendered pixels; robust to blob:/data:/
        # http: src URLs and to OpenAI's signed-URL expiry on the underlying asset.
        image.screenshot(path=str(out_path))
        _log.info("chatgpt_image.image.saved", account=self.account,
                  path=str(out_path))
        return out_path
