"""`/clusters` routes — grid view + HTMX detail/edit/merge actions."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import delete, func, select

from pod.db.engine import session_scope
from pod.db.models import ScrapedProduct, Theme, ThemeAssignment, utcnow

router = APIRouter(prefix="/clusters", tags=["clusters"])

from pod.dashboard.templating import templates


def _theme_card_ctx(theme: Theme, members: list[ScrapedProduct],
                    rep_ids: set[str]) -> dict[str, object]:
    return {
        "theme": theme,
        "members": members,
        "rep_ids": rep_ids,
        "member_count": len(members),
    }


def _load_theme_grid(filter_reviewed: str | None) -> list[dict[str, object]]:
    """Load all themes + up to 9 sample products each."""
    out: list[dict[str, object]] = []
    with session_scope() as session:
        q = select(Theme).order_by(Theme.cluster_label)
        if filter_reviewed == "yes":
            q = q.where(Theme.reviewed.is_(True))
        elif filter_reviewed == "no":
            q = q.where(Theme.reviewed.is_(False))
        themes = list(session.scalars(q))
        for theme in themes:
            # Representatives first, then fill from other members.
            assignments = list(
                session.scalars(
                    select(ThemeAssignment)
                    .where(ThemeAssignment.theme_id == theme.id)
                    .order_by(ThemeAssignment.is_representative.desc())
                )
            )
            member_ids = [a.product_id for a in assignments[:9]]
            rep_ids = {a.product_id for a in assignments if a.is_representative}
            if not member_ids:
                out.append(_theme_card_ctx(theme, [], set()))
                continue
            products = {
                p.id: p
                for p in session.scalars(
                    select(ScrapedProduct).where(ScrapedProduct.id.in_(member_ids))
                )
            }
            ordered = [products[i] for i in member_ids if i in products]
            out.append(_theme_card_ctx(theme, ordered, rep_ids))
    return out


@router.get("", response_class=HTMLResponse)
def clusters_index(
    request: Request,
    filter: Annotated[str | None, Query()] = None,
) -> HTMLResponse:
    grid = _load_theme_grid(filter)
    with session_scope() as session:
        total = session.scalar(select(func.count()).select_from(Theme)) or 0
        reviewed = (
            session.scalar(
                select(func.count()).select_from(Theme).where(Theme.reviewed.is_(True))
            )
            or 0
        )
    return templates.TemplateResponse(
        request,
        "clusters/index.html",
        {
            "grid": grid,
            "total": total,
            "reviewed": reviewed,
            "filter": filter,
        },
    )


def _render_card(theme_id: str, request: Request) -> HTMLResponse:
    """Re-render a single theme card after an HTMX action."""
    with session_scope() as session:
        theme = session.get(Theme, theme_id)
        if not theme:
            raise HTTPException(404)
        assignments = list(
            session.scalars(
                select(ThemeAssignment)
                .where(ThemeAssignment.theme_id == theme_id)
                .order_by(ThemeAssignment.is_representative.desc())
            )
        )
        member_ids = [a.product_id for a in assignments[:9]]
        rep_ids = {a.product_id for a in assignments if a.is_representative}
        products = {
            p.id: p
            for p in session.scalars(
                select(ScrapedProduct).where(ScrapedProduct.id.in_(member_ids))
            )
        } if member_ids else {}
        ordered = [products[i] for i in member_ids if i in products]
        ctx = _theme_card_ctx(theme, ordered, rep_ids)
    return templates.TemplateResponse(request, "clusters/_card.html", ctx)


@router.post("/{theme_id}/rename", response_class=HTMLResponse)
def rename_theme(
    theme_id: str,
    request: Request,
    name: Annotated[str, Form()],
    description: Annotated[str, Form()] = "",
) -> HTMLResponse:
    with session_scope() as session:
        theme = session.get(Theme, theme_id)
        if not theme:
            raise HTTPException(404)
        theme.name = name.strip() or theme.name
        theme.description = description.strip() or theme.description
    return _render_card(theme_id, request)


@router.post("/{theme_id}/bucket", response_class=HTMLResponse)
def set_bucket(
    theme_id: str,
    request: Request,
    bucket: Annotated[str, Form()],
) -> HTMLResponse:
    if bucket not in ("graphics_plus_text", "text_only"):
        raise HTTPException(400, "invalid bucket")
    with session_scope() as session:
        theme = session.get(Theme, theme_id)
        if not theme:
            raise HTTPException(404)
        theme.bucket = bucket
    return _render_card(theme_id, request)


@router.post("/{theme_id}/approve", response_class=HTMLResponse)
def approve_theme(theme_id: str, request: Request) -> HTMLResponse:
    with session_scope() as session:
        theme = session.get(Theme, theme_id)
        if not theme:
            raise HTTPException(404)
        # Must have at least one representative selected.
        n_reps = (
            session.scalar(
                select(func.count())
                .select_from(ThemeAssignment)
                .where(
                    ThemeAssignment.theme_id == theme_id,
                    ThemeAssignment.is_representative.is_(True),
                )
            )
            or 0
        )
        if n_reps == 0:
            raise HTTPException(400, "select at least one representative image first")
        theme.reviewed = True
    return _render_card(theme_id, request)


@router.post("/{theme_id}/unapprove", response_class=HTMLResponse)
def unapprove_theme(theme_id: str, request: Request) -> HTMLResponse:
    with session_scope() as session:
        theme = session.get(Theme, theme_id)
        if not theme:
            raise HTTPException(404)
        theme.reviewed = False
    return _render_card(theme_id, request)


@router.post("/{theme_id}/toggle-rep/{product_id}", response_class=HTMLResponse)
def toggle_rep(
    theme_id: str, product_id: str, request: Request
) -> HTMLResponse:
    with session_scope() as session:
        assignment = session.scalar(
            select(ThemeAssignment).where(
                ThemeAssignment.theme_id == theme_id,
                ThemeAssignment.product_id == product_id,
            )
        )
        if not assignment:
            raise HTTPException(404)
        # Cap reps at 3 — spec calls for ~3 representatives per theme.
        if not assignment.is_representative:
            current_reps = (
                session.scalar(
                    select(func.count())
                    .select_from(ThemeAssignment)
                    .where(
                        ThemeAssignment.theme_id == theme_id,
                        ThemeAssignment.is_representative.is_(True),
                    )
                )
                or 0
            )
            if current_reps >= 3:
                raise HTTPException(400, "max 3 representatives — deselect one first")
        assignment.is_representative = not assignment.is_representative
    return _render_card(theme_id, request)


@router.post("/merge", response_class=HTMLResponse)
def merge_themes(
    request: Request,
    source_id: Annotated[str, Form()],
    target_id: Annotated[str, Form()],
) -> HTMLResponse:
    """Move all assignments from source theme into target, delete source."""
    if source_id == target_id:
        raise HTTPException(400, "source and target must differ")
    with session_scope() as session:
        src = session.get(Theme, source_id)
        tgt = session.get(Theme, target_id)
        if not src or not tgt:
            raise HTTPException(404)
        # Re-point each source assignment to the target, dropping any rows
        # where the target already has the product.
        existing_targets = set(
            session.scalars(
                select(ThemeAssignment.product_id).where(
                    ThemeAssignment.theme_id == target_id
                )
            )
        )
        for a in list(
            session.scalars(
                select(ThemeAssignment).where(ThemeAssignment.theme_id == source_id)
            )
        ):
            if a.product_id in existing_targets:
                session.delete(a)
            else:
                a.theme_id = target_id
        session.flush()  # commit FK re-pointing before deleting the source theme
        session.delete(src)
    return _render_card(target_id, request)
