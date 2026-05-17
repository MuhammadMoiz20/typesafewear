# Claude Code notes — pod-pipeline

In-repo working notes for Claude Code. Read this first before changing anything.
This file is for the agent; user-facing docs live in `README.md`.

## What this project is

POD (print-on-demand) design automation pipeline for a solo-operator t-shirt
business. Pipeline: scrape → cluster → prompt-via-Gemini-Gem → image-generate →
operator review → upload to Google Drive. Multi-day batch runs; reliability >
throughput.

## Locked decisions — DO NOT relitigate

These were settled in the original spec. If a future change request conflicts,
surface the conflict explicitly, don't silently revise.

- **AI inference via browser automation only.** No paid Gemini/OpenAI APIs.
  User has Claude Max → use the Anthropic Agent SDK (`claude-agent-sdk`) for
  judgment tasks (theme naming, quality classification, browser recovery
  supervisor).
- **`rebrowser-playwright`**, not vanilla Playwright. Headed, not headless.
  Persistent `user_data_dir` per account.
- **SQLite + WAL** is the queue. No Celery / Redis / Postgres. Workers are
  separate processes pulling from the `jobs` table by `idempotency_key`.
- **HTMX + FastAPI + Tailwind + Alpine** for the dashboard. Not Next.js.
- **Etsy** scraped via headed `rebrowser-playwright` (no API key). Query list
  lives at `config/etsy_queries.txt`. **Amazon** intentionally not implemented
  yet — bot detection makes DIY too costly; revisit Apify if/when needed.
  **Reddit** planned next via PRAW (free API, no scraping).
- **Google Drive** for output. Folder structure: `/POD_Designs/{theme}/{design_id}/`.
- **Vectorization** is a separate manual step. Don't wire it into the main loop.

The "What NOT to Do" list in the original spec is normative.

## Phase status

Phases must be completed sequentially. After each phase, demo and wait for
operator confirmation before starting the next.

- [x] **Phase 1** — scaffold, config, schema, Alembic, CLI, ntfy, structlog.
- [x] **Phase 2** — Apify scraping (real + fixture mode) + pHash dedup + thumbnails.
- [x] **Phase 3** — CLIP (ViT-B-32/MPS) + HDBSCAN/KMeans clustering + Agent SDK theme naming (with graceful fallback).
- [x] **Phase 4** — Dashboard `/clusters` review UI: rename, bucket, rep-select (≤3), approve, merge, filter.
- [x] **Phase 5** — Gemini Gem worker (single account). Parser tested against real sample. Browser flow written but unverified — selectors will need refinement on first live run.
- [x] **Phase 6** — `/prompts` review UI: theme index with X/10 progress, theme detail grouped by source (3 sources × 4 variations), approve/reject/edit (inline textarea, HTMX) / regenerate-source / bulk approve-all-in-source.
- [x] **Phase 7** — Job queue orchestrator on the `jobs` table (atomic claim via BEGIN EXCLUSIVE, heartbeats, reap-stale), multi-process worker runner (`mp.Process`, `spawn`, signal propagation), Agent SDK supervisor with budget (≤5/hr/worker) + heuristic fallback, CLI: `pod queue {status,enqueue-gem,reap}` + `pod workers run`.
- [x] **Phase 8** — Nano Banana (gemini.google.com) + ChatGPT Image 2 (chatgpt.com) generation workers. Generic `run_generation_worker` parametrized by session factory; `enqueue_generate(model=None)`; runner spawns pools per `NANO_BANANA_ACCOUNTS` and `CHATGPT_ACCOUNTS`. **Operator demo deferred per direct override; selectors unverified against live UIs.**
- [x] **Phase 9** — Quality classifier (Agent SDK, single-image streaming, never-raises contract). `classify_quality` worker auto-enqueued on Design insert. `/designs` review UI grouped by prompt, color-graded quality badges, Alpine client-side filters; approve/reject/pending/regenerate endpoints; approve auto-enqueues `drive_upload`.
- [x] **Phase 10** — `DriveClient` with folder cache + replace-on-upload. `drive_upload` worker with HttpError classification (5xx retry, 401/403 terminal+notify, 4xx terminal). Theme-complete ntfy fires when last `pending`/`in_progress` job for the theme drains.
- [x] **Phase 11** — `/jobs` view with status/type/account/q filters + status stats strip. `/workers` view with HTMX 5s polling, >5min stale flagging. `pod monitor run` alerts loop (stale workers w/ 1h suppression, terminal failures w/ once-per-job).
- [x] **Phase 12** — Deploy docs (`docs/deploy-mac-studio.md`), launchd plists (`ops/launchd/com.podpipeline.{workers,dashboard,monitor}.plist`), dry-run runbook (`docs/dry-run-5-themes.md`). **Actual Mac Studio install + dry run pending operator.**

