# Cloudflare Cron Backup — Deployment Instructions

This Worker is an independent, PC-off backup trigger for Holding Radar. It runs daily at **19:30 Asia/Taipei (`30 11 * * *` UTC)** on Cloudflare's **Free Plan** (daily so exceptional weekend trading sessions are also covered, gated by the verified TWSE calendar) and dispatches `daily_radar.yml` once **only** if:

1. Today is a **verified** TWSE trading day (skips holidays and weekends; fails safe on unknown, stale, sparse, wrong-year, or conflicting calendars).
2. `https://dksbluesky.github.io/dk_stock_watch_claude/data/holding_radar.json` is **stale or incomplete** across `006208`, `2330`, `00878` (genuine `0` values are valid).
3. No matching `daily_radar.yml` run is currently `queued`, `in_progress`, `waiting`, `pending`, or `requested`.
4. The single named **SQLite Durable Object** (`DispatchCoordinator`, key `holding-radar-dispatch`) atomically grants the `INSERT OR IGNORE` claim for `target_date`.

The dispatch sends explicit inputs:
```json
{
  "ref": "main",
  "inputs": {
    "source": "cloudflare-backup",
    "target_date": "YYYYMMDD"
  }
}
```
When the queued backup job starts, `daily_radar.yml` passes `--skip-if-complete --target-date YYYYMMDD` to `holding_radar.py --preflight`, so if the scheduled primary finished and published complete data while the backup was queued, the backup skips cleanly. Manual human `workflow_dispatch` runs default to `source: "manual"` and preserve force-rerun behavior on verified trading days.

> **Not deployed by this PR.** Do not deploy or create live schedules until M and DK approve.

## Free-Tier Feasibility

- **Workers Free plan**: 100,000 requests/day, up to 5 Cron Triggers per account. This Worker uses **1 Cron Trigger** and runs **1 time per day**.
- **SQLite-backed Durable Objects (Free plan)**: Strongly consistent, single-threaded atomic storage with synchronous `ctx.storage.sql` (`new_sqlite_classes` migration in `wrangler.jsonc`). This Worker stores at most **1 row per day** (`dispatch_claims`), using ~1 write on dispatch days and 0 writes on holidays/weekends/already-complete days.
- **No blind retry on failure**: Once a `target_date` claim is inserted, `dispatch_failed` and `dispatch_unknown` reservations are preserved so duplicate/blind retries cannot occur automatically. Operators inspect logs and decide whether to run a manual `workflow_dispatch`.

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

# 2. Store the minimal repo-scoped GitHub token as a Worker secret
npx wrangler secret put GITHUB_DISPATCH_TOKEN

# 3. (Optional) Store FinMind token if higher rate limits are needed for calendar checks
npx wrangler secret put FINMIND_TOKEN

# 4. Deploy the Worker, SQLite Durable Object migration, and Cron Trigger
npx wrangler deploy
```

No manual KV namespace creation is required.

## Diagnostics & Limitations

- All events emit structured JSON logs (enabled via `observability.enabled` and `observability.traces.enabled` in `wrangler.jsonc`).
- If GitHub Actions API, FinMind, TWSE `holidaySchedule`, or GitHub Pages JSON is unavailable, wrong-year, conflicting, or ambiguous, the Worker **fails safe** (does not dispatch blindly) and logs an actionable diagnostic event (`skip_unknown_calendar`, `skip_public_json_unavailable`, `skip_public_json_ambiguous`, `skip_github_runs_check_failed`, `dispatch_failed`, or `dispatch_network_error`).
- A successful dispatch (`HTTP 204`) confirms only that GitHub accepted the event; it does **not** guarantee recovery if GitHub Actions runners or upstream TWSE/FinMind data remain unavailable.
- **Post-deployment acceptance criteria**: verify **3 real trading days** completing on time and **1 verified holiday skip** (e.g., `2027-01-01`). Do not treat unit tests as a substitute for live schedule verification.
