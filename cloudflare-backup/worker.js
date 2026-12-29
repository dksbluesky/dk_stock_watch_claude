/**
 * Holding Radar independent Cloudflare Cron backup Worker.
 *
 * Runs at 11:30 UTC (19:30 Asia/Taipei) on weekdays (free-tier Cron Trigger).
 * Strictly checks:
 *   1. Verified TWSE trading calendar (FinMind TaiwanStockTradingDate + TWSE holidaySchedule).
 *      Skips verified holidays/weekends; fails safe on unknown/stale calendar.
 *   2. Published GitHub Pages JSON completeness across all required tickers (006208, 2330, 00878).
 *      Preserves genuine zero values. Fails safe on ambiguous/unparseable/unavailable JSON.
 *   3. Durable KV idempotency marker to prevent duplicate dispatches for the same target date.
 *   4. Live GitHub Actions workflow runs check to avoid overlapping queued/in_progress runs.
 *   5. Dispatches existing `daily_radar.yml` workflow via `workflow_dispatch` on `main`.
 */

const ACTIVE_RUN_STATUSES = new Set([
  "queued",
  "in_progress",
  "waiting",
  "pending",
  "requested",
]);

const DEFAULT_REQUIRED_CODES = ["006208", "2330", "00878"];
const DEFAULT_PUBLIC_JSON_URL =
  "https://dksbluesky.github.io/dk_stock_watch_claude/data/holding_radar.json";
const DEFAULT_OWNER = "dksbluesky";
const DEFAULT_REPO = "dk_stock_watch_claude";
const DEFAULT_WORKFLOW_FILE = "daily_radar.yml";
const DEFAULT_BRANCH = "main";
const DISPATCH_TTL_SECONDS = 172800; // 48 hours
const USER_AGENT = "holding-radar-cron-backup/1.0";

function logEvent(level, event, details = {}) {
  const entry = {
    ts: new Date().toISOString(),
    level,
    event,
    ...details,
  };
  const line = JSON.stringify(entry);
  if (level === "error") {
    console.error(line);
  } else if (level === "warn") {
    console.warn(line);
  } else {
    console.log(line);
  }
  return entry;
}

/**
 * Compute target date (YYYYMMDD) in Asia/Taipei timezone.
 * Post-close (>= 16:00 TW) targets today; before 16:00 TW targets yesterday.
 */
export function getTargetDateTaipei(now = new Date()) {
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: "Asia/Taipei",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    hour12: false,
  }).formatToParts(now);

  const map = Object.fromEntries(parts.map((p) => [p.type, p.value]));
  const year = Number(map.year);
  const month = Number(map.month);
  const day = Number(map.day);
  const hour = Number(map.hour === "24" ? "0" : map.hour);

  const d = new Date(Date.UTC(year, month - 1, day));
  if (hour < 16) {
    d.setUTCDate(d.getUTCDate() - 1);
  }
  const y = d.getUTCFullYear();
  const m = String(d.getUTCMonth() + 1).padStart(2, "0");
  const dd = String(d.getUTCDate()).padStart(2, "0");
  return `${y}${m}${dd}`;
}

function isWeekendDate(yyyymmdd) {
  const y = Number(yyyymmdd.slice(0, 4));
  const m = Number(yyyymmdd.slice(4, 6));
  const d = Number(yyyymmdd.slice(6, 8));
  const dow = new Date(Date.UTC(y, m - 1, d)).getUTCDay();
  return dow === 0 || dow === 6;
}

function shiftDate(yyyymmdd, deltaDays) {
  const y = Number(yyyymmdd.slice(0, 4));
  const m = Number(yyyymmdd.slice(4, 6));
  const d = Number(yyyymmdd.slice(6, 8));
  const dt = new Date(Date.UTC(y, m - 1, d + deltaDays));
  return dt.toISOString().slice(0, 10);
}

function formatIsoDate(yyyymmdd) {
  return `${yyyymmdd.slice(0, 4)}-${yyyymmdd.slice(4, 6)}-${yyyymmdd.slice(6, 8)}`;
}

function isFiniteNumber(v) {
  return typeof v === "number" && Number.isFinite(v);
}

/**
 * Pure calendar classifier matching holding_radar.py semantics.
 * Never silently treats a weekday as open when verification is unavailable or stale.
 */
