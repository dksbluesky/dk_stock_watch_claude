/**
 * Pure, runtime-agnostic core for Holding Radar's independent Cloudflare Cron backup.
 *
 * Uses a synchronous SQLite-backed coordinator (`DispatchCoordinatorCore`) designed for
 * Cloudflare SQLite Durable Objects (free-tier supported) so concurrent invocations across
 * isolates are atomically serialized before any GitHub workflow_dispatch POST is sent.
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
const USER_AGENT = "holding-radar-cron-backup/2.0";

const TWSE_OPEN_DAY_NAME_KEYWORDS = [
  "開始交易",
  "最後交易日",
  "照常交易",
  "開盤日",
];
const TWSE_OPEN_DAY_REMARK_KEYWORDS = [
  "照常交易",
  "正常交易",
];
const TWSE_CLOSED_REMARK_KEYWORDS = [
  "休市",
  "無交易",
  "停止交易",
  "放假",
  "補假",
  "調整放假",
  "彈性放假",
  "例假日",
  "逢星期",
];
const TWSE_CLOSED_NAME_KEYWORDS = [
  "紀念日",
  "春節",
  "除夕",
  "清明",
  "端午",
  "中秋",
  "勞動節",
  "國慶日",
  "元旦",
  "和平紀念日",
  "教師節",
  "光復節",
  "兒童節",
  "民族掃墓節",
  "補假",
  "調整放假",
  "休市",
  "颱風",
  "停止交易",
];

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
 * Atomic SQLite-backed dispatch claim coordinator.
 * In production, wrapped by a single named SQLite Durable Object (`DispatchCoordinator`).
 * All state checks and writes are synchronous SQL operations — zero `await` gap between
 * check and claim, preventing concurrent duplicate dispatches across isolates.
 */
export class DispatchCoordinatorCore {
  constructor(sql) {
    this.sql = sql;
    this.sql.exec(`
      CREATE TABLE IF NOT EXISTS dispatch_claims (
        target_date TEXT PRIMARY KEY,
        status TEXT NOT NULL,
        workflow_file TEXT NOT NULL,
        branch TEXT NOT NULL,
        pub_reason TEXT NOT NULL,
        attempted_at TEXT NOT NULL,
        finished_at TEXT,
        http_status INTEGER,
        error TEXT
      )
    `);
  }

  claim({ targetDate, workflowFile, branch, pubReason, attemptedAt }) {
    const insertResult = this.sql.exec(
      `INSERT OR IGNORE INTO dispatch_claims (
        target_date, status, workflow_file, branch, pub_reason, attempted_at
      ) VALUES (?, ?, ?, ?, ?, ?)`,
      targetDate,
      "dispatching",
      workflowFile,
      branch,
      pubReason,
      attemptedAt
    );

    const rowsWritten =
      typeof insertResult?.rowsWritten === "number"
        ? insertResult.rowsWritten
        : Number(insertResult?.changes ?? 0);

    if (rowsWritten === 1) {
      return {
        claimed: true,
        marker: {
          targetDate,
          status: "dispatching",
          workflowFile,
          branch,
          pubReason,
          attemptedAt,
        },
      };
    }

    const existingRows = this.sql
      .exec(
        `SELECT target_date, status, workflow_file, branch, pub_reason, attempted_at, finished_at, http_status, error
         FROM dispatch_claims WHERE target_date = ?`,
        targetDate
      )
      .toArray();
    const row = existingRows[0] || null;
    return {
      claimed: false,
      existing: row
        ? {
            targetDate: row.target_date,
            status: row.status,
            workflowFile: row.workflow_file,
            branch: row.branch,
            pubReason: row.pub_reason,
            attemptedAt: row.attempted_at,
            finishedAt: row.finished_at ?? null,
            httpStatus: row.http_status ?? null,
            error: row.error ?? null,
          }
        : null,
    };
  }

  finalize({ targetDate, status, httpStatus = null, error = null, finishedAt }) {
    this.sql.exec(
      `UPDATE dispatch_claims
       SET status = ?, http_status = ?, error = ?, finished_at = ?
       WHERE target_date = ?`,
      status,
      httpStatus,
      error,
      finishedAt,
      targetDate
    );
    return { ok: true, targetDate, status };
  }
}

/**
 * Parse a strict real calendar date YYYYMMDD, returning null on invalid/malformed inputs.
 */
