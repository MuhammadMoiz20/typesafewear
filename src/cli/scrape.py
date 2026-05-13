"""`pod scrape` sub-app — Apify ingest commands."""

from __future__ import annotations

from pathlib import Path

import typer

from pod.logging import get_logger
from pod.scraping.apify_client import load_fixture
from pod.scraping.etsy import DEFAULT_SORT, load_queries, scrape_queries, scrape_query
from pod.scraping.ingest import ingest_records

app = typer.Typer(help="Scrape source platforms.", no_args_is_help=True)
_log = get_logger(__name__)


@app.command("etsy")
def scrape_etsy(
    query: str = typer.Option(
        None, "--query", "-q", help="Single search query. Mutually exclusive with --queries-file."
    ),
    queries_file: Path = typer.Option(
        Path("config/etsy_queries.txt"),
        "--queries-file",
        help="File with one query per line (# comments allowed).",
    ),
    max_items: int = typer.Option(
        100, "--max", help="Max items per query (or total for a single --query)."
    ),
    sort: str = typer.Option(
        DEFAULT_SORT,
        "--sort",
        help="Etsy sort order: highest_reviews | most_relevant | most_recent | price_asc | price_desc",
    ),
) -> None:
    """Scrape Etsy via headed Playwright. Persistent browser profile under data/browser_profiles/etsy."""
    if query:
        records = scrape_query(query, max_items=max_items, sort=sort)
    else:
        if not queries_file.exists():
            raise typer.BadParameter(f"queries file not found: {queries_file}")
        queries = load_queries(queries_file)
        if not queries:
            raise typer.BadParameter(f"no queries in {queries_file}")
        typer.echo(f"scraping {len(queries)} queries × {max_items} items each")
        records = scrape_queries(queries, per_query_max=max_items, sort=sort)

    stats = ingest_records("etsy", records)
    typer.echo(stats)


@app.command("fixture")
def scrape_fixture(
    platform: str = typer.Argument(..., help="etsy | amazon"),
    path: Path = typer.Argument(..., exists=True, readable=True, help="JSON fixture path."),
) -> None:
    """Ingest a local JSON fixture (no network). Useful for offline dev + testing."""
    stats = ingest_records(platform, load_fixture(path))
    typer.echo(stats)
