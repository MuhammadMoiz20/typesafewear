# Mac Studio deployment

Single-operator production deploy. Mac Studio runs the pipeline 24/7 in the background
via `launchd`. This doc is the runbook for the first-time install plus the recovery
procedure when something breaks.

## 1. Prerequisites

- macOS 14+ (Sonoma) or 15 (Sequoia). Tested on Darwin 25.x.
- [`uv`](https://docs.astral.sh/uv/) installed (`brew install uv`).
- Python 3.11+ (uv will resolve it; native install also fine).
- A Google service account JSON for Drive (`credentials/drive_service_account.json`).
- An ntfy.sh topic for alerts.
- One macOS user account that owns the install. The launchd plists below run under
  this user, NOT root.

## 2. Clone & sync

```bash
git clone <repo> ~/pod-pipeline
cd ~/pod-pipeline
uv sync --extra ml --extra browser    # ~3–5 min first time (torch + open-clip download)
uv run playwright install chromium    # via rebrowser-playwright wrapper
```

The `--extra ml` group downloads ~600MB of CLIP weights to `~/.cache/huggingface` on
first cluster-embed run — that's fine, just slow.

## 3. `.env`

Copy and fill in:

```bash
cp .env.example .env
```

Required keys for full operation:

| Key | Notes |
|---|---|
| `ANTHROPIC_API_KEY` | only if using direct API anywhere — currently only Agent SDK paths use it |
| `CLAUDE_MODEL` | default `claude-sonnet-4-5`; can leave as-is |
| `APIFY_TOKEN` | required to run `pod scrape apify ...` |
| `APIFY_ETSY_ACTOR_ID` | the actor handle for Etsy scraping |
| `GEMINI_GEM_URL` | URL of the operator's image-prompt Gem |
| `GEMINI_ACCOUNTS` | CSV — one persistent profile dir per account, e.g. `gemini_1,gemini_2,gemini_3` |
| `NANO_BANANA_ACCOUNTS` | CSV — Gemini accounts used for Nano Banana image gen |
| `CHATGPT_ACCOUNTS` | CSV — ChatGPT accounts used for ChatGPT Image 2 |
| `GOOGLE_DRIVE_PARENT_FOLDER_ID` | the Drive folder ID under which `POD_Designs/...` is created |
| `GOOGLE_DRIVE_CREDENTIALS_PATH` | default `./credentials/drive_service_account.json` |
| `NTFY_TOPIC` | the ntfy.sh topic name |
| `BROWSER_HEADLESS` | leave `false` — headed is mandatory for the bot-detection tradeoff |
| `BROWSER_PROFILE_DIR` | default `./data/browser_profiles` |

## 4. Initialize the DB

```bash
uv run pod db init
uv run pod notify-test      # confirm ntfy reaches your phone
```

## 5. First-time browser auth (HEADED, on the Mac Studio itself)

Each account in `GEMINI_ACCOUNTS`, `NANO_BANANA_ACCOUNTS`, `CHATGPT_ACCOUNTS` gets its
own persistent profile under `data/browser_profiles/<account>`. The profile must be
logged in BEFORE launchd starts the workers; launchd-spawned headed browsers can't
prompt you for a password.

For each account:

```bash
uv run python -c "
from pod.browser.stealth import launch
with launch('gemini_1') as ctx:
    input('Log in manually, hit enter when done...')
"
```

Repeat for each account. Browse to `gemini.google.com` (for Nano Banana accounts) or
`chatgpt.com` (for ChatGPT accounts) inside that headed window, log in, dismiss any
welcome modals, **manually select the ChatGPT image model** in any conversation
(persistent context remembers this for subsequent runs).

For Nano Banana, also confirm the operator's image-gen Gem URL works once.

## 6. launchd installation

The three plists live in `ops/launchd/`. Copy them into `~/Library/LaunchAgents/` and
load:

```bash
cp ops/launchd/*.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.podpipeline.workers.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.podpipeline.dashboard.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.podpipeline.monitor.plist
```

These start immediately and on every login. Each writes stdout/stderr to
`data/logs/<service>.log`.

To stop / reload:

```bash
launchctl bootout gui/$(id -u)/com.podpipeline.workers
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.podpipeline.workers.plist
```

## 7. Sanity check

```bash
launchctl list | grep podpipeline    # all three should be present with PID
open http://127.0.0.1:8000/workers   # all expected workers should be 'idle' or 'working'
uv run pod queue status              # counts by status
```

If a worker shows up as stale (>5min last_seen), ntfy will fire within 10min via the
monitor. Headed browsers may have been killed by the OS — see Recovery below.

## 8. Logs

```
data/logs/workers.log    # all generation + classifier + drive workers
data/logs/dashboard.log  # uvicorn access + dashboard route errors
data/logs/monitor.log    # alerts loop
data/debug/screenshots/  # every browser failure dumps a PNG here
```

Logs aren't rotated by default. Set up `newsyslog.d` or just truncate weekly:

```bash
# In a cron / launchd weekly job:
find ~/pod-pipeline/data/logs -name "*.log" -size +500M -exec truncate -s 50M {} \;
```

## 9. Recovery

| Symptom | Fix |
|---|---|
| ntfy: "worker stale" | `launchctl kickstart -k gui/$(id -u)/com.podpipeline.workers` to restart all worker processes. If repeat: check `data/logs/workers.log` for a SIGSEGV — usually a Playwright crash; bumping macOS sometimes fixes it. |
| ntfy: "auth required" | One of the persistent browser profiles got logged out. Re-run the headed-auth step from §5 for that account, then `kickstart` workers. |
| ntfy: "job failed" with terminal error | Open `/jobs?status=failed` and inspect `last_error` + the screenshot path embedded in it. Fix the underlying issue (e.g. selector change), then mark the job for retry via `pod queue reap` (won't reset terminal-failed jobs — manual SQL update needed for those, this is intentional). |
| Dashboard unreachable | `launchctl list \| grep dashboard`; if missing, `kickstart` it. Port 8000 conflict → edit the plist's `--port`. |

## 10. Disaster: wipe & restart

```bash
launchctl bootout gui/$(id -u)/com.podpipeline.workers
launchctl bootout gui/$(id -u)/com.podpipeline.monitor
uv run pod db reset --yes     # wipes pipeline.db + WAL + SHM
# Browser profiles + scraped images + generated designs survive — they're not in the DB.
# To also wipe the file data: rm -rf data/images data/designs
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.podpipeline.workers.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.podpipeline.monitor.plist
```
