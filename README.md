# pod-pipeline

POD design automation pipeline: scrape top-performing designs → cluster into themes →
generate prompts via Gemini Gem → fan out to image-gen models → operator review →
upload approved designs to Google Drive.

Single-operator internal tool. See the full architecture spec in conversation history
(or `docs/spec.md` once added). Local-first; runs on macOS (Mac Studio for production).

## Setup

Requires `uv` and Python 3.11+.

```bash
uv sync                  # install runtime + dev deps
cp .env.example .env     # fill in tokens / paths as you reach each phase
uv run pod db init       # create data/pipeline.db with full schema
```

Optional dep groups (installed as needed in later phases):

```bash
uv sync --extra ml       # torch, open-clip, hdbscan (Phase 3)
uv sync --extra browser  # rebrowser-playwright (Phase 5+)
```

## CLI

```bash
uv run pod --help
uv run pod version
uv run pod db init              # apply migrations
uv run pod db migrate -m "..."  # autogenerate revision + upgrade
uv run pod db status            # show current revision
uv run pod db reset --yes       # DESTRUCTIVE — wipe & rebuild local DB
uv run pod notify-test          # fire a test ntfy.sh notification
```

## Project Layout

```
src/
├── pod/                  # library code
│   ├── config.py         # pydantic-settings, .env
│   ├── logging.py        # structlog → JSON + console
│   ├── db/               # SQLAlchemy models, engine, Alembic migrations
│   ├── queue/            # job orchestrator (Phase 2+)
│   ├── scraping/         # Apify integrations (Phase 2)
│   ├── clustering/       # CLIP + HDBSCAN (Phase 3)
│   ├── browser/          # rebrowser-playwright flows (Phase 5+)
│   ├── workers/          # per-account worker processes
│   ├── drive/            # Google Drive uploads (Phase 10)
│   ├── quality/          # Agent SDK image classifier (Phase 9)
│   ├── dashboard/        # FastAPI + HTMX UI (Phase 4+)
│   └── notify/           # ntfy.sh push
└── cli/                  # Typer entrypoint → `pod` command
data/                     # gitignored: DB, images, browser profiles, logs
```

## Logs

`data/logs/pipeline.jsonl` — JSON, rotated daily, 14-day retention. Tail with `jq`:

```bash
tail -f data/logs/pipeline.jsonl | jq .
```

## Status

**Phase 1 complete** — scaffold, config, schema, migrations, CLI, ntfy, logging.
See `CLAUDE.md` for in-repo notes used by Claude Code.
