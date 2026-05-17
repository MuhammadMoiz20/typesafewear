"""Typer CLI entrypoint.

Phase 1 commands: db (init/migrate/reset), version, notify-test.
Later phases register new sub-apps (scrape, cluster, run-workers, dashboard).
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import typer

from pod import __version__
from pod.config import settings
from pod.logging import configure_logging, get_logger
from pod.notify.ntfy import notify

from cli.cluster import app as cluster_app
from cli.gem import app as gem_app
from cli.monitor import app as monitor_app
from cli.queue import app as queue_app
from cli.scrape import app as scrape_app
from cli.workers import app as workers_app

app = typer.Typer(help="POD design automation pipeline CLI.", no_args_is_help=True)
db_app = typer.Typer(help="Database commands.", no_args_is_help=True)
app.add_typer(db_app, name="db")
app.add_typer(scrape_app, name="scrape")
app.add_typer(cluster_app, name="cluster")
app.add_typer(gem_app, name="gem")
app.add_typer(queue_app, name="queue")
app.add_typer(workers_app, name="workers")
app.add_typer(monitor_app, name="monitor")


def _alembic(*args: str) -> int:
    cmd = ["alembic", *args]
    return subprocess.call(cmd)


@app.callback()
def _root() -> None:
    configure_logging()


@app.command()
def version() -> None:
    """Print the package version."""
    typer.echo(__version__)


@app.command()
def dashboard(
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(8000, "--port"),
    reload: bool = typer.Option(False, "--reload", help="Auto-reload on code changes."),
) -> None:
    """Run the FastAPI dashboard."""
    import uvicorn

    uvicorn.run("pod.dashboard.app:app", host=host, port=port, reload=reload)


@app.command("notify-test")
def notify_test(
    message: str = typer.Option("Test notification from pod CLI.", help="Message body."),
) -> None:
    """Fire a test ntfy.sh notification using the configured topic."""
    if not settings.ntfy_topic:
        typer.secho(
            "NTFY_TOPIC not set in .env — skipping.",
            fg=typer.colors.YELLOW,
        )
        raise typer.Exit(code=1)
    ok = notify("pod test", message)
    if not ok:
        typer.secho("Notification failed (see logs).", fg=typer.colors.RED)
        raise typer.Exit(code=1)
    typer.secho(f"Sent to topic '{settings.ntfy_topic}'.", fg=typer.colors.GREEN)


@db_app.command("init")
def db_init() -> None:
    """Create the database file and apply all migrations."""
    log = get_logger(__name__)
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    rc = _alembic("upgrade", "head")
    if rc != 0:
        log.error("db.init.failed", rc=rc)
        raise typer.Exit(code=rc)
    log.info("db.init.ok", db_path=str(settings.db_path))
    typer.secho(f"Database ready at {settings.db_path}", fg=typer.colors.GREEN)


@db_app.command("migrate")
def db_migrate(
    message: str = typer.Option(None, "-m", "--message", help="Migration message."),
    autogenerate: bool = typer.Option(
        True, "--autogenerate/--no-autogenerate", help="Autogenerate from models."
    ),
    revision: str | None = typer.Option(
        None, "--revision", help="Upgrade to a specific revision (skip generation)."
    ),
) -> None:
    """Generate a new migration revision and/or upgrade to head.

    With `--revision`, only runs `alembic upgrade <rev>` (no generation).
    Otherwise: generates a revision (if `--autogenerate`) then upgrades to head.
    """
    if revision:
        rc = _alembic("upgrade", revision)
        raise typer.Exit(code=rc)

    if autogenerate:
        if not message:
            typer.secho("Provide -m <message> when autogenerating.", fg=typer.colors.RED)
            raise typer.Exit(code=2)
        rc = _alembic("revision", "--autogenerate", "-m", message)
        if rc != 0:
            raise typer.Exit(code=rc)
    rc = _alembic("upgrade", "head")
    raise typer.Exit(code=rc)


@db_app.command("reset")
def db_reset(
    yes: bool = typer.Option(False, "--yes", help="Skip confirmation."),
) -> None:
    """Delete the SQLite DB file and re-init. DESTRUCTIVE."""
    if not yes:
        confirm = typer.confirm(
            f"Delete {settings.db_path} and re-init? This wipes ALL pipeline data."
        )
        if not confirm:
            raise typer.Exit(code=1)
    for suffix in ("", "-journal", "-wal", "-shm"):
        p = Path(str(settings.db_path) + suffix)
        if p.exists():
            p.unlink()
            typer.echo(f"removed {p}")
    db_init()


@db_app.command("status")
def db_status() -> None:
    """Show current alembic revision."""
    rc = _alembic("current")
    raise typer.Exit(code=rc)


def main() -> None:
    if shutil.which("alembic") is None:
        sys.stderr.write("alembic not found on PATH — run `uv sync` first.\n")
    app()


if __name__ == "__main__":
    main()
