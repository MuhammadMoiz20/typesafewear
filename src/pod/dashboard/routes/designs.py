"""`/designs` routes — review generated designs per theme.

Pages
-----
GET  /designs                              → index: themes + design counts + avg quality
GET  /designs/{theme_id}                   → detail: cards grouped by prompt

HTMX actions
------------
POST /designs/{design_id}/approve          → approve + enqueue drive_upload
POST /designs/{design_id}/reject           → reject
POST /designs/{design_id}/pending          → reset to pending_review
POST /designs/{design_id}/regenerate       → enqueue a fresh generate job
"""

from __future__ import annotations

import json
from typing import TypedDict

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import case, func, select

from pod.dashboard.templating import templates
from pod.db.engine import session_scope
from pod.db.models import Design, Prompt, Theme, utcnow
from pod.logging import get_logger
from pod.queue import enqueue as enqueue_mod
from pod.queue.job import JobType, key_generate
from pod.queue.orchestrator import enqueue as queue_enqueue

router = APIRouter(prefix="/designs", tags=["designs"])

_log = get_logger(__name__)

_MODEL_TO_JOB_TYPE: dict[str, JobType] = {
    "nano_banana": "generate_nano_banana",
    "chatgpt_image_2": "generate_chatgpt",
}


class ThemeDesignStats(TypedDict):
    id: str
    name: str
    cluster_label: int
    total: int
    pending: int
    approved: int
    rejected: int
    avg_quality: float | None
    min_quality: float | None
    max_quality: float | None


def _theme_stats() -> list[ThemeDesignStats]:
    """Return per-theme design counts + quality aggregates.

    Only themes with ≥1 Design appear. Sort: themes with pending designs
    first, then by avg_quality desc (nulls last).
    """
    out: list[ThemeDesignStats] = []
    with session_scope() as session:
        approved_case = case((Design.status == "approved", 1), else_=0)
        rejected_case = case((Design.status == "rejected", 1), else_=0)
        pending_case = case((Design.status == "pending_review", 1), else_=0)
        rows = session.execute(
            select(
                Theme.id,
                Theme.name,
                Theme.cluster_label,
                func.count(Design.id),
                func.coalesce(func.sum(pending_case), 0),
                func.coalesce(func.sum(approved_case), 0),
                func.coalesce(func.sum(rejected_case), 0),
                func.avg(Design.quality_score),
                func.min(Design.quality_score),
                func.max(Design.quality_score),
            )
            .join(Prompt, Prompt.theme_id == Theme.id)
            .join(Design, Design.prompt_id == Prompt.id)
            .group_by(Theme.id)
        ).all()
    for r in rows:
        tid, name, label, total, pending, approved, rejected, avg_q, min_q, max_q = r
        out.append(
            {
                "id": tid,
                "name": name or f"cluster-{label}",
                "cluster_label": int(label),
                "total": int(total or 0),
                "pending": int(pending or 0),
                "approved": int(approved or 0),
                "rejected": int(rejected or 0),
                "avg_quality": float(avg_q) if avg_q is not None else None,
                "min_quality": float(min_q) if min_q is not None else None,
                "max_quality": float(max_q) if max_q is not None else None,
            }
        )
    # Pending-first, then highest-quality themes float to the top.
    out.sort(
        key=lambda t: (
            t["pending"] == 0,
            -(t["avg_quality"] if t["avg_quality"] is not None else -1.0),
            t["cluster_label"],
        )
    )
    return out


@router.get("", response_class=HTMLResponse)
def index(request: Request) -> HTMLResponse:
    themes = _theme_stats()
    total_designs = sum(t["total"] for t in themes)
    total_approved = sum(t["approved"] for t in themes)
    total_pending = sum(t["pending"] for t in themes)
    return templates.TemplateResponse(
        request,
        "designs/index.html",
        {
            "themes": themes,
            "total_designs": total_designs,
            "total_approved": total_approved,
            "total_pending": total_pending,
        },
    )


def _quality_sort_key(d: Design) -> tuple[int, float]:
    # Nulls go last; otherwise sort by quality desc.
    if d.quality_score is None:
        return (1, 0.0)
    return (0, -float(d.quality_score))


