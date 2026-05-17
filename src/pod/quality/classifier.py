"""Agent-SDK quality classifier for generated POD designs.

Scores a single rendered design against the prompt that requested it. The
caller (a generation/classify job) uses the score to surface low-quality
outputs to the operator. We never raise — a job that can't get an SDK verdict
should still complete with score 0.0 so the operator can review manually.

Mirrors the multimodal streaming-format pattern from
`pod.clustering.theme_naming` (the `prompt=str` API can't carry images).
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pod.config import settings
from pod.logging import get_logger

_log = get_logger(__name__)


@dataclass
class QualityVerdict:
    score: float
    notes: str


PROMPT = """You are reviewing a print-on-demand t-shirt design for a tech/developer niche.

The designer's intent: {prompt_text}

Rate this image on a 0.0–1.0 scale considering:
- Visual quality (composition, clarity, no artifacts/glitches).
- Adherence to the stated intent.
- Print-readiness (clean edges, no busy backgrounds that would print poorly).

Output JSON only:
{{"score": <float 0-1>, "notes": "<one short sentence>"}}

No prose, no markdown fences. Just the JSON.
"""


def _encode_image(path: Path) -> tuple[str, str] | None:
    try:
        data = path.read_bytes()
    except OSError:
        return None
    suffix = path.suffix.lower()
    if suffix in (".jpg", ".jpeg"):
        media = "image/jpeg"
    elif suffix == ".png":
        media = "image/png"
    elif suffix == ".webp":
        media = "image/webp"
    else:
        media = "image/jpeg"
    return media, base64.b64encode(data).decode("ascii")


async def _query_sdk(prompt: str, image: tuple[str, str]) -> str | None:
    """Single Agent SDK turn with one image attachment."""
    try:
        from claude_agent_sdk import (
            AssistantMessage,
            ClaudeAgentOptions,
            TextBlock,
            query,
        )
    except ImportError:
        _log.warning("agent_sdk.unavailable")
        return None

    media_type, b64 = image
    content: list[dict[str, object]] = [
        {"type": "text", "text": prompt},
        {
            "type": "image",
            "source": {"type": "base64", "media_type": media_type, "data": b64},
        },
    ]

    async def _stream() -> AsyncIterator[dict[str, Any]]:
        yield {"type": "user", "message": {"role": "user", "content": content}}

    options = ClaudeAgentOptions(model=settings.claude_model)
    text_parts: list[str] = []
    try:
        async for msg in query(prompt=_stream(), options=options):
            if isinstance(msg, AssistantMessage):
                for block in msg.content:
                    if isinstance(block, TextBlock):
                        text_parts.append(block.text)
    except Exception as e:  # noqa: BLE001 — SDK surfaces many error shapes
        _log.warning("agent_sdk.failed", error=str(e))
        return None
    return "".join(text_parts) if text_parts else None


def _run_sdk(prompt: str, image: tuple[str, str]) -> str | None:
    try:
        return asyncio.run(_query_sdk(prompt, image))
    except RuntimeError:
        # Nested-loop case (e.g. dashboard / pytest-asyncio context).
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(_query_sdk(prompt, image))
        finally:
            loop.close()


def classify(image_path: Path, prompt_text: str) -> QualityVerdict:
    """Ask the SDK to rate how well `image_path` matches `prompt_text`.

    Never raises. Failure modes:
      - SDK not installed / returned None  -> (0.0, "<sdk_unavailable>")
      - Bad JSON, missing image, any exc   -> (0.0, "<parse_error>")
    """
    encoded = _encode_image(image_path)
    if encoded is None:
        _log.warning("classifier.image_unreadable", path=str(image_path))
        return QualityVerdict(0.0, "<parse_error>")

    prompt = PROMPT.format(prompt_text=prompt_text)
    try:
        raw = _run_sdk(prompt, encoded)
    except Exception as e:  # noqa: BLE001 — defensive: never raise
        _log.warning("classifier.sdk_exception", error=str(e))
        return QualityVerdict(0.0, "<parse_error>")

    if raw is None:
        return QualityVerdict(0.0, "<sdk_unavailable>")

    raw = raw.strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.lower().startswith("json"):
            raw = raw[4:].strip()

    try:
        obj = json.loads(raw)
        score = float(obj["score"])
        notes = str(obj.get("notes", ""))
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as e:
        _log.warning("classifier.bad_json", raw=raw[:200], error=str(e))
        return QualityVerdict(0.0, "<parse_error>")

    # Clamp defensively — SDK occasionally returns out-of-range numbers.
    score = max(0.0, min(1.0, score))
    return QualityVerdict(score, notes)