export function parseStrictYyyymmdd(raw) {
  const digits = String(raw ?? "").trim().replace(/\D/g, "");
  if (digits.length !== 8) return null;
  const y = Number(digits.slice(0, 4));
  const m = Number(digits.slice(4, 6));
  const d = Number(digits.slice(6, 8));
  if (m < 1 || m > 12 || d < 1 || d > 31) return null;
  const dt = new Date(Date.UTC(y, m - 1, d));
  if (
    dt.getUTCFullYear() !== y ||
    dt.getUTCMonth() !== m - 1 ||
    dt.getUTCDate() !== d
  ) {
    return null;
  }
  return digits;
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

function dateDiffDays(a, b) {
  const da = Date.UTC(Number(a.slice(0, 4)), Number(a.slice(4, 6)) - 1, Number(a.slice(6, 8)));
  const db = Date.UTC(Number(b.slice(0, 4)), Number(b.slice(4, 6)) - 1, Number(b.slice(6, 8)));
  return Math.round((da - db) / 86400000);
}

function isFiniteNumber(v) {
  return typeof v === "number" && Number.isFinite(v);
}

/**
 * Parse official TWSE holidaySchedule payload:
 * - Case-insensitive `stat` (actual API returns lowercase `"ok"`).
 * - Validates actual row-date coverage for `requestedYear` (actual API has returned
 *   `queryYear=2027` even when `queryYear=2026` was requested).
 * - Explicitly distinguishes open/last-trading entries (e.g. `2027-02-01` 農曆春節前最後交易日)
 *   from actual closed market holidays.
 */
export function parseTwseHolidaySchedule(payload, requestedYear) {
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
    return { holidays: null, openDays: null, source: "unavailable", yearCovered: false };
  }
  const stat = String(payload.stat ?? "").trim().toLowerCase();
  if (stat !== "ok" || !Array.isArray(payload.data) || payload.data.length === 0) {
    return { holidays: null, openDays: null, source: "unavailable", yearCovered: false };
  }

  const holidays = new Set();
  const openDays = new Set();
  const allDates = [];
  const yearPrefix = String(requestedYear);

  for (const row of payload.data) {
    if (!Array.isArray(row) || row.length < 2) continue;
    const dateStr = parseStrictYyyymmdd(row[0]);
    if (!dateStr) continue;
    allDates.push(dateStr);
    const name = String(row[1]).trim();
    const remark = row.length > 2 ? String(row[2]).trim() : "";

    const isExplicitOpen =
      TWSE_OPEN_DAY_NAME_KEYWORDS.some((kw) => name.includes(kw)) ||
      TWSE_OPEN_DAY_REMARK_KEYWORDS.some((kw) => remark.includes(kw));
    if (isExplicitOpen) {
      openDays.add(dateStr);
      continue;
    }

    const isExplicitClosed =
      TWSE_CLOSED_REMARK_KEYWORDS.some((kw) => remark.includes(kw)) ||
      TWSE_CLOSED_NAME_KEYWORDS.some((kw) => name.includes(kw));
    if (isExplicitClosed) {
      holidays.add(dateStr);
    }
  }

  const yearCovered = allDates.some((d) => d.startsWith(yearPrefix));
  if (!yearCovered) {
    return { holidays: null, openDays: null, source: "wrong_year", yearCovered: false };
  }

  return { holidays, openDays, source: "twse_holiday_schedule", yearCovered: true };
}

function finmindBracketsDensely(validDates, targetDate) {
  let prevOk = false;
  let nextOk = false;
  let windowCount = 0;
  for (const d of validDates) {
    const delta = dateDiffDays(d, targetDate);
    if (delta >= -14 && delta <= 14) {
      windowCount += 1;
      if (delta < 0) prevOk = true;
      if (delta > 0) nextOk = true;
    }
  }
  return prevOk && nextOk && windowCount >= 8;
}

/**
 * Pure calendar classifier matching holding_radar.py semantics.
 * Never treats stale, sparse, wrong-year, or conflicting calendar data as proof of open or holiday.
 */
