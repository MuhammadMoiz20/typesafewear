"""Bulk enqueue helpers, one per job type.

Each function is idempotent: re-running it after a partial enqueue is safe
(duplicate keys are silently skipped via the UNIQUE constraint).
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from sqlalchemy import func, select

from pod.db.engine import session_scope
from pod.db.models import Design, Prompt, ScrapedProduct, Theme, ThemeAssignment
from pod.logging import get_logger
from pod.queue.job import (
    JobType,
    key_classify,
    key_drive_upload,
    key_gem_extract,
    key_generate,
)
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


GENERATION_MODELS: tuple[str, ...] = ("nano_banana", "chatgpt_image_2")

_MODEL_TO_JOB_TYPE: dict[str, JobType] = {
    "nano_banana": "generate_nano_banana",
    "chatgpt_image_2": "generate_chatgpt",
}


def enqueue_generate(model: str | None = None) -> EnqueueStats:
    """Enqueue generate_* jobs for every approved Prompt that doesn't already
    have a Design row for the model.

    If `model` is None, enqueues for all GENERATION_MODELS. Raises
    ValueError when `model` is provided but not in GENERATION_MODELS.
    """
    if model is not None and model not in GENERATION_MODELS:
        raise ValueError(f"unknown model: {model!r}")

    models = (model,) if model is not None else GENERATION_MODELS
    stats = EnqueueStats(0, 0, 0, 0)

    # Pass 1: collect approved prompts and existing-design models per prompt.
    with session_scope() as session:
        approved_prompts = list(
            session.execute(
                select(Prompt.id).where(Prompt.status == "approved")
            ).scalars()
        )
        existing_pairs: set[tuple[str, str]] = set()
        if approved_prompts:
            existing_pairs = {
                (pid, m)
                for pid, m in session.execute(
                    select(Design.prompt_id, Design.model).where(
                        Design.prompt_id.in_(approved_prompts)
                    )
                ).all()
            }

    # Pass 2: enqueue. The orchestrator opens its own session per call, which
    # keeps the UNIQUE-constraint dedup honest across concurrent invocations.
    for prompt_id in approved_prompts:
        for m in models:
            stats.candidates += 1
            if (prompt_id, m) in existing_pairs:
                stats.skipped_already_done += 1
                continue
            payload = json.dumps({"prompt_id": prompt_id, "model": m})
            new_id = enqueue(
                _MODEL_TO_JOB_TYPE[m], payload, key_generate(prompt_id, m)
            )
            if new_id:
                stats.enqueued += 1
            else:
                stats.skipped_duplicate += 1

    _log.info("queue.enqueue.generate", models=list(models), **stats.__dict__)
    return stats


def enqueue_classify(design_id: str) -> bool:
    """Enqueue a classify_quality job for a single design. Returns True if a new
    job was created, False if already queued (idempotent via key)."""
    payload = json.dumps({"design_id": design_id})
    new_id = enqueue("classify_quality", payload, key_classify(design_id))
    return new_id is not None


def enqueue_drive_upload(design_id: str) -> bool:
    """Enqueue a drive_upload job for a single approved design. Returns True
    when a new job was created, False if already queued. Worker lives in
    Phase 10 — this just lands a row on the queue."""
    payload = json.dumps({"design_id": design_id})
    new_id = enqueue("drive_upload", payload, key_drive_upload(design_id))
    return new_id is not None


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
