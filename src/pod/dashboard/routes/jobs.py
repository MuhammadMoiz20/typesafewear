"""`/jobs` route — operational view of the `jobs` table.

Read-only. Filters: status (csv), job_type (csv), assigned_account, q (substring
match against idempotency_key or last_error). Hard cap 1000 rows.
"""

from __future__ import annotations

from typing import TypedDict

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import func, or_, select

from pod.dashboard.templating import templates
from pod.db.engine import session_scope
from pod.db.models import Job

router = APIRouter(prefix="/jobs", tags=["jobs"])

_STATUSES = ("pending", "in_progress", "done", "failed", "needs_retry", "skipped")
_HARD_CAP = 1000


class _JobRow(TypedDict):
    id: str
    job_type: str
    status: str
    assigned_account: str | None
    attempts: int
    max_attempts: int
    idempotency_key: str
    last_error: str | None
    created_at: str | None
    started_at: str | None
    completed_at: str | None


def _split_csv(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [s.strip() for s in raw.split(",") if s.strip()]


def _serialize(j: Job) -> _JobRow:
    return {
        "id": j.id,
        "job_type": j.job_type,
        "status": j.status,
        "assigned_account": j.assigned_account,
        "attempts": j.attempts,
        "max_attempts": j.max_attempts,
        "idempotency_key": j.idempotency_key,
        "last_error": j.last_error,
        "created_at": j.created_at.isoformat() if j.created_at else None,
        "started_at": j.started_at.isoformat() if j.started_at else None,
        "completed_at": j.completed_at.isoformat() if j.completed_at else None,
    }


@router.get("", response_class=HTMLResponse)
def index(
    request: Request,
    status: str | None = None,
    job_type: str | None = None,
    account: str | None = None,
    q: str | None = None,
    limit: int = 200,
) -> HTMLResponse:
    limit = max(1, min(limit, _HARD_CAP))
    statuses = _split_csv(status)
    job_types = _split_csv(job_type)

    with session_scope() as session:
        stmt = select(Job)
        if statuses:
            stmt = stmt.where(Job.status.in_(statuses))
        if job_types:
            stmt = stmt.where(Job.job_type.in_(job_types))
        if account:
            stmt = stmt.where(Job.assigned_account == account)
        if q:
            like = f"%{q}%"
            stmt = stmt.where(or_(Job.idempotency_key.like(like), Job.last_error.like(like)))
        stmt = stmt.order_by(Job.created_at.desc()).limit(limit)
        rows = [_serialize(j) for j in session.scalars(stmt)]

        counts_stmt = select(Job.status, func.count(Job.id)).group_by(Job.status)
        counts = {s: 0 for s in _STATUSES}
        for st, n in session.execute(counts_stmt).all():
            counts[str(st)] = int(n or 0)

    return templates.TemplateResponse(
        request,
        "jobs/index.html",
        {
            "rows": rows,
            "counts": counts,
            "all_statuses": list(_STATUSES),
            "filters": {
                "status": status or "",
                "selected_statuses": statuses,
                "job_type": job_type or "",
                "account": account or "",
                "q": q or "",
                "limit": limit,
            },
            "showing": len(rows),
            "hard_cap": _HARD_CAP,
        },
    )
