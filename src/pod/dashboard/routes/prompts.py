"""`/prompts` routes — review the 12 prompts per theme.

Pages
-----
GET  /prompts                         → index: themes + X/10 approved progress
GET  /prompts/{theme_id}              → detail: 12 prompt cards grouped by source

HTMX actions (all return the affected card or a redirect-after-action)
----------------------------------------------------------------------
POST /prompts/{prompt_id}/approve
POST /prompts/{prompt_id}/reject
POST /prompts/{prompt_id}/pending
POST /prompts/{prompt_id}/edit                (form: prompt_text)
POST /prompts/{prompt_id}/regen-source        → drops all 4 prompts from this
                                                prompt's source_product_id within
                                                the theme; `pod gem run` will refill
POST /prompts/theme/{theme_id}/source/{source_id}/approve-all
                                              → bulk-approve all 4 variations
                                                from one source
"""

from __future__ import annotations

from typing import Annotated, TypedDict

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import case, delete, func, select

from pod.dashboard.templating import templates
from pod.db.engine import session_scope
from pod.db.models import Prompt, ScrapedProduct, Theme, utcnow

router = APIRouter(prefix="/prompts", tags=["prompts"])

# Approval target per theme — informational only (operator can over- or under-shoot).
APPROVAL_TARGET = 10


class ThemeProgress(TypedDict):
    id: str
    name: str
    cluster_label: int
    bucket: str
    theme_reviewed: bool
    total: int
    approved: int
    rejected: int
    pending: int
    target: int


def _theme_progress() -> list[ThemeProgress]:
    """Return per-theme prompt counts and approval state, sorted by progress."""
    out: list[ThemeProgress] = []
    with session_scope() as session:
        # Aggregate counts per theme using conditional sums.
        approved_case = case((Prompt.status == "approved", 1), else_=0)
        rejected_case = case((Prompt.status == "rejected", 1), else_=0)
        pending_case = case((Prompt.status == "pending_review", 1), else_=0)
        rows = session.execute(
            select(
                Theme.id,
                Theme.name,
                Theme.cluster_label,
                Theme.bucket,
                Theme.reviewed,
                func.count(Prompt.id),
                func.coalesce(func.sum(approved_case), 0),
                func.coalesce(func.sum(rejected_case), 0),
                func.coalesce(func.sum(pending_case), 0),
            )
            .outerjoin(Prompt, Prompt.theme_id == Theme.id)
            .group_by(Theme.id)
            .order_by(Theme.cluster_label)
        ).all()
    for row in rows:
        tid, name, label, bucket, reviewed, total, approved, rejected, pending = row
        out.append(
            {
                "id": tid,
                "name": name or f"cluster-{label}",
                "cluster_label": label,
                "bucket": bucket or "graphics_plus_text",
                "theme_reviewed": bool(reviewed),
                "total": int(total or 0),
                "approved": int(approved or 0),
                "rejected": int(rejected or 0),
                "pending": int(pending or 0),
                "target": APPROVAL_TARGET,
            }
        )
    return out


@router.get("", response_class=HTMLResponse)
def index(request: Request) -> HTMLResponse:
    themes = _theme_progress()
    # Themes with prompts come first; reviewed-but-empty themes come last.
    themes.sort(key=lambda t: (t["total"] == 0, -t["approved"], t["cluster_label"]))
    total_prompts = sum(t["total"] for t in themes)
    total_approved = sum(t["approved"] for t in themes)
    return templates.TemplateResponse(
        request,
        "prompts/index.html",
        {
            "themes": themes,
            "total_prompts": total_prompts,
            "total_approved": total_approved,
            "target_per_theme": APPROVAL_TARGET,
        },
    )


def _load_theme_detail(theme_id: str) -> dict[str, object]:
    """Group prompts by source product. Returns ctx for the detail template."""
    with session_scope() as session:
        theme = session.get(Theme, theme_id)
        if not theme:
            raise HTTPException(404)

        prompts = list(
            session.scalars(
                select(Prompt)
                .where(Prompt.theme_id == theme_id)
                .order_by(Prompt.source_product_id, Prompt.variation, Prompt.created_at)
            )
        )

        source_ids = sorted({p.source_product_id for p in prompts if p.source_product_id})
        sources: dict[str, ScrapedProduct] = (
            {
                s.id: s
                for s in session.scalars(
                    select(ScrapedProduct).where(ScrapedProduct.id.in_(source_ids))
                )
            }
            if source_ids
            else {}
        )

        groups: list[dict[str, object]] = []
        for sid in source_ids:
            group_prompts = [p for p in prompts if p.source_product_id == sid]
            n_approved = sum(1 for p in group_prompts if p.status == "approved")
            groups.append(
                {
                    "source": sources.get(sid),
                    "source_id": sid,
                    "prompts": group_prompts,
                    "approved_in_source": n_approved,
                }
            )

        approved = sum(1 for p in prompts if p.status == "approved")
        rejected = sum(1 for p in prompts if p.status == "rejected")
        pending = sum(1 for p in prompts if p.status == "pending_review")

    return {
        "theme": theme,
        "groups": groups,
        "approved": approved,
        "rejected": rejected,
        "pending": pending,
        "target": APPROVAL_TARGET,
    }


