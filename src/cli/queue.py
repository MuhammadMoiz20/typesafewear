"""`pod queue` — inspect / manage the jobs table."""

from __future__ import annotations

import typer

from pod.queue.enqueue import GENERATION_MODELS, enqueue_gem_extract, enqueue_generate
from pod.queue.orchestrator import reap_stale, stats

app = typer.Typer(help="Job queue management.", no_args_is_help=True)


@app.command("status")
def cmd_status() -> None:
    """Show job-queue counts grouped by status."""
    s = stats()
    typer.echo(s)


@app.command("enqueue-gem")
def cmd_enqueue_gem() -> None:
    """Enqueue gem_extract jobs for representatives of reviewed themes."""
    out = enqueue_gem_extract()
    typer.echo(out)


@app.command("enqueue-generate")
def cmd_enqueue_generate(
    model: str | None = typer.Option(
        None,
        "--model",
        help=f"Restrict to one model. Choices: {', '.join(GENERATION_MODELS)}.",
    ),
) -> None:
    """Enqueue generate jobs for approved prompts (one per (prompt, model))."""
    if model is not None and model not in GENERATION_MODELS:
        raise typer.BadParameter(
            f"unknown model {model!r}; choose from {GENERATION_MODELS}"
        )
    out = enqueue_generate(model=model)
    typer.echo(out)


@app.command("reap")
def cmd_reap() -> None:
    """Reset in-progress jobs whose worker is dead back to pending."""
    n = reap_stale()
    typer.echo(f"reaped {n} stale jobs")
