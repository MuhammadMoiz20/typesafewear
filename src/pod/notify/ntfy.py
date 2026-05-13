"""ntfy.sh push notifications.

Usage::

    from pod.notify.ntfy import notify
    notify("Worker dead", "gemini_2 needs reauth")
"""

from __future__ import annotations

import httpx

from pod.config import settings
from pod.logging import get_logger

_log = get_logger(__name__)


def notify(
    title: str,
    message: str,
    *,
    topic: str | None = None,
    priority: str = "default",
    tags: list[str] | None = None,
    timeout_seconds: float = 5.0,
) -> bool:
    """POST a notification to ntfy.sh. Returns True on success.

    Failures are logged, not raised — notifications are best-effort.
    """
    target = topic or settings.ntfy_topic
    if not target:
        _log.warning("ntfy.skip", reason="no_topic_configured")
        return False

    headers = {
        "Title": title,
        "Priority": priority,
    }
    if tags:
        headers["Tags"] = ",".join(tags)

    try:
        resp = httpx.post(
            f"https://ntfy.sh/{target}",
            content=message.encode("utf-8"),
            headers=headers,
            timeout=timeout_seconds,
        )
        resp.raise_for_status()
    except httpx.HTTPError as e:
        _log.error("ntfy.failed", error=str(e), title=title)
        return False
    _log.info("ntfy.sent", title=title, topic=target)
    return True
