# Phases 8–12 Implementation Plan (Generation → Deploy)

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Each phase ends with a demo checkpoint — STOP and get operator confirmation before starting the next phase (per CLAUDE.md).

**Goal:** Take the pipeline from approved prompts → generated designs → quality-filtered → Drive-uploaded → observable → deployed on the Mac Studio with a 5-theme dry run.

**Architecture:** Reuse Phase 5/7 patterns exactly. Every new unit of work is a `Job` row with an idempotency key. Generation workers are headed `rebrowser-playwright` processes (one per account) mirroring `gem_worker.py`. The classifier is a pure-Python job worker (no browser) calling the Anthropic Agent SDK with image input. Drive upload runs as its own job type, triggered when a design's `status` transitions to `approved`. Dashboard gets `/designs`, `/workers`, `/jobs` routes following the existing HTMX+Tailwind+Alpine conventions.

**Tech Stack:** Existing — `rebrowser-playwright`, SQLAlchemy 2.0 sync, FastAPI+HTMX, `claude-agent-sdk`, `structlog`, `ntfy`. New deps: `google-api-python-client` + `google-auth` (Drive); no new ML deps (classifier reuses Agent SDK).

**Operator-confirmed decisions (2026-05-16):**
- Nano Banana = gemini.google.com image-gen surface, accessed via the same headed `rebrowser-playwright` pattern as the Phase 5 Gem worker; one persistent `user_data_dir` per account under `NANO_BANANA_ACCOUNTS` (CSV env).
- ChatGPT worker = "ChatGPT Image 2" (the current image model in chatgpt.com web UI); `CHATGPT_ACCOUNTS` CSV. Model identifier in the DB: `chatgpt_image_2`. Nano Banana model identifier: `nano_banana`.
- One `Design` row per `(prompt_id, model)`. Idempotency key: `generate:{prompt_id}:{model}`. So each approved prompt yields exactly 2 designs.
- Image path stored relative to `DATA_DIR` as `designs/{design_id}.png`.
- Operator approves designs one-by-one in `/designs`; Drive upload is auto-enqueued on approve.

---

## Phase 8 — Nano Banana + ChatGPT generation workers

### Task 8.1: Browser flow module for Nano Banana

**Files:**
- Create: `src/pod/browser/nano_banana.py`
- Create: `tests/browser/test_nano_banana_parser.py`
- Reference: `src/pod/browser/gemini_gem.py` (mirror its shape: `class NanoBananaSession` with `submit_prompt(prompt_text) -> Path` returning local image path)

**Step 1: Write failing parser test** — given a saved screenshot/HTML fixture of the Gemini image-gen output, assert we can locate the generated image element and extract its blob URL.

**Step 2: Run test, expect FAIL (no module).**

**Step 3: Implement `NanoBananaSession`** — persistent context, `get_by_role("textbox")` to type prompt, `get_by_role("button", name="Send")` to submit, `wait_for_selector` with explicit timeout on the generated image, screenshot-on-error per CLAUDE.md rule #10. NO css-class selectors (rule #9).

**Step 4: Tests pass.**

**Step 5: Commit** — `feat(browser): nano banana session flow`.

### Task 8.2: Generation job payload + enqueue helper

**Files:**
- Modify: `src/pod/queue/enqueue.py` — add `enqueue_generate(prompt_id, model)` returning `Job`.
- Test: `tests/queue/test_enqueue_generate.py`

**Steps (TDD):**
1. Test: enqueueing twice with same `(prompt_id, model)` raises uniqueness or returns existing job (mirror `enqueue_gem_extract` behavior).
2. Implement: idempotency_key = `f"generate:{prompt_id}:{model}"`, job_type = `"generate"`, payload = `{"prompt_id": ..., "model": "nano_banana"|"chatgpt"}`.
3. Commit — `feat(queue): generate job enqueue`.

### Task 8.3: Generic generation worker loop

**Files:**
- Create: `src/pod/workers/generation_worker.py` (parametrized by model name + session factory)
- Create: `tests/workers/test_generation_worker.py` (use a fake session that writes a fixture PNG)

**Steps:**
1. Test: worker claims a `generate` job, runs the session, writes `Design` row with `image_path` relative to `DATA_DIR`, status=`pending_review`, completes the job.
2. Test: on session exception, job moves to `failed` with `last_error` and screenshot path; `Design` row not created.
3. Implement, mirroring `gem_worker.py` exactly (heartbeat thread, complete-before-next-claim).
4. Commit — `feat(workers): generation worker loop`.

