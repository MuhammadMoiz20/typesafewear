"""Job-type constants and idempotency-key helpers.

Idempotency-key shapes (per spec §6):
    embed:{product_id}
    gem_extract:{product_id}
    generate:{prompt_id}:{model}
    classify:{design_id}
    drive_upload:{design_id}

A job's `idempotency_key` is `UNIQUE` in the DB, so creating the same key
twice is a no-op (we ignore the IntegrityError on enqueue).
"""

from __future__ import annotations

from typing import Literal

JobType = Literal[
    "embed",
    "gem_extract",
    "generate_nano_banana",
    "generate_chatgpt",
    "classify_quality",
    "drive_upload",
]

JobStatus = Literal["pending", "in_progress", "done", "failed", "needs_retry", "skipped"]


def key_embed(product_id: str) -> str:
    return f"embed:{product_id}"


def key_gem_extract(product_id: str) -> str:
    return f"gem_extract:{product_id}"


def key_generate(prompt_id: str, model: str) -> str:
    return f"generate:{prompt_id}:{model}"


def key_classify(design_id: str) -> str:
    return f"classify:{design_id}"


def key_drive_upload(design_id: str) -> str:
    return f"drive_upload:{design_id}"