export function classifyTradingDay(targetDate, tradingDates = null, twseHolidays = null) {
  const isWeekend = isWeekendDate(targetDate);

  if (Array.isArray(tradingDates) && tradingDates.length > 0) {
    const sorted = [...new Set(tradingDates.filter(Boolean))].sort();
    const maxDate = sorted[sorted.length - 1];
    if (sorted.includes(targetDate)) {
      return {
        date: targetDate,
        status: "trading_day",
        source: "finmind_trading_date",
        verified: true,
        reason: "Listed in verified trading calendar",
      };
    }
    if (maxDate > targetDate) {
      return {
        date: targetDate,
        status: isWeekend ? "closed_weekend" : "holiday",
        source: "finmind_trading_date",
        verified: true,
        reason: isWeekend
          ? "Weekend omitted from verified trading calendar"
          : "Market holiday omitted from verified trading calendar",
      };
    }
    if (twseHolidays instanceof Set && twseHolidays.has(targetDate)) {
      return {
        date: targetDate,
        status: "holiday",
        source: "twse_holiday_schedule",
        verified: true,
        reason: "Listed as closed in TWSE official holiday schedule",
      };
    }
    if (isWeekend) {
      return {
        date: targetDate,
        status: "closed_weekend",
        source: "weekend",
        verified: true,
        reason: "Weekend (not present in stale calendar)",
      };
    }
    return {
      date: targetDate,
      status: "unknown",
      source: "unverified_stale",
      verified: false,
      reason: `Official trading calendar ends at ${maxDate}, before target ${targetDate}`,
    };
  }

  if (twseHolidays instanceof Set && twseHolidays.has(targetDate)) {
    return {
      date: targetDate,
      status: "holiday",
      source: "twse_holiday_schedule",
      verified: true,
      reason: "Listed as closed in TWSE official holiday schedule",
    };
  }
  if (isWeekend) {
    return {
      date: targetDate,
      status: "closed_weekend",
      source: "weekend",
      verified: true,
      reason: "Weekend (calendar APIs unavailable)",
    };
  }
  return {
    date: targetDate,
    status: "unknown",
    source: "unverified",
    verified: false,
    reason: "No verified TWSE trading calendar available for weekday",
  };
}

/**
 * Strictly validate published holding_radar.json completeness for targetDate.
 * Genuine zeros (0) are valid numbers and pass validation.
 */
export function isPublicationComplete(data, targetDate, requiredCodes = DEFAULT_REQUIRED_CODES) {
  if (!data || typeof data !== "object" || Array.isArray(data)) {
    return { complete: false, ambiguous: true, reason: "invalid_json_root" };
  }
  if (typeof data.date !== "string" || !Array.isArray(data.holdings)) {
    return { complete: false, ambiguous: true, reason: "missing_schema_fields" };
  }
  if (data.date !== targetDate) {
    return {
      complete: false,
      ambiguous: false,
      reason: `stale_date:${data.date}!=${targetDate}`,
    };
  }
  if (data.holdings.length === 0) {
    return { complete: false, ambiguous: false, reason: "empty_holdings" };
  }

  const byCode = new Map();
  for (const h of data.holdings) {
    if (h && typeof h === "object" && typeof h.code === "string") {
      byCode.set(h.code.trim(), h);
    }
  }
  const missingCodes = requiredCodes.filter((c) => !byCode.has(c));
  if (missingCodes.length > 0) {
    return {
      complete: false,
      ambiguous: false,
      reason: `missing_tickers:${missingCodes.join(",")}`,
    };
  }

  for (const code of requiredCodes) {
    const h = byCode.get(code);
    if (h.date !== targetDate) {
      return {
        complete: false,
        ambiguous: false,
        reason: `ticker_date_mismatch:${code}:${String(h.date)}`,
      };
    }
    if (h.data_status !== "complete") {
      return {
        complete: false,
        ambiguous: false,
        reason: `ticker_incomplete:${code}:data_status=${String(h.data_status)}`,
      };
    }
    if (h.calendar_verified !== true) {
      return {
        complete: false,
        ambiguous: false,
        reason: `ticker_unverified_calendar:${code}`,
      };
    }
    if (h.history_complete_5d !== true || h.history_complete_20d !== true) {
      return {
        complete: false,
        ambiguous: false,
        reason: `ticker_history_incomplete:${code}`,
      };
    }
    if (h.signals_available !== 6) {
      return {
        complete: false,
        ambiguous: false,
        reason: `ticker_signals_incomplete:${code}:${String(h.signals_available)}`,
      };
    }
    for (const field of ["foreign_net", "total_net", "margin_balance"]) {
      if (!isFiniteNumber(h[field])) {
        return {
          complete: false,
          ambiguous: false,
          reason: `ticker_missing_field:${code}:${field}`,
        };
      }
    }
    const hist5 = h.history_5d;
    const hasTodayRow =
      Array.isArray(hist5) &&
      hist5.some(
        (row) => row && typeof row === "object" && row.date === targetDate && row.missing !== true
      );
    if (!hasTodayRow) {
      return {
        complete: false,
        ambiguous: false,
        reason: `ticker_missing_history_row:${code}`,
      };
    }
  }

  return { complete: true, ambiguous: false, reason: "complete" };
}