def _load_theme_detail(theme_id: str) -> dict[str, object]:
    with session_scope() as session:
        theme = session.get(Theme, theme_id)
        if not theme:
            raise HTTPException(404)

        prompts = list(
            session.scalars(
                select(Prompt).where(Prompt.theme_id == theme_id)
            )
        )
        prompt_ids = [p.id for p in prompts]
        designs: list[Design] = (
            list(
                session.scalars(
                    select(Design).where(Design.prompt_id.in_(prompt_ids))
                )
            )
            if prompt_ids
            else []
        )

        by_prompt: dict[str, list[Design]] = {pid: [] for pid in prompt_ids}
        for d in designs:
            by_prompt.setdefault(d.prompt_id, []).append(d)

        groups: list[dict[str, object]] = []
        for p in prompts:
            ds = by_prompt.get(p.id, [])
            if not ds:
                continue  # don't show prompts with no designs — they belong on /prompts
            ds_sorted = sorted(ds, key=_quality_sort_key)
            groups.append(
                {
                    "prompt": p,
                    "designs": ds_sorted,
                    "approved_in_prompt": sum(1 for d in ds if d.status == "approved"),
                }
            )

        approved = sum(1 for d in designs if d.status == "approved")
        rejected = sum(1 for d in designs if d.status == "rejected")
        pending = sum(1 for d in designs if d.status == "pending_review")

    return {
        "theme": theme,
        "groups": groups,
        "total": len(designs),
        "approved": approved,
        "rejected": rejected,
        "pending": pending,
    }


@router.get("/{theme_id}", response_class=HTMLResponse)
def theme_detail(theme_id: str, request: Request) -> HTMLResponse:
    ctx = _load_theme_detail(theme_id)
    return templates.TemplateResponse(request, "designs/theme.html", ctx)


def _render_card(design_id: str, request: Request) -> HTMLResponse:
    with session_scope() as session:
        design = session.get(Design, design_id)
        if not design:
            raise HTTPException(404)
    return templates.TemplateResponse(
        request, "designs/_card.html", {"design": design}
    )


def _set_status(design_id: str, status: str, request: Request) -> HTMLResponse:
    if status not in ("approved", "rejected", "pending_review"):
        raise HTTPException(400, "invalid status")
    with session_scope() as session:
        design = session.get(Design, design_id)
        if not design:
            raise HTTPException(404)
        design.status = status
        design.reviewed_at = utcnow() if status != "pending_review" else None
    return _render_card(design_id, request)


@router.post("/{design_id}/approve", response_class=HTMLResponse)
def approve(design_id: str, request: Request) -> HTMLResponse:
    resp = _set_status(design_id, "approved", request)
    # Best-effort drive_upload enqueue — design is already approved; if this
    # fails the operator can manually re-enqueue once Phase 10 worker exists.
    try:
        enqueue_mod.enqueue_drive_upload(design_id)
    except Exception as exc:  # noqa: BLE001
        _log.warning("designs.enqueue_drive_upload.failed", design_id=design_id, error=str(exc))
    return resp


@router.post("/{design_id}/reject", response_class=HTMLResponse)
def reject(design_id: str, request: Request) -> HTMLResponse:
    return _set_status(design_id, "rejected", request)


@router.post("/{design_id}/pending", response_class=HTMLResponse)
def pending(design_id: str, request: Request) -> HTMLResponse:
    return _set_status(design_id, "pending_review", request)


@router.post("/{design_id}/regenerate", response_class=RedirectResponse)
def regenerate(design_id: str) -> RedirectResponse:
    """Enqueue a fresh generate job for the same prompt+model.

    Original Design stays. New idempotency key carries a `:r{n}` suffix to
    avoid colliding with prior generate jobs.
    """
    with session_scope() as session:
        design = session.get(Design, design_id)
        if not design:
            raise HTTPException(404)
        prompt_id = design.prompt_id
        model = design.model
        prompt = session.get(Prompt, prompt_id)
        if not prompt:
            raise HTTPException(404, "prompt missing")
        theme_id = prompt.theme_id
        n_existing = (
            session.scalar(
                select(func.count())
                .select_from(Design)
                .where(Design.prompt_id == prompt_id, Design.model == model)
            )
            or 0
        )

    job_type = _MODEL_TO_JOB_TYPE.get(model)
    if job_type is None:
        raise HTTPException(400, f"unknown model: {model!r}")

    idem = f"{key_generate(prompt_id, model)}:r{n_existing}"
    payload = json.dumps({"prompt_id": prompt_id, "model": model})
    queue_enqueue(job_type, payload, idem)

    redirect_to = f"/designs/{theme_id}" if theme_id else "/designs"
    return RedirectResponse(url=redirect_to, status_code=303)
