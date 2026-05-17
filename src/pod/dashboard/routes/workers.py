"""`/workers` route — live view of worker heartbeats.

Stale threshold = 5 min (CLAUDE.md rule #6). The rows partial is polled by HTMX.
"""

from __future__ import annotations

from typing import TypedDict

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select

from pod.dashboard.templating import templates
from pod.db.engine import session_scope
from pod.db.models import WorkerHeartbeat, utcnow

router = APIRouter(prefix="/workers", tags=["workers"])

_STALE_SECONDS = 300


class _WorkerRow(TypedDict):
    worker_id: str
    status: str
    current_job_id: str | None
    seconds_since_seen: int
    age_label: str
    stale: bool
    metadata_json: str | None


def _format_age(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def _collect() -> list[_WorkerRow]:
    now = utcnow()
    out: list[_WorkerRow] = []
    with session_scope() as session:
        rows = session.scalars(
            select(WorkerHeartbeat).order_by(WorkerHeartbeat.worker_id)
        ).all()
        for w in rows:
            last_seen = w.last_seen
            # SQLite returns naive datetimes; treat them as UTC to match `utcnow()`.
            if last_seen.tzinfo is None:
                age = (now.replace(tzinfo=None) - last_seen).total_seconds()
            else:
                age = (now - last_seen).total_seconds()
            secs = max(0, int(age))
            out.append(
                {
                    "worker_id": w.worker_id,
                    "status": w.status,
                    "current_job_id": w.current_job_id,
                    "seconds_since_seen": secs,
                    "age_label": _format_age(secs),
                    "stale": secs > _STALE_SECONDS,
                    "metadata_json": w.metadata_json,
                }
            )
    return out


@router.get("", response_class=HTMLResponse)
def index(request: Request) -> HTMLResponse:
    workers = _collect()
    return templates.TemplateResponse(
        request,
        "workers/index.html",
        {"workers": workers, "stale_seconds": _STALE_SECONDS},
    )


@router.get("/rows", response_class=HTMLResponse)
def rows(request: Request) -> HTMLResponse:
    workers = _collect()
    return templates.TemplateResponse(
        request,
        "workers/_rows.html",
        {"workers": workers},
    )
