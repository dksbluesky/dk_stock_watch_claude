# Cloudflare Cron Backup — Deployment Instructions

This Worker is an independent, PC-off backup trigger for Holding Radar. It runs at **19:30 Asia/Taipei (`30 11 * * 1-5` UTC)** on Cloudflare's **Free Plan** and dispatches `daily_radar.yml` once **only** if:

1. Today is a **verified** TWSE trading day (skips holidays, weekends, and unknown/stale calendars).
2. `https://dksbluesky.github.io/dk_stock_watch_claude/data/holding_radar.json` is **stale or incomplete** across `006208`, `2330`, `00878` (genuine `0` values are valid).
3. No `dispatch:YYYYMMDD` marker already exists in `BACKUP_STATE_KV`.
4. No matching `daily_radar.yml` run is currently `queued`, `in_progress`, `waiting`, `pending`, or `requested`.

> **Not deployed by this PR.** Do not deploy or create live schedules until M and DK approve.

## Free-Tier Feasibility

- **Workers Free plan**: 100,000 requests/day, up to 5 Cron Triggers per account. This Worker uses **1 Cron Trigger** and runs **1 time per weekday**.
- **Workers KV Free plan**: 100,000 reads/day, 1,000 writes/day. This Worker uses **1 read + 1–2 writes per trading day** when dispatching (0 writes on holidays or already-complete days).
- **Consistency note**: Workers KV is eventually consistent (~60s propagation across edge locations). Duplicate risk is minimized by checking both `BACKUP_STATE_KV` and live GitHub workflow runs immediately before dispatch, plus the workflow's `concurrency: group: daily-stock-radar` (`cancel-in-progress: false`). If strict cross-edge atomic locking is ever needed for concurrent manual invocations, migrate the marker to a SQLite-backed Durable Object.

## Minimal Secrets (Placeholders Only)

Create a **fine-grained GitHub Personal Access Token** scoped to **only** `dksbluesky/dk_stock_watch_claude`:

- Repository access: `Only select repositories` → `dksbluesky/dk_stock_watch_claude`
- Repository permissions:
  - **Actions**: `Read and write` (required to list runs and trigger `workflow_dispatch`)
  - No `Contents`, `Issues`, `Administration`, or organization permissions.

Never commit tokens to this repo or `wrangler.jsonc`.

## One-Time Deployment Steps (After Approval)

From `cloudflare-backup/`:

```bash
# 1. Authenticate with Cloudflare
npx wrangler login

# 2. Create the KV namespace and copy the returned ID into wrangler.jsonc
npx wrangler kv namespace create BACKUP_STATE_KV

# 3. Store the minimal repo-scoped GitHub token as a Worker secret
npx wrangler secret put GITHUB_DISPATCH_TOKEN

# 4. (Optional) Store FinMind token if higher rate limits are needed for calendar checks
npx wrangler secret put FINMIND_TOKEN

# 5. Deploy the Worker and Cron Trigger
npx wrangler deploy
```

## Diagnostics & Limitations

- All events emit structured JSON logs (enabled via `observability.enabled` and `observability.traces.enabled` in `wrangler.jsonc`).
- If GitHub Actions API, FinMind, TWSE `holidaySchedule`, or GitHub Pages JSON is unavailable or ambiguous, the Worker **fails safe** (does not dispatch blindly) and logs an actionable diagnostic event (`skip_unknown_calendar`, `skip_public_json_unavailable`, `skip_public_json_ambiguous`, `skip_github_runs_check_failed`, `dispatch_failed`, or `dispatch_network_error`).
- A successful dispatch (`HTTP 204`) confirms only that GitHub accepted the event; it does **not** guarantee recovery if GitHub Actions runners or upstream TWSE/FinMind data remain unavailable.
- **Post-deployment acceptance criteria**: verify **3 real trading days** completing on time and **1 verified holiday skip** (e.g., `2027-01-01`). Do not treat unit tests as a substitute for live schedule verification.
