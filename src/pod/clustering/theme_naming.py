"""Generate theme names + descriptions for clusters using the Anthropic Agent SDK.

The Agent SDK is invoked once per cluster with up to 9 sample images. If the
SDK is unavailable or the call fails, we fall back to `Cluster {N}` and the
operator can rename from the dashboard.

The "bucket" classification (`graphics_plus_text` vs `text_only`) is also
inferred here — it's a judgment call that benefits from vision.

This module imports `claude_agent_sdk` lazily so the rest of Phase 3 works
without Agent SDK auth.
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
class ThemeMeta:
    name: str
    description: str
    bucket: str  # 'graphics_plus_text' | 'text_only'
    confidence: float = 0.0  # 0 = fallback, 1 = SDK


PROMPT = """You are categorizing print-on-demand t-shirt designs for a tech/developer niche.

Look at the {n} sample images from a single cluster. They share a visual or
conceptual theme. Output JSON only, matching this schema:

{{
  "name": "<3-5 word theme name, kebab-case, e.g. 'retro-terminal-aesthetics'>",
  "description": "<1-sentence description of what unifies the cluster>",
  "bucket": "graphics_plus_text" | "text_only"
}}

Rules:
- bucket = "text_only" if the designs are primarily typography/quotes with no
  significant graphic element.
- bucket = "graphics_plus_text" if there's a notable illustration, icon, or
  graphic composition (even if text is present).
- No prose, no markdown fences. Just the JSON object.
"""


def _fallback(label: int) -> ThemeMeta:
    return ThemeMeta(
        name=f"cluster-{label}",
        description="(awaiting Agent SDK theme naming)",
        bucket="graphics_plus_text",
        confidence=0.0,
    )


def _encode_image(path: Path) -> tuple[str, str] | None:
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if path.suffix.lower() in (".jpg", ".jpeg"):
        media = "image/jpeg"
    elif path.suffix.lower() == ".png":
        media = "image/png"
    elif path.suffix.lower() == ".webp":
        media = "image/webp"
    else:
        media = "image/jpeg"
    return media, base64.b64encode(data).decode("ascii")


async def _query_sdk(prompt: str, images: list[tuple[str, str]]) -> str | None:
    """Single Agent SDK turn with N image attachments. Returns the assistant text."""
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

    # Build a user message in the SDK's streaming format. The Agent SDK accepts
    # an AsyncIterable yielding messages, which lets us pass multimodal content
    # (string `prompt=` only supports plain text).
    content: list[dict[str, object]] = [{"type": "text", "text": prompt}]
    for media_type, b64 in images:
        content.append(
            {
                "type": "image",
                "source": {"type": "base64", "media_type": media_type, "data": b64},
            }
        )

    async def _stream() -> AsyncIterator[dict[str, Any]]:
        yield {
            "type": "user",
            "message": {"role": "user", "content": content},
        }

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


def name_cluster(label: int, sample_paths: list[Path]) -> ThemeMeta:
    """Synchronous wrapper: produce a ThemeMeta for one cluster."""
    if not sample_paths:
        return _fallback(label)

    encoded = [e for p in sample_paths if (e := _encode_image(p)) is not None]
    if not encoded:
        return _fallback(label)

    prompt = PROMPT.format(n=len(encoded))
    try:
        raw = asyncio.run(_query_sdk(prompt, encoded))
    except RuntimeError:
        # Already in event loop (unlikely in CLI, possible in tests/dashboard).
        loop = asyncio.new_event_loop()
        try:
            raw = loop.run_until_complete(_query_sdk(prompt, encoded))
        finally:
            loop.close()

    if not raw:
        return _fallback(label)

    raw = raw.strip()
    if raw.startswith("```"):
        # Strip code fences if SDK ignores the rule.
        raw = raw.strip("`")
        if raw.lower().startswith("json"):
            raw = raw[4:].strip()
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        _log.warning("agent_sdk.bad_json", raw=raw[:200])
        return _fallback(label)

    bucket = obj.get("bucket", "graphics_plus_text")
    if bucket not in ("graphics_plus_text", "text_only"):
        bucket = "graphics_plus_text"
    return ThemeMeta(
        name=str(obj.get("name") or f"cluster-{label}"),
        description=str(obj.get("description") or ""),
        bucket=bucket,
        confidence=1.0,
    )
