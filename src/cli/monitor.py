"""CLI: pod monitor — periodic alerts loop."""

from __future__ import annotations

import typer

from pod.monitoring.alerts import run_loop

app = typer.Typer(help="Alerts and monitoring.", no_args_is_help=True)


@app.command("run")
def cmd_run(
    interval: int = typer.Option(60, "--interval", help="Seconds between checks"),
) -> None:
    """Run the alerts loop in the foreground."""
    run_loop(interval_seconds=interval)
