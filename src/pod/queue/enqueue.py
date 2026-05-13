"""Bulk enqueue helpers, one per job type.

Each function is idempotent: re-running it after a partial enqueue is safe
(duplicate keys are silently skipped via the UNIQUE constraint).
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from sqlalchemy import func, select

from pod.db.engine import session_scope
from pod.db.models import Prompt, ScrapedProduct, Theme, ThemeAssignment
from pod.logging import get_logger
from pod.queue.job import key_gem_extract
from pod.queue.orchestrator import enqueue

_log = get_logger(__name__)


@dataclass
class EnqueueStats:
    candidates: int
    enqueued: int
    skipped_duplicate: int
    skipped_already_done: int


def enqueue_gem_extract() -> EnqueueStats:
    """Enqueue gem_extract jobs for representatives of *reviewed* themes that
    don't already have 4 prompts.

    Idempotent — re-running after a partial run skips jobs already in the queue.
    """
    stats = EnqueueStats(0, 0, 0, 0)

    with session_scope() as session:
        candidates = list(
            session.execute(
                select(
                    ThemeAssignment.product_id,
                    ThemeAssignment.theme_id,
                    ScrapedProduct.image_path,
                )
                .join(ScrapedProduct, ScrapedProduct.id == ThemeAssignment.product_id)
                .join(Theme, Theme.id == ThemeAssignment.theme_id)
                .where(
                    ThemeAssignment.is_representative.is_(True),
                    Theme.reviewed.is_(True),
                )
            ).all()
        )

        for product_id, theme_id, image_path in candidates:
            stats.candidates += 1
            existing_prompts = (
                session.scalar(
                    select(func.count())
                    .select_from(Prompt)
                    .where(Prompt.source_product_id == product_id)
                )
                or 0
            )
            if existing_prompts >= 4:
                stats.skipped_already_done += 1
                continue

    # Now enqueue — orchestrator uses its own sessions per call.
    for product_id, theme_id, image_path in candidates:
        existing = _count_prompts(product_id)
        if existing >= 4:
            continue
        payload = json.dumps(
            {"product_id": product_id, "theme_id": theme_id, "image_path": image_path}
        )
        new_id = enqueue("gem_extract", payload, key_gem_extract(product_id))
        if new_id:
            stats.enqueued += 1
        else:
            stats.skipped_duplicate += 1

    _log.info("queue.enqueue.gem_extract", **stats.__dict__)
    return stats


def _count_prompts(product_id: str) -> int:
    with session_scope() as session:
        return (
            session.scalar(
                select(func.count())
                .select_from(Prompt)
                .where(Prompt.source_product_id == product_id)
            )
            or 0
        )
