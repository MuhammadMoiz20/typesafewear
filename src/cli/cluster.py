"""`pod cluster` sub-app."""

from __future__ import annotations

import typer

from pod.clustering.embeddings import embed_all_pending
from pod.clustering.run import run_clustering
from pod.db.engine import session_scope
from pod.db.models import Theme

app = typer.Typer(help="Embed and cluster scraped products into themes.", no_args_is_help=True)


@app.command("embed")
def cmd_embed(
    force: bool = typer.Option(False, "--force", help="Re-embed products that already have rows."),
    batch_size: int = typer.Option(32, "--batch-size"),
) -> None:
    """Compute CLIP embeddings for scraped products missing them."""
    stats = embed_all_pending(force=force, batch_size=batch_size)
    typer.echo(stats)


@app.command("run")
def cmd_run(
    target: int = typer.Option(100, "--target", help="Target cluster count for KMeans fallback."),
    no_naming: bool = typer.Option(False, "--no-naming", help="Skip Agent SDK theme naming."),
    force_reembed: bool = typer.Option(False, "--force-reembed"),
) -> None:
    """Embed pending + cluster + name themes."""
    with session_scope() as s:
        if s.query(Theme).filter(Theme.reviewed).count() > 0:
            confirm = typer.confirm(
                "Reviewed themes exist. Re-clustering will erase their names. Continue?"
            )
            if not confirm:
                raise typer.Exit(code=1)
    stats = run_clustering(
        target_clusters=target, do_naming=not no_naming, force_reembed=force_reembed
    )
    typer.echo(stats)