@router.get("/{theme_id}", response_class=HTMLResponse)
def theme_detail(theme_id: str, request: Request) -> HTMLResponse:
    ctx = _load_theme_detail(theme_id)
    return templates.TemplateResponse(request, "prompts/theme.html", ctx)


def _render_card(prompt_id: str, request: Request) -> HTMLResponse:
    with session_scope() as session:
        prompt = session.get(Prompt, prompt_id)
        if not prompt:
            raise HTTPException(404)
        source = (
            session.get(ScrapedProduct, prompt.source_product_id)
            if prompt.source_product_id
            else None
        )
    return templates.TemplateResponse(
        request, "prompts/_card.html", {"prompt": prompt, "source": source}
    )


def _set_status(prompt_id: str, status: str, request: Request) -> HTMLResponse:
    if status not in ("approved", "rejected", "pending_review"):
        raise HTTPException(400, "invalid status")
    with session_scope() as session:
        prompt = session.get(Prompt, prompt_id)
        if not prompt:
            raise HTTPException(404)
        prompt.status = status
        prompt.reviewed_at = utcnow() if status != "pending_review" else None
    return _render_card(prompt_id, request)


@router.post("/{prompt_id}/approve", response_class=HTMLResponse)
def approve(prompt_id: str, request: Request) -> HTMLResponse:
    return _set_status(prompt_id, "approved", request)


@router.post("/{prompt_id}/reject", response_class=HTMLResponse)
def reject(prompt_id: str, request: Request) -> HTMLResponse:
    return _set_status(prompt_id, "rejected", request)


@router.post("/{prompt_id}/pending", response_class=HTMLResponse)
def pending(prompt_id: str, request: Request) -> HTMLResponse:
    return _set_status(prompt_id, "pending_review", request)


@router.post("/{prompt_id}/edit", response_class=HTMLResponse)
def edit(
    prompt_id: str,
    request: Request,
    prompt_text: Annotated[str, Form()],
) -> HTMLResponse:
    text = prompt_text.strip()
    if not text:
        raise HTTPException(400, "prompt_text must not be empty")
    with session_scope() as session:
        prompt = session.get(Prompt, prompt_id)
        if not prompt:
            raise HTTPException(404)
        prompt.prompt_text = text
    return _render_card(prompt_id, request)


@router.post("/{prompt_id}/regen-source", response_class=RedirectResponse)
def regen_source(prompt_id: str) -> RedirectResponse:
    """Drop all prompts from this prompt's source product within its theme.

    The next `pod gem run` will see <4 prompts for that source and re-process.
    """
    with session_scope() as session:
        prompt = session.get(Prompt, prompt_id)
        if not prompt:
            raise HTTPException(404)
        theme_id = prompt.theme_id
        source_id = prompt.source_product_id
        if not theme_id or not source_id:
            raise HTTPException(400, "prompt is missing theme or source")
        session.execute(
            delete(Prompt).where(
                Prompt.theme_id == theme_id,
                Prompt.source_product_id == source_id,
            )
        )
    # 303 = see-other so a POST → GET round-trip works in the browser.
    return RedirectResponse(url=f"/prompts/{theme_id}", status_code=303)


@router.post(
    "/theme/{theme_id}/source/{source_id}/approve-all", response_class=RedirectResponse
)
def approve_all_in_source(theme_id: str, source_id: str) -> RedirectResponse:
    """Bulk-approve all pending prompts from one source within a theme."""
    with session_scope() as session:
        prompts = list(
            session.scalars(
                select(Prompt).where(
                    Prompt.theme_id == theme_id,
                    Prompt.source_product_id == source_id,
                )
            )
        )
        if not prompts:
            raise HTTPException(404)
        now = utcnow()
        for p in prompts:
            if p.status != "rejected":  # don't clobber explicit rejects
                p.status = "approved"
                p.reviewed_at = now
    return RedirectResponse(url=f"/prompts/{theme_id}", status_code=303)
