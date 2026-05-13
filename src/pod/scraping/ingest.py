"""Ingest raw records → DB rows + downloaded images.

Idempotency contract:
- A record with (platform, platform_product_id) already in DB is updated
  in-place (title/price/rating may have drifted) but image is NOT
  re-downloaded if the file exists.
- A new product whose pHash already exists in DB is recorded but flagged as
  a duplicate (returned in stats) — we keep the row because the platform
  product may still be a useful market signal.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import imagehash
from PIL import Image
from sqlalchemy import select
from uuid_extensions import uuid7

from pod.config import settings
from pod.db.engine import session_scope
from pod.db.models import ScrapedProduct, utcnow
from pod.logging import get_logger
from pod.scraping.parsers import RawProduct, UnparseableRecord, parse

_log = get_logger(__name__)


@dataclass
class IngestStats:
    seen: int = 0
    inserted: int = 0
    updated: int = 0
    image_duplicates: int = 0  # new row, but same pHash as an existing one
    skipped_unparseable: int = 0
    skipped_download_failed: int = 0


def _image_dir(platform: str) -> Path:
    d = settings.data_dir / "images" / "scraped" / platform
    d.mkdir(parents=True, exist_ok=True)
    return d


def _download(url: str, dest: Path, *, timeout: float = 30.0) -> bool:
    try:
        with httpx.stream("GET", url, timeout=timeout, follow_redirects=True) as r:
            r.raise_for_status()
            with dest.open("wb") as f:
                for chunk in r.iter_bytes():
                    f.write(chunk)
    except (httpx.HTTPError, OSError) as e:
        _log.warning("ingest.download.failed", url=url, error=str(e))
        if dest.exists():
            dest.unlink(missing_ok=True)
        return False
    return True


def _phash(path: Path) -> str:
    with Image.open(path) as im:
        return str(imagehash.phash(im))


def ingest_records(
    platform: str,
    records: Iterable[dict[str, Any]],
    *,
    raw_for_storage: bool = True,
) -> IngestStats:
    """Ingest an iterable of raw Apify dicts for a single platform."""
    stats = IngestStats()
    image_root = _image_dir(platform)
    data_root = settings.data_dir

    for record in records:
        stats.seen += 1
        try:
            raw: RawProduct = parse(platform, record)
        except UnparseableRecord as e:
            stats.skipped_unparseable += 1
            _log.warning("ingest.unparseable", platform=platform, error=str(e))
            continue

        ext = Path(raw.image_url.split("?")[0]).suffix.lower() or ".jpg"
        if ext not in (".jpg", ".jpeg", ".png", ".webp"):
            ext = ".jpg"
        image_path_abs = image_root / f"{raw.platform_product_id}{ext}"
        image_path_rel = image_path_abs.relative_to(data_root).as_posix()

        with session_scope() as session:
            existing = session.scalar(
                select(ScrapedProduct).where(
                    ScrapedProduct.platform == raw.platform,
                    ScrapedProduct.platform_product_id == raw.platform_product_id,
                )
            )

            if not image_path_abs.exists():
                if not _download(raw.image_url, image_path_abs):
                    stats.skipped_download_failed += 1
                    continue

            try:
                phash = _phash(image_path_abs)
            except (OSError, ValueError) as e:
                stats.skipped_download_failed += 1
                _log.warning("ingest.phash.failed", path=str(image_path_abs), error=str(e))
                image_path_abs.unlink(missing_ok=True)
                continue

            dup_of = session.scalar(
                select(ScrapedProduct.id).where(
                    ScrapedProduct.image_hash == phash,
                    ScrapedProduct.platform_product_id != raw.platform_product_id,
                )
            )
            if dup_of:
                stats.image_duplicates += 1

            if existing:
                existing.title = raw.title
                existing.price_cents = raw.price_cents
                existing.rating = raw.rating
                existing.review_count = raw.review_count
                existing.url = raw.url
                existing.image_path = image_path_rel
                existing.image_hash = phash
                if raw_for_storage:
                    existing.raw_json = json.dumps(record)
                stats.updated += 1
            else:
                session.add(
                    ScrapedProduct(
                        id=str(uuid7()),
                        platform=raw.platform,
                        platform_product_id=raw.platform_product_id,
                        title=raw.title,
                        price_cents=raw.price_cents,
                        rating=raw.rating,
                        review_count=raw.review_count,
                        url=raw.url,
                        image_path=image_path_rel,
                        image_hash=phash,
                        raw_json=json.dumps(record) if raw_for_storage else None,
                        scraped_at=utcnow(),
                    )
                )
                stats.inserted += 1

    _log.info("ingest.done", platform=platform, **stats.__dict__)
    return stats
