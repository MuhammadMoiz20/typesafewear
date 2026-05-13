"""Drive the operator's Gemini Gem: upload an image, parse the 4-variation response.

Phase 5 scope: single account, in-process loop, no job-queue rows (Phase 7
will move this to the `jobs` table with multi-account parallelism).
Idempotency is enforced at the `prompts` table: if a product already has 4
prompts, we skip it.

Failure modes:
- Login redirect (URL → accounts.google.com): mark account `auth_needed`,
  fire ntfy, exit.
- Parse failure (didn't get 4 variations): screenshot + raise; the loop
  catches per-product and moves on.
- Timeout waiting for Gem to finish: screenshot + raise.

Selectors prefer roles/labels (per spec — never CSS classes on Google
products). The actual selectors here are *initial guesses* that the
operator will likely need to refine on first live run; comments mark
which spots are most fragile.
"""

from __future__ import annotations

import random
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from uuid_extensions import uuid7

from pod.browser.gem_parser import GemParseError, parse_gem_response
from pod.browser.stealth import launch
from pod.config import settings
from pod.db.engine import session_scope
from pod.db.models import Prompt, ScrapedProduct, Theme, ThemeAssignment, utcnow
from pod.logging import get_logger
from pod.notify.ntfy import notify

_log = get_logger(__name__)

# After upload, the trigger message we send to the Gem.
TRIGGER_MESSAGE = "Generate 4 variations from this image."

# How long to wait for the Gem to finish producing the 4-variation block.
GEM_RESPONSE_TIMEOUT_S = 240


class GemAuthRequired(RuntimeError):
    """Raised when the page redirected to a Google login flow."""


@dataclass
class GemRunStats:
    seen: int = 0
    skipped_done: int = 0
    succeeded: int = 0
    failed: int = 0
    auth_needed: bool = False


def screenshot(page: Any, label: str) -> Path:
    return _screenshot(page, label)


def start_new_chat(page: Any) -> None:
    _start_new_chat(page)


def human_pause() -> None:
    _human_pause()


def _screenshot(page: Any, label: str) -> Path:
    ts = time.strftime("%Y%m%dT%H%M%S")
    d = settings.data_dir / "debug" / "screenshots"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{ts}_gem_{label}.png"
    try:
        page.screenshot(path=str(p), full_page=True)
    except Exception:  # noqa: BLE001 — best-effort
        pass
    return p


def _human_pause(min_s: float | None = None, max_s: float | None = None) -> None:
    lo = min_s if min_s is not None else settings.human_delay_min_seconds
    hi = max_s if max_s is not None else settings.human_delay_max_seconds
    time.sleep(random.uniform(lo, hi))


def _check_login(page: Any) -> None:
    url = page.url
    if "accounts.google.com" in url or "ServiceLogin" in url:
        raise GemAuthRequired(f"redirected to {url}")


def _products_to_process(limit: int | None) -> list[tuple[str, str, str]]:
    """Return (product_id, image_path, theme_id) for reps without 4 prompts yet."""
    out: list[tuple[str, str, str]] = []
    with session_scope() as session:
        # All representative assignments for *reviewed* themes.
        stmt = (
            select(
                ThemeAssignment.product_id,
                ScrapedProduct.image_path,
                ThemeAssignment.theme_id,
            )
            .join(ScrapedProduct, ScrapedProduct.id == ThemeAssignment.product_id)
            .join(Theme, Theme.id == ThemeAssignment.theme_id)
            .where(
                ThemeAssignment.is_representative.is_(True),
                Theme.reviewed.is_(True),
            )
        )
        candidates = session.execute(stmt).all()
        for product_id, image_path, theme_id in candidates:
            existing = (
                session.scalar(
                    select(func.count())
                    .select_from(Prompt)
                    .where(Prompt.source_product_id == product_id)
                )
                or 0
            )
            if existing >= 4:
                continue
            out.append((product_id, image_path, theme_id))
            if limit and len(out) >= limit:
                break
    return out


def _wait_for_response(page: Any, timeout_s: int = GEM_RESPONSE_TIMEOUT_S) -> str:
    """Poll the page text until all four variations have appeared, or timeout.

    We intentionally read the rendered page text (not innerHTML) — markdown
    rendering varies, but the literal substrings `Variation A` … `Variation D`
    always appear regardless of styling.
    """
    deadline = time.time() + timeout_s
    last_text = ""
    while time.time() < deadline:
        body = page.locator("body").inner_text(timeout=5000)
        last_text = body
        if all(f"Variation {ch}" in body for ch in "ABCD"):
            # Give the renderer a moment to finish the last paragraph.
            time.sleep(2.0)
            final: str = page.locator("body").inner_text(timeout=5000)
            return final
        time.sleep(2.0)
    raise TimeoutError(f"Gem response did not contain all 4 variations within {timeout_s}s "
                       f"(saw {sum(f'Variation {c}' in last_text for c in 'ABCD')}/4)")


