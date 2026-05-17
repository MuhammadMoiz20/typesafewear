"""`pod workers` — spawn worker processes."""

from __future__ import annotations

import typer

from pod.workers.runner import build_specs_from_settings, run_pool

app = typer.Typer(help="Run worker processes.", no_args_is_help=True)


@app.command("run")
def cmd_run() -> None:
    """Spawn one worker process per configured account across all kinds.

    Accounts come from settings: GEMINI_ACCOUNTS, NANO_BANANA_ACCOUNTS,
    CHATGPT_ACCOUNTS. Each worker drives its own persistent browser profile
    under data/browser_profiles/{account}/. Ctrl-C propagates cleanly.
    """
    specs = build_specs_from_settings()
    if not specs:
        raise typer.BadParameter("no worker accounts configured")
    typer.echo(
        f"spawning {len(specs)} workers: "
        + ", ".join(f"{s.kind}:{s.account}" for s in specs)
    )
    code = run_pool(specs)
    raise typer.Exit(code=code)