### Task 8.4: ChatGPT browser flow

**Files:**
- Create: `src/pod/browser/chatgpt_image.py`
- Test: `tests/browser/test_chatgpt_image_parser.py`

Same TDD shape as 8.1. Selectors via roles only.

### Task 8.5: Wire workers into `pod workers run`

**Files:**
- Modify: `src/pod/workers/runner.py`
- Modify: `src/cli/main.py` (or wherever `workers` typer is registered)
- Modify: `pod/config.py` — add `NANO_BANANA_ACCOUNTS`, `CHATGPT_ACCOUNTS` (CSV-list with the `NoDecode` + `field_validator` pattern called out in CLAUDE.md).

**Steps:**
1. Test: `runner` spawns the right number of processes when both account lists are populated (use `mp.get_context("spawn")` per Phase 7 gotcha).
2. Implement.
3. Commit — `feat(workers): run nano-banana and chatgpt pools`.

### Task 8.6: CLI — `pod queue enqueue-generate`

**Files:**
- Modify: `src/cli/queue.py` (or equivalent)
- Test: `tests/cli/test_queue_enqueue_generate.py`

Enqueues `generate` jobs for every approved `Prompt` × model. Supports `--model` flag and `--limit`.

### Task 8.7: Phase 8 demo checkpoint

Manual: run one account of each, generate 2 designs end-to-end. `pod queue status` should show 0 pending generate jobs. Inspect `data/designs/*.png`. STOP, demo to operator.

---

## Phase 9 — Quality classifier + `/designs` UI

### Task 9.1: Agent-SDK classifier function

