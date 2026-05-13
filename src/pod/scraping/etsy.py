"""Etsy search-results scraper using rebrowser-playwright.

Etsy renders its search pages server-side with usable data attributes
(`data-listing-id`) on listing cards. We extract per-card fields via stable
attributes — no CSS-class selectors. Headed mode, persistent context, slow
human-ish pacing per the spec's anti-detection rules (overkill for Etsy
specifically, but we already have the helpers).

Yielded records match the shape expected by `parsers.parse_etsy`:
    {
        "listingId": "1234567890",
        "title": "...",
        "image": "https://...",
        "price": 19.95,
        "rating": 4.8,
        "reviewCount": 245,
        "url": "https://www.etsy.com/listing/1234567890/...",
    }

Failures are loud: CAPTCHA detection → screenshot + raise. Empty pages →
log and stop paginating. Per-card extraction errors → log and skip card.
"""

from __future__ import annotations

import random
import re
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

from pod.config import settings
from pod.logging import get_logger

_log = get_logger(__name__)

ETSY_SEARCH = "https://www.etsy.com/search"
DEFAULT_SORT = "highest_reviews"  # proxy for bestseller


class EtsyBlocked(RuntimeError):
    """Raised when Etsy serves a CAPTCHA or anti-bot page."""


def _screenshot_path(label: str) -> Path:
    ts = time.strftime("%Y%m%dT%H%M%S")
    d = settings.data_dir / "debug" / "screenshots"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{ts}_etsy_{label}.png"


def _human_pause(min_s: float = 2.0, max_s: float = 5.0) -> None:
    time.sleep(random.uniform(min_s, max_s))


def _parse_int(s: str) -> int | None:
    m = re.search(r"[\d,]+", s)
    if not m:
        return None
    try:
        return int(m.group(0).replace(",", ""))
    except ValueError:
        return None


def _parse_float(s: str) -> float | None:
    m = re.search(r"\d+(?:\.\d+)?", s)
    return float(m.group(0)) if m else None


def _build_url(query: str, sort: str, page: int) -> str:
    return f"{ETSY_SEARCH}?q={quote_plus(query)}&order={sort}&page={page}"


def _is_blocked(html: str) -> bool:
    lowered = html.lower()
    return any(
        marker in lowered
        for marker in ("captcha", "are you a human", "unusual traffic", "px-captcha")
    )


def load_queries(path: Path) -> list[str]:
    out: list[str] = []
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            out.append(line)
    return out


def _extract_card(card: Any) -> dict[str, Any] | None:
    """Pull fields off a single listing-card element. Returns None on failure."""
    try:
        listing_id = card.get_attribute("data-listing-id")
        if not listing_id:
            return None

        title_el = card.locator("h3").first
        title = title_el.text_content(timeout=2000) if title_el.count() else None

        # Listing URL — first anchor inside the card that links to /listing/
        link_el = card.locator("a[href*='/listing/']").first
        url = link_el.get_attribute("href") if link_el.count() else None
        if url and url.startswith("/"):
            url = "https://www.etsy.com" + url

        # Image — most listing cards expose the primary image as <img>.
        img_el = card.locator("img").first
        image = None
        if img_el.count():
            image = (
                img_el.get_attribute("src")
                or img_el.get_attribute("data-src")
                or img_el.get_attribute("srcset")
            )
            if image and " " in image:  # srcset → take the first URL
                image = image.split(",")[0].strip().split(" ")[0]

        # Price — Etsy uses .currency-value spans, but text-level extraction
        # via the card's overall text is more robust to layout changes.
        price_text = card.locator("[class*='currency-value']").first
        price = None
        if price_text.count():
            price = _parse_float(price_text.text_content(timeout=1000) or "")

        # Rating + review count via aria-label
        rating_el = card.locator("[aria-label*='out of 5']").first
        rating, review_count = None, None
        if rating_el.count():
            label = rating_el.get_attribute("aria-label") or ""
            rating = _parse_float(label)
            review_count = _parse_int(label.split("review")[0].split(",")[-1]) if "review" in label else None

        return {
            "listingId": listing_id,
            "title": (title or "").strip() or None,
            "image": image,
            "price": price,
            "rating": rating,
            "reviewCount": review_count,
            "url": url,
        }
    except Exception as e:  # noqa: BLE001 — per-card best-effort
        _log.warning("etsy.card.extract_failed", error=str(e))
        return None


def scrape_query(
    query: str,
    *,
    max_items: int,
    sort: str = DEFAULT_SORT,
    max_pages: int = 25,
) -> Iterator[dict[str, Any]]:
    """Scrape one query, yielding raw listing dicts up to `max_items`."""
    try:
        from rebrowser_playwright.sync_api import sync_playwright
    except ImportError as e:
        raise RuntimeError(
            "rebrowser-playwright not installed. Run `uv sync --extra browser` "
            "and then `uv run rebrowser_playwright install chromium`."
        ) from e

    profile_dir = settings.browser_profile_dir / "etsy"
    profile_dir.mkdir(parents=True, exist_ok=True)

    seen_ids: set[str] = set()
    yielded = 0

    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            headless=settings.browser_headless,
            viewport={"width": 1400, "height": 900},
            locale="en-US",
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        try:
            for page_num in range(1, max_pages + 1):
                if yielded >= max_items:
                    break
                url = _build_url(query, sort, page_num)
                _log.info("etsy.page.load", query=query, page=page_num, url=url)
                page.goto(url, wait_until="domcontentloaded", timeout=45_000)

                # CAPTCHA detection — check the HTML before scraping.
                content = page.content()
                if _is_blocked(content):
                    shot = _screenshot_path(f"blocked_{query[:20]}_p{page_num}")
                    page.screenshot(path=str(shot), full_page=True)
                    _log.error("etsy.blocked", screenshot=str(shot))
                    raise EtsyBlocked(f"Etsy challenge page on '{query}' p{page_num}")

                cards = page.locator("[data-listing-id]")
                count = cards.count()
                if count == 0:
                    _log.info("etsy.page.empty", query=query, page=page_num)
                    break

                page_yielded = 0
                for i in range(count):
                    if yielded >= max_items:
                        break
                    record = _extract_card(cards.nth(i))
                    if not record:
                        continue
                    lid = record["listingId"]
                    if lid in seen_ids:
                        continue
                    seen_ids.add(lid)
                    if not record.get("image"):
                        continue
                    yield record
                    yielded += 1
                    page_yielded += 1

                _log.info(
                    "etsy.page.done",
                    query=query, page=page_num, yielded=page_yielded, total=yielded,
                )
                if page_yielded == 0:
                    break
                _human_pause()
        finally:
            ctx.close()


def scrape_queries(
    queries: list[str],
    *,
    per_query_max: int,
    sort: str = DEFAULT_SORT,
) -> Iterator[dict[str, Any]]:
    """Run multiple queries in sequence; yields dedup-free raw dicts.

    Cross-query dedup happens downstream in `ingest_records` via the
    `(platform, platform_product_id)` uniqueness constraint.
    """
    for q in queries:
        _log.info("etsy.query.start", query=q, max=per_query_max)
        try:
            yield from scrape_query(q, max_items=per_query_max, sort=sort)
        except EtsyBlocked:
            _log.error("etsy.query.aborted", query=q, reason="blocked")
            raise
        except Exception as e:  # noqa: BLE001
            _log.error("etsy.query.failed", query=q, error=str(e))
            # Continue with remaining queries rather than aborting the whole run.
            continue