## Architectural rules to follow when writing code

1. **Every unit of work is a `Job` row.** Workers claim by `idempotency_key`.
   Idempotency-key shapes are documented in the original spec (`embed:{pid}`,
   `gem_extract:{pid}`, `generate:{prompt_id}:{model}`, `classify:{design_id}`,
   `drive_upload:{design_id}`).
2. **All long-running operations must be resumable.** If killed mid-run, the
   next start should pick up exactly where it left off. Test by literally
   killing the process.
3. **Primary keys are uuid7 strings** (`uuid7` package). Sortable, no central
   counter, indexable.
4. **Image storage paths are stored relative to `DATA_DIR`** in the DB. Never
   absolute paths.
5. **Dedup with pHash (`imagehash`)** at scrape time. Store hash in
   `image_hash` column; uniqueness is best-effort (near-duplicates allowed
   but flagged).
6. **Worker heartbeat every N seconds.** If a worker's heartbeat is >5min
   stale, its in-progress job is reclaimable.
7. **Notifications via `pod.notify.ntfy.notify(title, message)`** for:
   worker death, auth-needed, batch completion, supervisor escalation.
   Notifications are best-effort; never raise from notify failures.
8. **Logs are structured.** `structlog` is configured globally; use
   `get_logger(__name__)` and log key/value pairs, not f-strings.
9. **No CSS-class selectors against Google/OpenAI UIs.** Use `get_by_role`,
   `get_by_text`, `get_by_label`. Class names get obfuscated and change.
10. **Screenshot on every browser failure** to
    `data/debug/screenshots/{ts}_{worker}_{error}.png`. Include path in
    `jobs.last_error`.

## Tech stack pins

- Python **3.11+** (CI/prod is whatever uv resolves; dev env was 3.14 at scaffold
  time, but the project pins `>=3.11`).