async function fetchTradingDates(targetDate, env, fetchImpl) {
  const startDate = shiftDate(targetDate, -14);
  const endDate = shiftDate(targetDate, 14);
  const params = new URLSearchParams({
    dataset: "TaiwanStockTradingDate",
    start_date: startDate,
    end_date: endDate,
  });
  if (env.FINMIND_TOKEN) {
    params.set("token", env.FINMIND_TOKEN);
  }
  const url = `https://api.finmindtrade.com/api/v4/data?${params.toString()}`;
  const resp = await fetchImpl(url, { headers: { "User-Agent": USER_AGENT } });
  if (!resp.ok) {
    return null;
  }
  const payload = await resp.json();
  if (!payload || payload.status !== 200 || !Array.isArray(payload.data)) {
    return null;
  }
  return payload.data
    .map((r) => (r && r.date ? String(r.date).replaceAll("-", "") : ""))
    .filter((d) => /^\d{8}$/.test(d));
}

async function fetchTwseHolidays(year, fetchImpl) {
  const url = `https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule?response=json&queryYear=${year}`;
  const resp = await fetchImpl(url, { headers: { "User-Agent": USER_AGENT } });
  if (!resp.ok) {
    return null;
  }
  const payload = await resp.json();
  if (!payload || payload.stat !== "OK" || !Array.isArray(payload.data) || payload.data.length === 0) {
    return null;
  }
  const holidays = new Set();
  for (const row of payload.data) {
    if (!Array.isArray(row) || row.length < 2) continue;
    const digits = String(row[0]).replace(/\D/g, "");
    if (digits.length !== 8) continue;
    const name = String(row[1]).trim();
    const remark = row.length > 2 ? String(row[2]).trim() : "";
    if (name.includes("開始交易") || remark.includes("照常交易")) continue;
    holidays.add(digits);
  }
  return holidays;
}

function getConfig(env) {
  const requiredRaw = env.REQUIRED_CODES || DEFAULT_REQUIRED_CODES.join(",");
  const requiredCodes = requiredRaw
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
  return {
    owner: env.GITHUB_OWNER || DEFAULT_OWNER,
    repo: env.GITHUB_REPO || DEFAULT_REPO,
    workflowFile: env.WORKFLOW_FILE || DEFAULT_WORKFLOW_FILE,
    branch: env.TARGET_BRANCH || DEFAULT_BRANCH,
    publicJsonUrl: env.PUBLIC_JSON_URL || DEFAULT_PUBLIC_JSON_URL,
    requiredCodes: requiredCodes.length > 0 ? requiredCodes : DEFAULT_REQUIRED_CODES,
    githubToken: env.GITHUB_DISPATCH_TOKEN || "",
  };
}

/**
 * Core orchestration function for Cron backup execution.
 * Returns a structured diagnostic result object.
 */
