"""`pod workers` — spawn worker processes."""

from __future__ import annotations

import typer

from pod.config import settings
from pod.workers.runner import run_pool

app = typer.Typer(help="Run worker processes.", no_args_is_help=True)


@app.command("run")
def cmd_run(
    accounts: str = typer.Option(
        None,
        "--accounts",
        help="Comma-separated account names. Defaults to GEMINI_ACCOUNTS from .env.",
    ),
) -> None:
    """Spawn one Gem worker process per account and wait for them.

    Each worker drives its own persistent browser profile under
    data/browser_profiles/{account}/. Ctrl-C propagates cleanly.
    """
    if accounts:
        account_list = [a.strip() for a in accounts.split(",") if a.strip()]
    else:
        account_list = list(settings.gemini_accounts)
    if not account_list:
        raise typer.BadParameter("no accounts configured")
    typer.echo(f"spawning {len(account_list)} workers: {account_list}")
    code = run_pool(account_list)
    raise typer.Exit(code=code)