- SQLAlchemy **2.0 sync** + Alembic. (Async was considered; rejected because
  workers are multi-process and SQLite doesn't benefit.)
- Heavy ML / browser deps are **optional extras**: `uv sync --extra ml`,
  `uv sync --extra browser`. Don't move them into core deps — keeps Phase 1
  install <30s.
- `pydantic-settings` reads from `.env`. CSV-list fields use
  `Annotated[list[str], NoDecode]` + a `field_validator("...", mode="before")`
  to split — pydantic-settings tries JSON-parse otherwise.

## SQLite quirks worth remembering

- WAL mode is set in `pod.db.engine` via a `connect` event listener. Don't
  remove it — multi-process readers/writers depend on it.
- `PRAGMA foreign_keys=ON` is also set per-connection. Foreign keys are NOT
  on by default in SQLite.
- Three sibling files exist when WAL is active: `pipeline.db`, `pipeline.db-wal`,
  `pipeline.db-shm`. `pod db reset` cleans all three.

## CLI conventions

- `uv run pod ...` is the canonical entrypoint. Don't add bare scripts that
  bypass it.
- Destructive commands require `--yes` to skip the confirmation prompt
  (`pod db reset` is the current example).
- Each phase registers its sub-app via `app.add_typer(...)` in
  `src/cli/main.py`. Keep sub-apps in their own modules once they exceed
  ~50 lines.

## Open questions (resolve before Phase 5)

1. Does the existing Gem handle text-only prompts, or is a second Gem needed?
   (Schema supports both via `GEMINI_GEM_URL_TEXT_ONLY`.)
2. Which specific Apify actors for Amazon / Etsy?
3. Which ChatGPT image model — GPT-4o, GPT-5, DALL·E 3?
4. Confirm Drive folder structure `/POD_Designs/{theme_name}/{design_id}/`.
5. Operator review pacing: batch ("all themes ready") vs rolling?

## Things to NOT do

- Don't add auth / multi-tenancy. Single operator.
- Don't introduce new top-level dirs without updating `README.md` + this file.
- Don't run AI inference via direct paid API even "just for a test".
- Don't write to the DB outside `session_scope()` / the repository layer.
- Don't `wait_for_selector` without a timeout in browser code.
- Don't catch exceptions just to log-and-continue — let jobs fail and use the
  `attempts` / `last_error` / `needs_retry` machinery instead.
- Don't add comments that just restate what the code does. WHY-only.

## Phase 2–4 gotchas captured during build

- **pHash on uniform-color images collapses to the same hash.** Tests must use
  noise/real images. `imagehash.phash` is DCT-based and pure colors have no
  high-frequency content.
- **Starlette `TemplateResponse` signature changed.** New form is
  `templates.TemplateResponse(request, name, ctx)`. The old kwarg form silently
  triggers an unhashable-dict cache-key crash inside Jinja2 on 3.14.
- **`apify-client` lazy import.** The Apify SDK pulls in heavy transitive deps;
  `pod.scraping.apify_client` imports it inside `run_actor` so fixture-mode
  ingest works even on a slimmed-down env.
- **Agent SDK multimodal input** requires the streaming-format prompt
  (`AsyncIterable[dict]`) — the simple `prompt: str` API can't carry image
  blocks. See `pod/clustering/theme_naming.py::_query_sdk`.
- **CLIP weights** (~600 MB) download to `~/.cache/huggingface/` on first
  `pod cluster embed`. Subsequent runs are instant. MPS is auto-detected.
- **SQLAlchemy merge ordering.** When re-pointing a child row's FK and then
  deleting the parent, flush between the two — otherwise SQLAlchemy thinks
  the cascade is trying to NULL a primary-key column. See `routes/clusters.py
  ::merge_themes`.
- **HDBSCAN under-fit fallback.** On <40 items (or whenever HDBSCAN produces
  fewer than `min_clusters` clusters), `cluster_embeddings` falls back to
  KMeans with `k=target_clusters`. Don't remove this — operator volume will
  vary widely as they scrape more.

## Phase 7 gotchas captured during build

- **SQLAlchemy session autobegin uses DEFERRED transactions**, which let two
  workers race past the SELECT before either UPDATE lands — silently broke
  claim atomicity. Fix: bypass the session for `claim_next` and use
  `engine.connect().execution_options(isolation_level="SERIALIZABLE")`, plus
  an engine-level `begin` event listener that issues `BEGIN EXCLUSIVE` when
  that isolation level is set. Also requires setting `dbapi_conn.isolation_level
  = None` in the `connect` event — otherwise the Python `sqlite3` driver
  implicitly begins DEFERRED before our explicit BEGIN. See
  `pod/db/engine.py` and `pod/queue/orchestrator.py::claim_next`.
- **The `worker_heartbeats` table holds one current_job_id per worker.**
  Real workers must call `complete()`/`fail()`/`skip()` before claiming the
  next job; otherwise the second claim overwrites the link and the first
  job looks orphaned to `reap_stale`. The worker loop in `gem_worker.py`
  enforces this — don't bypass it.
- **Multiprocessing must use the `spawn` context** (`mp.get_context("spawn")`)
  for Playwright workers. Forked processes inherit the parent's pyobjc /
  Cocoa state on macOS and crash on first browser-launch attempt.
- **Heartbeats run on a background thread** so Playwright blocking calls
  don't starve the heartbeat. The thread is daemon=True; it exits when the
  process does.
- **Supervisor budget is in-memory per process**, intentionally — workers
  don't share budget. With 3 Gemini workers, that's effectively 15
  supervisor calls per hour pipeline-wide, which is the spec's ceiling
  expressed as "≤5 per worker".

## Commands cheat sheet

```bash
uv sync                          # base deps
uv sync --extra ml               # add Phase 3 ML deps
uv sync --extra browser          # add Phase 5+ browser deps
uv run pod db init               # apply migrations
uv run pod db migrate -m "msg"   # autogenerate + upgrade
uv run pod db reset --yes        # wipe + rebuild
uv run pod notify-test           # ntfy smoke test
uv run pod scrape apify amazon -q "developer tee" --max 50
uv run pod scrape fixture amazon path/to/fixture.json
uv run pod cluster embed         # CLIP-embed any unembedded products
uv run pod cluster run --no-naming --target 100
uv run pod dashboard --port 8000 # http://127.0.0.1:8000/clusters
uv run pod queue enqueue-gem     # enqueue gem_extract jobs for reviewed reps
uv run pod queue status          # show queue counts
uv run pod queue reap            # reset jobs with dead workers
uv run pod workers run           # spawn one worker per account in GEMINI_ACCOUNTS
uv run mypy --strict src/pod     # type-check
uv run pytest                    # tests
```