**Files:**
- Create: `src/pod/quality/classifier.py` — `classify(image_path, prompt_text) -> tuple[float, str]` (score, notes)
- Test: `tests/quality/test_classifier.py` with a fake SDK transport (mirror `theme_naming.py`'s fake-transport pattern).

**Steps:**
1. Test: given a fake SDK reply `{"score": 0.82, "notes": "clean composition"}`, returns parsed tuple.
2. Test: malformed reply → returns `(0.0, "<parse_error>")` and does NOT raise (so job can still complete).
3. Implement: use streaming multimodal input per CLAUDE.md Phase 3 gotcha. Prompt asks for JSON with score 0–1 + short notes.
4. Commit.

### Task 9.2: `classify` job type + worker

**Files:**
- Modify: `src/pod/queue/enqueue.py` — `enqueue_classify(design_id)`, idempotency key `classify:{design_id}`.
- Create: `src/pod/workers/classifier_worker.py` (no browser, simple loop).
- Test: end-to-end with fake transport — claim job, write `quality_score` + `quality_notes` to `Design`, complete.

Auto-enqueue on `Design` insert in Task 8.3 (add a one-line call there once this exists — leave a TODO breadcrumb in 8.3).

### Task 9.3: `/designs` route

**Files:**
- Create: `src/pod/dashboard/routes/designs.py`
- Create: `src/pod/dashboard/templates/designs/index.html`, `detail.html`
- Modify: dashboard router include.
- Test: `tests/dashboard/test_designs_routes.py`

**UI behavior** (model after `/prompts`):
- Index: themes with pending_review design counts + quality-score histogram strip.
- Detail: grid of designs grouped by prompt, sorted by `quality_score desc`, with approve/reject/regenerate buttons (HTMX).
- Filter: min quality score slider (Alpine), model dropdown.
- Use `templates.TemplateResponse(request, name, ctx)` (Phase 2 gotcha).

**Steps per route:** failing test → minimal handler → template → passing test → commit.

### Task 9.4: Approve/reject endpoints

- POST `/designs/{id}/approve` — sets status, enqueues `drive_upload` job (Phase 10 stubs the worker; OK to enqueue against missing worker now).
- POST `/designs/{id}/reject` — sets status, no further action.
- POST `/designs/{id}/regenerate` — enqueues a new `generate` job with a fresh `design_id` suffix in the key (e.g. `generate:{prompt_id}:{model}:r{n}`).

### Task 9.5: Phase 9 demo checkpoint

Operator reviews ≥10 designs, approve/reject flows feel right. STOP.

---

## Phase 10 — Drive upload on approve

### Task 10.1: Drive client wrapper

**Files:**
- Create: `src/pod/drive/client.py` — `class DriveClient` with `ensure_folder(path) -> folder_id`, `upload(local_path, parent_folder_id, name) -> file_id`.
- Test: `tests/drive/test_client.py` with a mocked `googleapiclient.discovery.build`.
- Modify: `pyproject.toml` — add `google-api-python-client`, `google-auth`, `google-auth-oauthlib` as a new optional extra `drive`.
- Modify: `pod/config.py` — `GOOGLE_SERVICE_ACCOUNT_JSON` path setting.

**Steps:** TDD the folder-cache and upload-call shapes; commit.

### Task 10.2: `drive_upload` worker

**Files:**
- Create: `src/pod/workers/drive_worker.py`
- Test: `tests/workers/test_drive_worker.py`

**Steps:**
1. Test: claim job → call `ensure_folder("/POD_Designs/{theme_name}/{design_id}/")` → upload → write `drive_file_id` on `Design`.
2. Test: API 5xx → job fails with retry; permanent 4xx → marked `needs_retry=False`.
3. Implement; wire into `runner.py`.
4. Commit.

### Task 10.3: Notify on batch completion

Modify `drive_worker.py`: after completing an upload, if no `pending` generate/classify/drive jobs remain for that theme, fire `notify("Theme ready", theme_name)` (best-effort per rule #7).

### Task 10.4: Phase 10 demo checkpoint

One end-to-end: approve a design → see it land in Drive at the spec'd path. STOP.

---

## Phase 11 — `/workers` + `/jobs` dashboards + ntfy alerts

### Task 11.1: `/jobs` route

**Files:**
- Create: `src/pod/dashboard/routes/jobs.py` + templates.
- Test: filters by status, job_type, account; show last_error truncated with hover-expand.

### Task 11.2: `/workers` route

**Files:**
- Create: `src/pod/dashboard/routes/workers.py` + templates.
- Show: each `worker_heartbeat` with seconds-since-last-seen, current job, status. Red-tag any >5min stale.
- HTMX polling every 5s on the row container.

### Task 11.3: Alert rules

**Files:**
- Create: `src/pod/monitoring/alerts.py` — periodic checker (run via a tiny `pod monitor run` loop) that fires ntfy on:
  - worker stale >10min (auth-needed signal)
  - job `failed` with `attempts >= max_attempts`
  - supervisor budget exhausted on any worker
- Test with frozen-time + fake notify.

### Task 11.4: Phase 11 demo

Kill a worker → see red row + ntfy. STOP.

---

## Phase 12 — Deploy to Mac Studio + 5-theme dry run

### Task 12.1: Deployment doc

**Files:**
- Create: `docs/deploy-mac-studio.md`
- Covers: `uv sync --extra ml --extra browser --extra drive`, `pod db init`, `.env` keys, launchd plist for `pod workers run` and `pod dashboard`, log rotation, where `user_data_dir` directories live, how to do first-time browser auth (headed, on the machine itself).

### Task 12.2: launchd plists

**Files:**
- Create: `ops/launchd/com.podpipeline.workers.plist`
- Create: `ops/launchd/com.podpipeline.dashboard.plist`
- Create: `ops/launchd/com.podpipeline.monitor.plist`
- StandardOut/Err to `data/logs/*.log`. `KeepAlive` with `SuccessfulExit=false`.

### Task 12.3: Dry-run runbook

**Files:**
- Create: `docs/dry-run-5-themes.md`
- Step-by-step: scrape 200 products → cluster to ~5 themes → review → enqueue gem → review prompts → enqueue generate × 2 models → review designs → confirm Drive uploads. Each step includes the exact `uv run pod ...` command and the expected dashboard state.

### Task 12.4: Execute the dry run

Operator runs it end-to-end. Capture any failures as GitHub issues; do not fix in-line unless they block completion. STOP and ship.

---

## Cross-cutting reminders for the executor

- Every new job type must be added to `claim_next`'s allowed types if that function filters by type (check `orchestrator.py` before assuming).
- New CLI sub-apps over ~50 lines go in their own module (CLAUDE.md convention).
- Update `README.md` AND `CLAUDE.md` (Phase status checkboxes + any new top-level dir) at the end of each phase.
- Use `session_scope()` for all DB writes (rule).
- Don't catch-and-log; let jobs fail and use `attempts`/`last_error` (rule).
- WHY-only comments.
- After each task: run `uv run mypy --strict src/pod && uv run pytest` before commit.
