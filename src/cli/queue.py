"""`pod queue` — inspect / manage the jobs table."""

from __future__ import annotations

import typer

from pod.queue.enqueue import enqueue_gem_extract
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


@app.command("reap")
def cmd_reap() -> None:
    """Reset in-progress jobs whose worker is dead back to pending."""
    n = reap_stale()
    typer.echo(f"reaped {n} stale jobs")