export async function runBackupCheck(env, options = {}) {
  const now = options.now instanceof Date ? options.now : new Date();
  const fetchImpl = options.fetchImpl || fetch;
  const kv = options.kv || env.BACKUP_STATE_KV || null;
  const cfg = getConfig(env);
  const targetDate = getTargetDateTaipei(now);
  const targetIso = formatIsoDate(targetDate);

  // 1. Verify TWSE trading calendar (never assume weekday is open)
  let tradingDates = null;
  try {
    tradingDates = await fetchTradingDates(targetDate, env, fetchImpl);
  } catch (err) {
    logEvent("warn", "calendar_finmind_error", {
      targetDate,
      error: err instanceof Error ? err.message : String(err),
    });
  }

  let dayInfo = classifyTradingDay(targetDate, tradingDates, null);
  if (dayInfo.status === "unknown") {
    let twseHolidays = null;
    try {
      twseHolidays = await fetchTwseHolidays(Number(targetDate.slice(0, 4)), fetchImpl);
    } catch (err) {
      logEvent("warn", "calendar_twse_error", {
        targetDate,
        error: err instanceof Error ? err.message : String(err),
      });
    }
    dayInfo = classifyTradingDay(targetDate, tradingDates, twseHolidays);
  }

  if (dayInfo.status === "holiday" || dayInfo.status === "closed_weekend") {
    return logEvent("info", "skip_non_trading_day", {
      action: "skip",
      targetDate,
      dayStatus: dayInfo.status,
      calendarSource: dayInfo.source,
      reason: dayInfo.reason,
    });
  }

  if (dayInfo.status === "unknown") {
    return logEvent("error", "skip_unknown_calendar", {
      action: "skip_fail_safe",
      targetDate,
      dayStatus: dayInfo.status,
      calendarSource: dayInfo.source,
      reason: dayInfo.reason,
    });
  }

  // 2. Inspect actual published JSON for targetDate and completeness across all required tickers
  const cacheBustUrl = `${cfg.publicJsonUrl}${cfg.publicJsonUrl.includes("?") ? "&" : "?"}_ts=${now.getTime()}`;
  let pubData = null;
  try {
    const pubResp = await fetchImpl(cacheBustUrl, {
      headers: { "User-Agent": USER_AGENT, "Cache-Control": "no-cache" },
    });
    if (!pubResp.ok) {
      return logEvent("error", "skip_public_json_unavailable", {
        action: "skip_fail_safe",
        targetDate,
        status: pubResp.status,
        reason: `public_json_http_${pubResp.status}`,
      });
    }
    pubData = await pubResp.json();
  } catch (err) {
    return logEvent("error", "skip_public_json_ambiguous", {
      action: "skip_fail_safe",
      targetDate,
      reason: "public_json_fetch_or_parse_failed",
      error: err instanceof Error ? err.message : String(err),
    });
  }

  const pubCheck = isPublicationComplete(pubData, targetDate, cfg.requiredCodes);
  if (pubCheck.ambiguous) {
    return logEvent("error", "skip_public_json_ambiguous", {
      action: "skip_fail_safe",
      targetDate,
      reason: pubCheck.reason,
    });
  }
  if (pubCheck.complete) {
    return logEvent("info", "skip_already_complete", {
      action: "skip",
      targetDate,
      reason: pubCheck.reason,
      requiredCodes: cfg.requiredCodes,
    });
  }

  // 3. Guard against duplicate invocation using durable KV idempotency key
  const idempotencyKey = `dispatch:${targetDate}`;
  if (!kv) {
    return logEvent("error", "skip_missing_kv_binding", {
      action: "skip_fail_safe",
      targetDate,
      reason: "BACKUP_STATE_KV binding is required for idempotent dispatch",
    });
  }

  const existingMarker = await kv.get(idempotencyKey, "json");
  if (existingMarker) {
    return logEvent("info", "skip_duplicate_invocation", {
      action: "skip",
      targetDate,
      reason: "already_dispatched_for_date",
      existingMarker,
    });
  }

  // 4. Verify GitHub token is configured before calling GitHub API
  if (!cfg.githubToken) {
    return logEvent("error", "skip_missing_github_token", {
      action: "skip_fail_safe",
      targetDate,
      reason: "GITHUB_DISPATCH_TOKEN secret is not configured",
    });
  }

  const ghHeaders = {
    Authorization: `Bearer ${cfg.githubToken}`,
    Accept: "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": USER_AGENT,
    "Content-Type": "application/json",
  };

  // 5. Check whether a matching workflow run is already queued or in progress
  const runsUrl = `https://api.github.com/repos/${cfg.owner}/${cfg.repo}/actions/workflows/${encodeURIComponent(cfg.workflowFile)}/runs?branch=${encodeURIComponent(cfg.branch)}&per_page=10`;
  let runsData = null;
  try {
    const runsResp = await fetchImpl(runsUrl, { headers: ghHeaders });
    if (!runsResp.ok) {
      return logEvent("error", "skip_github_runs_check_failed", {
        action: "skip_fail_safe",
        targetDate,
        status: runsResp.status,
        reason: `github_runs_http_${runsResp.status}`,
      });
    }
    runsData = await runsResp.json();
  } catch (err) {
    return logEvent("error", "skip_github_runs_check_error", {
      action: "skip_fail_safe",
      targetDate,
      reason: "github_runs_fetch_failed",
      error: err instanceof Error ? err.message : String(err),
    });
  }

  if (!runsData || !Array.isArray(runsData.workflow_runs)) {
    return logEvent("error", "skip_github_runs_ambiguous", {
      action: "skip_fail_safe",
      targetDate,
      reason: "invalid_github_runs_payload",
    });
  }

  const activeRun = runsData.workflow_runs.find(
    (run) => run && ACTIVE_RUN_STATUSES.has(String(run.status))
  );
  if (activeRun) {
    return logEvent("info", "skip_active_workflow_run", {
      action: "skip",
      targetDate,
      reason: "matching_run_already_active",
      runId: activeRun.id,
      runStatus: activeRun.status,
      runEvent: activeRun.event,
    });
  }

  // 6. Reserve idempotency marker before dispatching to minimize duplicate race risk
  const pendingMarker = {
    status: "dispatching",
    targetDate,
    targetIso,
    workflowFile: cfg.workflowFile,
    branch: cfg.branch,
    pubReason: pubCheck.reason,
    attemptedAt: now.toISOString(),
  };
  await kv.put(idempotencyKey, JSON.stringify(pendingMarker), {
    expirationTtl: DISPATCH_TTL_SECONDS,
  });

  // 7. Dispatch existing workflow once
  const dispatchUrl = `https://api.github.com/repos/${cfg.owner}/${cfg.repo}/actions/workflows/${encodeURIComponent(cfg.workflowFile)}/dispatches`;
  try {
    const dispatchResp = await fetchImpl(dispatchUrl, {
      method: "POST",
      headers: ghHeaders,
      body: JSON.stringify({ ref: cfg.branch }),
    });

    if (dispatchResp.status === 204) {
      const doneMarker = {
        ...pendingMarker,
        status: "dispatched",
        dispatchedAt: new Date().toISOString(),
      };
      await kv.put(idempotencyKey, JSON.stringify(doneMarker), {
        expirationTtl: DISPATCH_TTL_SECONDS,
      });
      return logEvent("info", "dispatched_backup_workflow", {
        action: "dispatched",
        targetDate,
        workflowFile: cfg.workflowFile,
        branch: cfg.branch,
        pubReason: pubCheck.reason,
        note: "Dispatch accepted (HTTP 204). Completion depends on GitHub Actions and upstream data availability.",
      });
    }

    const rejectedMarker = {
      ...pendingMarker,
      status: "dispatch_failed",
      httpStatus: dispatchResp.status,
      failedAt: new Date().toISOString(),
    };
    await kv.put(idempotencyKey, JSON.stringify(rejectedMarker), {
      expirationTtl: DISPATCH_TTL_SECONDS,
    });
    return logEvent("error", "dispatch_failed", {
      action: "dispatch_failed",
      targetDate,
      workflowFile: cfg.workflowFile,
      branch: cfg.branch,
      httpStatus: dispatchResp.status,
      reason: `github_dispatch_http_${dispatchResp.status}`,
      note: "Check GITHUB_DISPATCH_TOKEN scope (repo Actions: Read and write) and GitHub Actions availability.",
    });
  } catch (err) {
    const unknownMarker = {
      ...pendingMarker,
      status: "dispatch_unknown",
      error: err instanceof Error ? err.message : String(err),
      failedAt: new Date().toISOString(),
    };
    await kv.put(idempotencyKey, JSON.stringify(unknownMarker), {
      expirationTtl: DISPATCH_TTL_SECONDS,
    });
    return logEvent("error", "dispatch_network_error", {
      action: "dispatch_failed",
      targetDate,
      workflowFile: cfg.workflowFile,
      branch: cfg.branch,
      error: err instanceof Error ? err.message : String(err),
      note: "Network error during dispatch; marker retained to prevent duplicate dispatch. Verify GitHub Actions manually.",
    });
  }
}

export default {
  async scheduled(controller, env, ctx) {
    const now = controller && controller.scheduledTime ? new Date(controller.scheduledTime) : new Date();
    ctx.waitUntil(runBackupCheck(env, { now }));
  },

  async fetch() {
    return new Response(
      JSON.stringify({
        service: "holding-radar-cron-backup",
        status: "ok",
        schedule: "30 11 * * 1-5 (19:30 Asia/Taipei)",
      }),
      {
        status: 200,
        headers: { "content-type": "application/json; charset=utf-8" },
      }
    );
  },
};
