# Dry run: 5 themes end-to-end

Goal: shake the pipeline from scrape to Drive upload on a small, realistic batch.
Run this once on the Mac Studio after the install in `deploy-mac-studio.md`. Expect
~3–6 hours of operator-attended time spread over 1–2 days, mostly waiting on browsers.

At each step, the expected dashboard state is in **bold**. If reality doesn't match,
stop and debug before continuing — every later step depends on the previous one.

## 0. Prep

```bash
cd ~/pod-pipeline
launchctl bootout gui/$(id -u)/com.podpipeline.workers   # stop workers; we'll run things manually first
launchctl bootout gui/$(id -u)/com.podpipeline.monitor
# Leave the dashboard running.
```

Open `http://127.0.0.1:8000` in your browser.

Edit `config/etsy_queries.txt` to ~5 search queries (e.g. "developer t-shirt",
"programmer shirt", etc.).

## 1. Scrape (~30 min)

```bash
for q in "developer tee" "programmer shirt" "linux humor tee" "git pun tshirt" "sysadmin shirt"; do
    uv run pod scrape apify etsy -q "$q" --max 40
done
```

Expected: ~150–200 unique products after pHash dedup. **`pod queue status`** should
show no pending jobs (scrape writes directly, no queue).

## 2. Cluster (~10 min)

```bash
uv run pod cluster embed                           # one-time CLIP embedding
uv run pod cluster run --target 5                  # forces ~5 clusters via fallback
```

Expected: **`/clusters`** shows 5 (±1) clusters. Each has a name like
`retro-terminal-aesthetics` and a bucket. Confidence on each should be `1.0` if the
Agent SDK is working; `0.0` means it fell back — check `data/logs/...` for an
`agent_sdk.unavailable` warning and fix `ANTHROPIC_API_KEY` if so.

## 3. Cluster review (~30 min of operator time)

Open **`/clusters`**. For each theme:
- Rename if the auto-name is poor.
- Confirm or flip the bucket.
- Click 3 representatives (the "rep" toggle).
- Click "Approve" — flips `reviewed=true`.

Goal: 5 themes × 3 reps each = 15 representative products.

## 4. Prompt generation (gem worker) (~30–60 min)

```bash
uv run pod queue enqueue-gem      # enqueues 15 gem_extract jobs
uv run pod workers run            # starts gem + nano_banana + chatgpt + classifier + drive workers
```

Watch **`/workers`** — each worker should be "idle" or "working", not stale.
Watch **`/jobs?status=in_progress`** — gem jobs should churn through; each takes
~2–3 min including human-pause.

Expected when done: **`/prompts`** shows each theme with `12/10` (or close) approved-target
progress. Each theme has 3 sources × 4 variations = 12 prompts.

If a gem worker auth-fails, you'll get an ntfy — re-login per §5 of the deploy doc.

## 5. Prompt review (~30 min)

Open **`/prompts`**. For each theme:
- Open the theme detail page.
- For each source, either approve all 4 (best case), edit-and-approve a few, reject
  the obviously bad ones, or click "regen-source" to refill.
- Aim for ~10 approved prompts per theme. Quality > quantity.

Quick: "approve all in source" button at the top of each source block.

## 6. Image generation (~4–8 hours of mostly-idle workers)

```bash
uv run pod queue enqueue-generate    # 2 jobs per approved prompt (~100 jobs for 50 approved prompts)
# Workers are already running from §4. They'll pick up the new generate jobs automatically.
```

Watch **`/jobs?status=pending`** drain. Watch **`/workers`** — generation workers
should be "working" most of the time. Each generation takes 1–3 min headed.

**Auto-classification** runs immediately after each design lands — `classify_quality`
jobs should appear and complete within a few seconds each. Check **`/designs`** to see
the quality scores appear.

If you see selector breakages (a generation job fails with a `TimeoutError` on the
composer locator), the gemini.google.com or chatgpt.com UI has shifted. Check
`data/debug/screenshots/` for the failure snapshot, update the selector in
`pod/browser/nano_banana.py` or `chatgpt_image.py`, restart workers, and re-enqueue
via `pod queue reap`.

## 7. Design review (~1 hour)

Open **`/designs`**. For each theme:
- Sort/filter is on by default — highest-quality designs first.
- Approve the keepers (auto-enqueues a `drive_upload` job).
- Reject duds.
- For mediocre ones, click "Regenerate" — fires a fresh generate job with the same prompt.

You should expect ~30–50% approval rate on first generation. The rest get regenerated
or rejected.

## 8. Drive upload (~5 min)

Drive workers run as part of `pod workers run`. As you approve designs, **`/jobs?job_type=drive_upload`**
should drain immediately.

When the last drive_upload for a theme completes, you should get an ntfy:
**"pod-pipeline: theme ready — {theme_name} — all designs uploaded."**

Verify in Drive: `/POD_Designs/<theme-name>/<design-id>/<model>.png` exists for each
approved design.

## 9. Promote to launchd

Once the dry run is green, hand control back to launchd:

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.podpipeline.workers.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.podpipeline.monitor.plist
```

From here on, the operator's loop is: scrape periodically → review on the dashboard
→ approve → walk away.

## Issues to capture (don't fix mid-run)

Keep a file `docs/dry-run-issues.md` (gitignored) of anything surprising. Fix after
the run completes, not during. The point of the dry run is to surface everything
the spec didn't anticipate.