export function classifyTradingDay(
  targetDate,
  tradingDates = null,
  twseHolidays = null,
  twseOpenDays = null
) {
  const isWeekend = isWeekendDate(targetDate);
  const holidaySet = twseHolidays instanceof Set ? twseHolidays : new Set();
  const openSet = twseOpenDays instanceof Set ? twseOpenDays : new Set();

  const validDates = Array.isArray(tradingDates)
    ? [...new Set(tradingDates.map((d) => parseStrictYyyymmdd(d)).filter(Boolean))].sort()
    : [];

  if (validDates.length > 0) {
    const maxDate = validDates[validDates.length - 1];
    if (validDates.includes(targetDate)) {
      if (holidaySet.has(targetDate)) {
        return {
          date: targetDate,
          status: "unknown",
          source: "calendar_conflict",
          verified: false,
          reason: "Target date listed as open in FinMind but closed in TWSE holidaySchedule",
        };
      }
      return {
        date: targetDate,
        status: "trading_day",
        source: "finmind_trading_date",
        verified: true,
        reason: "Listed in verified trading calendar",
      };
    }

    if (openSet.has(targetDate)) {
      return {
        date: targetDate,
        status: "unknown",
        source: "calendar_conflict",
        verified: false,
        reason: "Target date explicitly marked as open/last-trading in TWSE holidaySchedule but absent from FinMind",
      };
    }
    if (holidaySet.has(targetDate)) {
      return {
        date: targetDate,
        status: "holiday",
        source: "twse_holiday_schedule",
        verified: true,
        reason: "Listed as closed in TWSE official holiday schedule",
      };
    }
    if (finmindBracketsDensely(validDates, targetDate)) {
      return {
        date: targetDate,
        status: isWeekend ? "closed_weekend" : "holiday",
        source: "finmind_trading_date",
        verified: true,
        reason: isWeekend
          ? "Weekend omitted from dense verified trading calendar"
          : "Market holiday omitted from dense verified trading calendar",
      };
    }
    if (isWeekend) {
      return {
        date: targetDate,
        status: "closed_weekend",
        source: "weekend",
        verified: true,
        reason: "Weekend (not present in stale or sparse calendar)",
      };
    }
    const stale = maxDate < targetDate;
    return {
      date: targetDate,
      status: "unknown",
      source: stale ? "unverified_stale" : "unverified_incomplete",
      verified: false,
      reason: stale
        ? `Official trading calendar ends at ${maxDate}, before target ${targetDate}`
        : `Official trading calendar is too sparse/incomplete to prove ${targetDate} is closed`,
    };
  }

  if (openSet.has(targetDate)) {
    return {
      date: targetDate,
      status: "trading_day",
      source: "twse_holiday_schedule",
      verified: true,
      reason: "Explicitly marked as open/last-trading in TWSE official holiday schedule",
    };
  }
  if (holidaySet.has(targetDate)) {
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
    .map((r) => (r && r.date ? parseStrictYyyymmdd(r.date) : null))
    .filter(Boolean);
}

async function fetchTwseHolidaySchedule(year, fetchImpl) {
  const url = `https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule?response=json&queryYear=${year}`;
  const resp = await fetchImpl(url, { headers: { "User-Agent": USER_AGENT } });
  if (!resp.ok) {
    return { holidays: null, openDays: null, source: "unavailable", yearCovered: false };
  }
  const payload = await resp.json();
  return parseTwseHolidaySchedule(payload, year);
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

function createDoCoordinatorClient(namespace) {
  const stub = namespace.get(namespace.idFromName("holding-radar-dispatch"));
  return {
    async claim(payload) {
      const resp = await stub.fetch("https://coordinator/claim", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!resp.ok) {
        throw new Error(`coordinator_claim_http_${resp.status}`);
      }
      return resp.json();
    },
    async finalize(payload) {
      const resp = await stub.fetch("https://coordinator/finalize", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!resp.ok) {
        throw new Error(`coordinator_finalize_http_${resp.status}`);
      }
      return resp.json();
    },
  };
}

/**
 * Core orchestration function for Cron backup execution.
 * Returns a structured diagnostic result object.
 */
export async function runBackupCheck(env, options = {}) {
  const now = options.now instanceof Date ? options.now : new Date();
  const fetchImpl = options.fetchImpl || fetch;
  const coordinator =
    options.coordinator ||
    (env.DISPATCH_COORDINATOR ? createDoCoordinatorClient(env.DISPATCH_COORDINATOR) : null);
  const cfg = getConfig(env);
  const targetDate = getTargetDateTaipei(now);

  // 1. Verify TWSE trading calendar (never assume weekday is open or closed from stale/sparse data)
  let tradingDates = null;
  try {
    tradingDates = await fetchTradingDates(targetDate, env, fetchImpl);
  } catch (err) {
    logEvent("warn", "calendar_finmind_error", {
      targetDate,
      error: err instanceof Error ? err.message : String(err),
    });
  }

  let dayInfo;
  if (Array.isArray(tradingDates) && tradingDates.includes(targetDate)) {
    dayInfo = classifyTradingDay(targetDate, tradingDates, null, null);
  } else {
    let twseInfo = { holidays: null, openDays: null, source: "unavailable", yearCovered: false };
    try {
      twseInfo = await fetchTwseHolidaySchedule(Number(targetDate.slice(0, 4)), fetchImpl);
    } catch (err) {
      logEvent("warn", "calendar_twse_error", {
        targetDate,
        error: err instanceof Error ? err.message : String(err),
      });
    }
    dayInfo = classifyTradingDay(targetDate, tradingDates, twseInfo.holidays, twseInfo.openDays);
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

  // 3. Verify coordinator binding and GitHub token before claiming/dispatching
  if (!coordinator) {
    return logEvent("error", "skip_missing_coordinator_binding", {
      action: "skip_fail_safe",
      targetDate,
      reason: "DISPATCH_COORDINATOR Durable Object binding is required for atomic dispatch locking",
    });
  }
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

  // 4. Check whether a matching workflow run is already queued or in progress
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

  // 5. Atomically claim dispatch slot in the single named SQLite Durable Object.
  // Concurrent invocations across isolates are serialized here — exactly one proceeds.
  let claimResult;
  try {
    claimResult = await coordinator.claim({
      targetDate,
      workflowFile: cfg.workflowFile,
      branch: cfg.branch,
      pubReason: pubCheck.reason,
      attemptedAt: now.toISOString(),
    });
  } catch (err) {
    return logEvent("error", "skip_coordinator_error", {
      action: "skip_fail_safe",
      targetDate,
      reason: "coordinator_claim_failed",
      error: err instanceof Error ? err.message : String(err),
    });
  }

  if (!claimResult || claimResult.claimed !== true) {
    return logEvent("info", "skip_duplicate_invocation", {
      action: "skip",
      targetDate,
      reason: "already_claimed_for_date",
      existingMarker: claimResult?.existing ?? null,
    });
  }

  // 6. Dispatch existing workflow once with explicit backup source and target_date
  const dispatchUrl = `https://api.github.com/repos/${cfg.owner}/${cfg.repo}/actions/workflows/${encodeURIComponent(cfg.workflowFile)}/dispatches`;
  try {
    const dispatchResp = await fetchImpl(dispatchUrl, {
      method: "POST",
      headers: ghHeaders,
      body: JSON.stringify({
        ref: cfg.branch,
        inputs: {
          source: "cloudflare-backup",
          target_date: targetDate,
        },
      }),
    });

    if (dispatchResp.status === 204) {
      await coordinator.finalize({
        targetDate,
        status: "dispatched",
        finishedAt: new Date().toISOString(),
      });
      return logEvent("info", "dispatched_backup_workflow", {
        action: "dispatched",
        targetDate,
        workflowFile: cfg.workflowFile,
        branch: cfg.branch,
        source: "cloudflare-backup",
        pubReason: pubCheck.reason,
        note: "Dispatch accepted (HTTP 204). Workflow revalidates target_date with --skip-if-complete. Completion depends on GitHub Actions and upstream data availability.",
      });
    }

    await coordinator.finalize({
      targetDate,
      status: "dispatch_failed",
      httpStatus: dispatchResp.status,
      finishedAt: new Date().toISOString(),
    });
    return logEvent("error", "dispatch_failed", {
      action: "dispatch_failed",
      targetDate,
      workflowFile: cfg.workflowFile,
      branch: cfg.branch,
      httpStatus: dispatchResp.status,
      reason: `github_dispatch_http_${dispatchResp.status}`,
      note: "Reservation retained (no blind retry). Check GITHUB_DISPATCH_TOKEN scope (repo Actions: Read and write) and GitHub Actions availability.",
    });
  } catch (err) {
    await coordinator.finalize({
      targetDate,
      status: "dispatch_unknown",
      error: err instanceof Error ? err.message : String(err),
      finishedAt: new Date().toISOString(),
    });
    return logEvent("error", "dispatch_network_error", {
      action: "dispatch_failed",
      targetDate,
      workflowFile: cfg.workflowFile,
      branch: cfg.branch,
      error: err instanceof Error ? err.message : String(err),
      note: "Reservation retained as dispatch_unknown to prevent duplicate dispatch (no blind retry). Verify GitHub Actions manually.",
    });
  }
}
