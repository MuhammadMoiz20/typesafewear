"""`pod gem` — drive the Gemini Gem to extract prompts from representative images."""

from __future__ import annotations

import typer

from pod.browser.gemini_gem import run_gem
from pod.config import settings

app = typer.Typer(help="Gemini Gem prompt extraction.", no_args_is_help=True)


@app.command("run")
def cmd_run(
    account: str = typer.Option("gemini_1", "--account", help="Browser profile name."),
    max_products: int = typer.Option(
        None, "--max", help="Cap on representative products to process this run."
    ),
) -> None:
    """Process representatives of reviewed themes; write `prompts` rows."""
    if not settings.gemini_gem_url:
        raise typer.BadParameter("GEMINI_GEM_URL not set in .env")
    stats = run_gem(account=account, max_products=max_products)
    typer.echo(stats)
    if stats.auth_needed:
        raise typer.Exit(code=2)