def _start_new_chat(page: Any) -> None:
    """Click the Gem's 'new chat' control to clear conversation context.

    Selector is best-effort — operator may need to adjust on first run.
    Gemini exposes the new-chat button via aria-label='New chat'.
    """
    try:
        page.get_by_role("button", name="New chat").first.click(timeout=5000)
        _human_pause(1, 2)
    except Exception:  # noqa: BLE001
        _log.warning("gem.new_chat.failed", note="continuing — context may bleed")


def process_gem_extract(
    page: Any,
    *,
    product_id: str,
    image_abs: Path,
    theme_id: str,
    account: str,
) -> list[Prompt]:
    """Run one source-image → 4-prompts cycle. Returns new Prompt rows (unsaved)."""
    gem_url = settings.gemini_gem_url
    if not gem_url:
        raise RuntimeError("GEMINI_GEM_URL not set in .env")

    _log.info("gem.process.start", product_id=product_id, image=str(image_abs))
    page.goto(gem_url, wait_until="domcontentloaded", timeout=60_000)
    _check_login(page)
    _human_pause(3, 6)

    # File upload. Gemini accepts uploads via a hidden file input. We don't
    # rely on the visible "+" button — `set_input_files` on the first
    # `input[type=file]` is the most robust path.
    file_input = page.locator("input[type='file']").first
    file_input.wait_for(state="attached", timeout=10_000)
    file_input.set_input_files(str(image_abs))
    _log.info("gem.upload.done", product_id=product_id)

    # Wait for the file to register before typing — Gemini sometimes shows
    # a thumbnail/spinner; 3–6s is enough in practice.
    _human_pause(3, 6)

    # Type the trigger message in the chat composer. Selector is best-effort
    # — Gemini composer is a contenteditable with role="textbox".
    composer = page.get_by_role("textbox").last
    composer.click(timeout=10_000)
    composer.type(TRIGGER_MESSAGE, delay=40)
    _human_pause(0.5, 1.5)

    # Submit. Enter key works reliably; the send button selector is fragile.
    page.keyboard.press("Enter")

    response_text = _wait_for_response(page)
    _log.info("gem.response.received", chars=len(response_text), product_id=product_id)

    variations = parse_gem_response(response_text)
    now = utcnow()
    rows: list[Prompt] = []
    for v in variations:
        rows.append(
            Prompt(
                id=str(uuid7()),
                source_product_id=product_id,
                theme_id=theme_id,
                variation=v.variation,
                prompt_text=v.prompt_text,
                gem_account=account,
                status="pending_review",
                created_at=now,
            )
        )
    return rows


def run_gem(
    *,
    account: str = "gemini_1",
    max_products: int | None = None,
) -> GemRunStats:
    """Process representative images from reviewed themes through the Gem."""
    stats = GemRunStats()
    targets = _products_to_process(max_products)
    stats.seen = len(targets)
    if not targets:
        _log.info("gem.run.nothing_to_do")
        return stats

    data_root = settings.data_dir
    _log.info("gem.run.start", account=account, count=len(targets))

    with launch(account) as ctx:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        for product_id, image_rel, theme_id in targets:
            image_abs = data_root / image_rel
            if not image_abs.exists():
                _log.warning("gem.process.missing_image", product_id=product_id, path=str(image_abs))
                stats.failed += 1
                continue

            try:
                rows = process_gem_extract(
                    page,
                    product_id=product_id,
                    image_abs=image_abs,
                    theme_id=theme_id,
                    account=account,
                )
            except GemAuthRequired as e:
                _log.error("gem.auth_needed", error=str(e))
                shot = _screenshot(page, "auth_needed")
                notify("pod-pipeline: auth required",
                       f"account={account} needs re-login. screenshot={shot}",
                       tags=["warning"])
                stats.auth_needed = True
                return stats
            except (GemParseError, TimeoutError) as e:
                shot = _screenshot(page, f"parse_{product_id[:8]}")
                _log.error("gem.process.failed", product_id=product_id,
                           error=str(e), screenshot=str(shot))
                stats.failed += 1
                _start_new_chat(page)
                continue
            except Exception as e:  # noqa: BLE001
                shot = _screenshot(page, f"error_{product_id[:8]}")
                _log.error("gem.process.error", product_id=product_id,
                           error=str(e), screenshot=str(shot))
                stats.failed += 1
                _start_new_chat(page)
                continue

            with session_scope() as session:
                for r in rows:
                    session.add(r)
            stats.succeeded += 1
            _log.info("gem.process.done", product_id=product_id, prompts=len(rows))

            _start_new_chat(page)
            _human_pause()  # spec-mandated 30–180s between generations

    _log.info("gem.run.done", **{k: v for k, v in stats.__dict__.items()})
    return stats
