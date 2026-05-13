"""Agent SDK supervisor for browser-flow recovery.

Invoked by a worker when a job has failed enough times that simple retry
isn't enough. The supervisor receives the screenshot path, the last
exception message, and an excerpt of the page HTML, and returns a
`Decision` of {retry, skip, needs_human} with a free-form reason.

Budget: ≤5 invocations per worker per hour (in-memory sliding window).
Over budget → automatic 'skip' decision with reason 'supervisor budget
exhausted', so we don't burn Anthropic credits when something is
systemically wrong.

The SDK is imported lazily and we fall back to a heuristic decision if
the SDK call fails — never propagate supervisor errors to the worker.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pod.config import settings
from pod.logging import get_logger

_log = get_logger(__name__)

Decision = Literal["retry", "skip", "needs_human"]

BUDGET_PER_HOUR = 5
PAGE_HTML_EXCERPT_CHARS = 6000


@dataclass
class SupervisorResult:
    decision: Decision
    reason: str
    used_sdk: bool


PROMPT = """You are diagnosing a failed browser-automation step for a print-on-demand
pipeline. A worker tried to drive a Gemini Gem (or similar Google product)
to extract image-gen prompts but the step failed.

Look at the failure screenshot and the page HTML excerpt. Decide which of
the following actions the worker should take:

  retry         — transient issue (network blip, slow render, etc).
                  The worker will re-attempt with the same approach.
  skip          — permanent issue for THIS job specifically (deleted Gem,
                  source image unsupported, etc). Worker marks job skipped
                  and moves on.
  needs_human   — systemic issue (auth expired, account banned, layout
                  change broke selectors). Worker pauses and notifies the
                  operator.

Output JSON only:
  { "decision": "retry|skip|needs_human", "reason": "<one sentence>" }

Context:
- Worker: {worker_id}
- Job type: {job_type}
- Attempt number: {attempts}
- Last error: {last_error}

Page HTML excerpt:
---
{html_excerpt}
---
"""


class _Budget:
    """Per-process sliding-window budget tracker."""

    def __init__(self, limit: int, window_seconds: int) -> None:
        self.limit = limit
        self.window = window_seconds
        self._calls: deque[float] = deque()

    def try_consume(self) -> bool:
        now = time.monotonic()
        while self._calls and now - self._calls[0] > self.window:
            self._calls.popleft()
        if len(self._calls) >= self.limit:
            return False
        self._calls.append(now)
        return True


_budget = _Budget(BUDGET_PER_HOUR, 3600)


async def _query_sdk(
    *,
    screenshot_path: Path | None,
    html_excerpt: str,
    worker_id: str,
    job_type: str,
    attempts: int,
    last_error: str,
) -> str | None:
    try:
        from claude_agent_sdk import (
            AssistantMessage,
            ClaudeAgentOptions,
            TextBlock,
            query,
        )
    except ImportError:
        _log.warning("supervisor.sdk_unavailable")
        return None

    text_prompt = PROMPT.format(
        worker_id=worker_id,
        job_type=job_type,
        attempts=attempts,
        last_error=last_error[:1000],
        html_excerpt=html_excerpt[:PAGE_HTML_EXCERPT_CHARS],
    )

    content: list[dict[str, object]] = [{"type": "text", "text": text_prompt}]
    if screenshot_path and screenshot_path.exists():
        try:
            data = base64.b64encode(screenshot_path.read_bytes()).decode("ascii")
            content.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": "image/png",
                        "data": data,
                    },
                }
            )
        except OSError:
            pass  # continue without screenshot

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
    except Exception as e:  # noqa: BLE001
        _log.warning("supervisor.sdk_failed", error=str(e))
        return None
    return "".join(text_parts) if text_parts else None


def _parse(raw: str) -> tuple[Decision, str] | None:
    raw = raw.strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.lower().startswith("json"):
            raw = raw[4:].strip()
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        return None
    decision = obj.get("decision")
    if decision not in ("retry", "skip", "needs_human"):
        return None
    reason = str(obj.get("reason") or "no reason given")
    return decision, reason


def consult(
    *,
    worker_id: str,
    job_type: str,
    attempts: int,
    last_error: str,
    screenshot_path: Path | None,
    html_excerpt: str,
) -> SupervisorResult:
    """Synchronous entry point used by the worker."""
    if not _budget.try_consume():
        _log.warning("supervisor.budget_exhausted", worker_id=worker_id)
        return SupervisorResult(
            decision="skip",
            reason="supervisor budget exhausted (≤5/hr)",
            used_sdk=False,
        )

    try:
        raw = asyncio.run(
            _query_sdk(
                screenshot_path=screenshot_path,
                html_excerpt=html_excerpt,
                worker_id=worker_id,
                job_type=job_type,
                attempts=attempts,
                last_error=last_error,
            )
        )
    except RuntimeError:
        # Already in a loop — should not happen from a worker process, but be safe.
        loop = asyncio.new_event_loop()
        try:
            raw = loop.run_until_complete(
                _query_sdk(
                    screenshot_path=screenshot_path,
                    html_excerpt=html_excerpt,
                    worker_id=worker_id,
                    job_type=job_type,
                    attempts=attempts,
                    last_error=last_error,
                )
            )
        finally:
            loop.close()

    if not raw:
        # SDK unavailable — fall back to a conservative heuristic. If the
        # error mentions auth/login, escalate to human; otherwise retry once.
        low = last_error.lower()
        if "auth" in low or "login" in low or "accounts.google.com" in low:
            return SupervisorResult(
                decision="needs_human", reason="SDK unavailable; auth signal in error",
                used_sdk=False,
            )
        if attempts >= 3:
            return SupervisorResult(
                decision="skip", reason="SDK unavailable; exhausted retries",
                used_sdk=False,
            )
        return SupervisorResult(
            decision="retry", reason="SDK unavailable; conservative retry",
            used_sdk=False,
        )

    parsed = _parse(raw)
    if not parsed:
        _log.warning("supervisor.bad_json", raw=raw[:200])
        return SupervisorResult(
            decision="skip",
            reason=f"supervisor returned unparseable JSON: {raw[:120]}",
            used_sdk=True,
        )

    decision, reason = parsed
    _log.info("supervisor.decision", decision=decision, reason=reason, worker_id=worker_id)
    return SupervisorResult(decision=decision, reason=reason, used_sdk=True)
