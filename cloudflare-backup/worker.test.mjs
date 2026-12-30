import assert from "node:assert/strict";
import test from "node:test";
import {
  DispatchCoordinatorCore,
  classifyTradingDay,
  getTargetDateTaipei,
  isPublicationComplete,
  parseTwseHolidaySchedule,
  runBackupCheck,
} from "./core.js";

/**
 * Synchronous SQLite-semantics mock matching Cloudflare Durable Object `ctx.storage.sql`.
 */
function createMockSql() {
  const rows = new Map();
  return {
    rows,
    exec(sql, ...params) {
      const normalized = sql.replace(/\s+/g, " ").trim();
      if (normalized.startsWith("CREATE TABLE IF NOT EXISTS dispatch_claims")) {
        return { rowsWritten: 0, toArray: () => [] };
      }
      if (normalized.startsWith("INSERT OR IGNORE INTO dispatch_claims")) {
        const [targetDate, status, workflowFile, branch, pubReason, attemptedAt] = params;
        if (rows.has(targetDate)) {
          return { rowsWritten: 0, toArray: () => [] };
        }
        rows.set(targetDate, {
          target_date: targetDate,
          status,
          workflow_file: workflowFile,
          branch,
          pub_reason: pubReason,
          attempted_at: attemptedAt,
          finished_at: null,
          http_status: null,
          error: null,
        });
        return { rowsWritten: 1, toArray: () => [] };
      }
      if (normalized.startsWith("SELECT target_date")) {
        const [targetDate] = params;
        const row = rows.get(targetDate);
        return { rowsWritten: 0, toArray: () => (row ? [row] : []) };
      }
      if (normalized.startsWith("UPDATE dispatch_claims")) {
        const [status, httpStatus, error, finishedAt, targetDate] = params;
        const existing = rows.get(targetDate);
        if (existing) {
          existing.status = status;
          existing.http_status = httpStatus;
          existing.error = error;
          existing.finished_at = finishedAt;
          return { rowsWritten: 1, toArray: () => [] };
        }
        return { rowsWritten: 0, toArray: () => [] };
      }
      throw new Error(`Unsupported SQL in mock: ${normalized}`);
    },
  };
}

function createMockCoordinator() {
  const sql = createMockSql();
  const core = new DispatchCoordinatorCore(sql);
  return {
    sql,
    async claim(payload) {
      return core.claim(payload);
    },
    async finalize(payload) {
      return core.finalize(payload);
    },
  };
}

function makeCompleteHolding(code, date, overrides = {}) {
  return {
    code,
    date,
    foreign_net: 0, // genuine zero must pass completeness
    total_net: 0,
    margin_balance: 0,
    data_status: "complete",
    calendar_verified: true,
    history_complete_5d: true,
    history_complete_20d: true,
    signals_available: 6,
    history_5d: [{ date, foreign_net: 0, total_net: 0, margin_balance: 0, missing: false }],
    ...overrides,
  };
}

function makeCompletePub(date) {
  return {
    generated: `${date} 19:23`,
    date,
    holdings: [
      makeCompleteHolding("006208", date),
      makeCompleteHolding("2330", date),
      makeCompleteHolding("00878", date),
    ],
  };
}

function mockJsonResponse(body, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    async json() {
      return body;
    },
  };
}

function delay(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

const BASE_ENV = {
  GITHUB_OWNER: "dksbluesky",
  GITHUB_REPO: "dk_stock_watch_claude",
  WORKFLOW_FILE: "daily_radar.yml",
  TARGET_BRANCH: "main",
  PUBLIC_JSON_URL: "https://dksbluesky.github.io/dk_stock_watch_claude/data/holding_radar.json",
  REQUIRED_CODES: "006208,2330,00878",
  GITHUB_DISPATCH_TOKEN: "ghp_placeholder_for_test",
};

const DENSE_FINMIND_DEC_JAN = [
  "2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18",
  "2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24",
  "2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31",
  "2027-01-04", "2027-01-05", "2027-01-06", "2027-01-07", "2027-01-08",
].map((date) => ({ date }));

test("getTargetDateTaipei handles 19:30 TW and delayed post-midnight runs", () => {
  assert.equal(getTargetDateTaipei(new Date("2026-12-28T11:30:00Z")), "20261228");
  assert.equal(getTargetDateTaipei(new Date("2026-12-28T19:22:00Z")), "20261228");
});

test("parseTwseHolidaySchedule accepts lowercase stat:ok, validates year, and excludes last/start trading days", () => {
  // Real-shape lowercase "ok" response with 2027-02-01 last trading day
  const real2027 = parseTwseHolidaySchedule(
    {
      stat: "ok",
      data: [
        ["2027-01-01", "中華民國開國紀念日", "依規定放假1日。"],
        ["2027-01-04", "國曆新年開始交易日", ""],
        ["2027-02-01", "農曆春節前最後交易日", ""],
        ["2027-02-02", "市場無交易，僅辦理結算交割作業。", ""],
        ["2027-02-03", "市場無交易，僅辦理結算交割作業。", ""],
        ["2027-02-04", "農曆春節", "無交易，僅辦理結算交割。"],
      ],
    },
    2027
  );
  assert.equal(real2027.source, "twse_holiday_schedule");
  assert.equal(real2027.yearCovered, true);
  assert.equal(real2027.holidays.has("20270101"), true);
  assert.equal(real2027.holidays.has("20270202"), true);
  assert.equal(real2027.holidays.has("20270203"), true);
  assert.equal(real2027.holidays.has("20270204"), true);
  assert.equal(real2027.holidays.has("20270201"), false);
  assert.equal(real2027.openDays.has("20270201"), true);
  assert.equal(real2027.openDays.has("20270104"), true);

  // Wrong-year API quirk: requested 2026, TWSE returned only 2027 rows
  const wrongYear = parseTwseHolidaySchedule(
    {
      stat: "ok",
      data: [["2027-01-01", "中華民國開國紀念日", "依規定放假1日。"]],
    },
    2026
  );
  assert.equal(wrongYear.source, "wrong_year");
  assert.equal(wrongYear.yearCovered, false);
  assert.equal(wrongYear.holidays, null);
});

test("skips verified holidays via lowercase stat:ok TWSE even when FinMind is stale/unavailable", async () => {
  const coordinator = createMockCoordinator();
  let dispatchCalled = false;
  const fetchImpl = async (url) => {
    if (url.includes("api.finmindtrade.com")) {
      return mockJsonResponse({ status: 500, data: [] }, 500);
    }
    if (url.includes("holidaySchedule")) {
      return mockJsonResponse({
        stat: "ok",
        data: [["2026-12-25", "行憲紀念日", "無交易，僅辦理結算交割。"]],
      });
    }
    if (url.includes("/dispatches")) dispatchCalled = true;
    throw new Error(`Unexpected call: ${url}`);
  };

  const res = await runBackupCheck(BASE_ENV, {
    now: new Date("2026-12-25T11:30:00Z"),
    coordinator,
    fetchImpl,
  });
  assert.equal(res.event, "skip_non_trading_day");
  assert.equal(res.calendarSource, "twse_holiday_schedule");
  assert.equal(dispatchCalled, false);
});

test("fails safe on sparse FinMind list, wrong-year TWSE, and TWSE/FinMind conflict", async () => {
  // Sparse FinMind list with later maxDate must NOT prove 2026-12-28 is a holiday
  const sparse = classifyTradingDay("20261228", ["20261224", "20270104"], null, null);
  assert.equal(sparse.status, "unknown");
  assert.equal(sparse.source, "unverified_incomplete");
  assert.equal(sparse.verified, false);

  // Conflict: 2027-02-01 marked open/last-trading in TWSE but absent from FinMind
  const conflict = classifyTradingDay(
    "20270201",
    ["20270129", "20270210"],
    new Set(["20270204"]),
    new Set(["20270201"])
  );
  assert.equal(conflict.status, "unknown");
  assert.equal(conflict.source, "calendar_conflict");
  assert.equal(conflict.verified, false);

  // End-to-end with wrong-year TWSE + stale FinMind
  const coordinator = createMockCoordinator();
  let dispatchCalled = false;
  const fetchImpl = async (url) => {
    if (url.includes("api.finmindtrade.com")) {
      return mockJsonResponse({ status: 200, data: [{ date: "2026-12-24" }] });
    }
    if (url.includes("holidaySchedule")) {
      return mockJsonResponse({
        stat: "ok",
        data: [["2027-01-01", "中華民國開國紀念日", "依規定放假1日。"]],
      });
    }
    if (url.includes("/dispatches")) dispatchCalled = true;
    throw new Error(`Unexpected call: ${url}`);
  };
  const res = await runBackupCheck(BASE_ENV, {
    now: new Date("2026-12-28T11:30:00Z"),
    coordinator,
    fetchImpl,
  });
  assert.equal(res.event, "skip_unknown_calendar");
  assert.equal(dispatchCalled, false);
});

test("skips dispatch when all three tickers are current and complete (including genuine zeros)", async () => {
  const coordinator = createMockCoordinator();
  let dispatchCalled = false;
  const fetchImpl = async (url) => {
    if (url.includes("api.finmindtrade.com")) {
      return mockJsonResponse({ status: 200, data: DENSE_FINMIND_DEC_JAN });
    }
    if (url.includes("holding_radar.json")) {
      return mockJsonResponse(makeCompletePub("20261228"));
    }
    if (url.includes("/dispatches")) dispatchCalled = true;
    throw new Error(`Unexpected call: ${url}`);
  };

  const res = await runBackupCheck(BASE_ENV, {
    now: new Date("2026-12-28T11:30:00Z"),
    coordinator,
    fetchImpl,
  });
  assert.equal(res.event, "skip_already_complete");
  assert.equal(dispatchCalled, false);
  assert.equal(coordinator.sql.rows.size, 0);
});

test("TRUE CONCURRENCY: Promise.all two simultaneous invocations send exactly ONE dispatch POST", async () => {
  const coordinator = createMockCoordinator();
  const dispatchCalls = [];
  const partialPub = makeCompletePub("20261228");
  partialPub.holdings = partialPub.holdings.filter((h) => h.code !== "00878");

  const fetchImpl = async (url, init = {}) => {
    // Force async interleaving before runs check and dispatch
    await delay(10);
    if (url.includes("api.finmindtrade.com")) {
      return mockJsonResponse({ status: 200, data: DENSE_FINMIND_DEC_JAN });
    }
    if (url.includes("holding_radar.json")) {
      return mockJsonResponse(partialPub);
    }
    if (url.includes("/runs?")) {
      return mockJsonResponse({ workflow_runs: [] });
    }
    if (url.includes("/dispatches")) {
      dispatchCalls.push({ url, method: init.method, body: JSON.parse(init.body) });
      await delay(20);
      return { ok: true, status: 204 };
    }
    throw new Error(`Unexpected call: ${url}`);
  };

  const [r1, r2] = await Promise.all([
    runBackupCheck(BASE_ENV, { now: new Date("2026-12-28T11:30:00Z"), coordinator, fetchImpl }),
    runBackupCheck(BASE_ENV, { now: new Date("2026-12-28T11:30:00Z"), coordinator, fetchImpl }),
  ]);

  const events = [r1.event, r2.event].sort();
  assert.deepEqual(events, ["dispatched_backup_workflow", "skip_duplicate_invocation"]);
  assert.equal(dispatchCalls.length, 1);
  assert.equal(
    dispatchCalls[0].url,
    "https://api.github.com/repos/dksbluesky/dk_stock_watch_claude/actions/workflows/daily_radar.yml/dispatches"
  );
  assert.deepEqual(dispatchCalls[0].body, {
    ref: "main",
    inputs: {
      source: "cloudflare-backup",
      target_date: "20261228",
    },
  });
});

test("skips dispatch when matching GitHub workflow run is already queued or in progress", async () => {
  for (const activeStatus of ["queued", "in_progress"]) {
    const coordinator = createMockCoordinator();
    let dispatchCalled = false;
    const fetchImpl = async (url) => {
      if (url.includes("api.finmindtrade.com")) {
        return mockJsonResponse({ status: 200, data: DENSE_FINMIND_DEC_JAN });
      }
      if (url.includes("holding_radar.json")) {
        return mockJsonResponse(makeCompletePub("20261224"));
      }
      if (url.includes("/runs?")) {
        return mockJsonResponse({
          workflow_runs: [{ id: 999, status: activeStatus, event: "schedule" }],
        });
      }
      if (url.includes("/dispatches")) dispatchCalled = true;
      throw new Error(`Unexpected call: ${url}`);
    };

    const res = await runBackupCheck(BASE_ENV, {
      now: new Date("2026-12-28T11:30:00Z"),
      coordinator,
      fetchImpl,
    });
    assert.equal(res.event, "skip_active_workflow_run");
    assert.equal(res.runStatus, activeStatus);
    assert.equal(dispatchCalled, false);
    assert.equal(coordinator.sql.rows.size, 0);
  }
});

test("preserves dispatch_unknown reservation on network error and does NOT blindly retry", async () => {
  const coordinator = createMockCoordinator();
  let dispatchCount = 0;
  const fetchImpl = async (url) => {
    if (url.includes("api.finmindtrade.com")) {
      return mockJsonResponse({ status: 200, data: DENSE_FINMIND_DEC_JAN });
    }
    if (url.includes("holding_radar.json")) {
      return mockJsonResponse(makeCompletePub("20261224"));
    }
    if (url.includes("/runs?")) {
      return mockJsonResponse({ workflow_runs: [] });
    }
    if (url.includes("/dispatches")) {
      dispatchCount += 1;
      throw new Error("simulated timeout");
    }
    throw new Error(`Unexpected call: ${url}`);
  };

  const first = await runBackupCheck(BASE_ENV, {
    now: new Date("2026-12-28T11:30:00Z"),
    coordinator,
    fetchImpl,
  });
  assert.equal(first.event, "dispatch_network_error");
  assert.equal(dispatchCount, 1);
  assert.equal(coordinator.sql.rows.get("20261228").status, "dispatch_unknown");

  const second = await runBackupCheck(BASE_ENV, {
    now: new Date("2026-12-28T11:35:00Z"),
    coordinator,
    fetchImpl,
  });
  assert.equal(second.event, "skip_duplicate_invocation");
  assert.equal(dispatchCount, 1);
});

test("preserves dispatch_failed reservation on HTTP 403 and does NOT blindly retry", async () => {
  const coordinator = createMockCoordinator();
  let dispatchCount = 0;
  const fetchImpl = async (url) => {
    if (url.includes("api.finmindtrade.com")) {
      return mockJsonResponse({ status: 200, data: DENSE_FINMIND_DEC_JAN });
    }
    if (url.includes("holding_radar.json")) {
      return mockJsonResponse(makeCompletePub("20261224"));
    }
    if (url.includes("/runs?")) {
      return mockJsonResponse({ workflow_runs: [] });
    }
    if (url.includes("/dispatches")) {
      dispatchCount += 1;
      return { ok: false, status: 403 };
    }
    throw new Error(`Unexpected call: ${url}`);
  };

  const first = await runBackupCheck(BASE_ENV, {
    now: new Date("2026-12-28T11:30:00Z"),
    coordinator,
    fetchImpl,
  });
  assert.equal(first.event, "dispatch_failed");
  assert.equal(first.httpStatus, 403);
  assert.equal(dispatchCount, 1);
  assert.equal(coordinator.sql.rows.get("20261228").status, "dispatch_failed");

  const second = await runBackupCheck(BASE_ENV, {
    now: new Date("2026-12-28T11:40:00Z"),
    coordinator,
    fetchImpl,
  });
  assert.equal(second.event, "skip_duplicate_invocation");
  assert.equal(dispatchCount, 1);
});

test("fails safe on ambiguous public JSON without dispatching", async () => {
  const coordinator = createMockCoordinator();
  let dispatchCalled = false;
  const fetchImpl = async (url) => {
    if (url.includes("api.finmindtrade.com")) {
      return mockJsonResponse({ status: 200, data: DENSE_FINMIND_DEC_JAN });
    }
    if (url.includes("holding_radar.json")) {
      return mockJsonResponse({ unexpected: true });
    }
    if (url.includes("/dispatches")) dispatchCalled = true;
    throw new Error(`Unexpected call: ${url}`);
  };

  const res = await runBackupCheck(BASE_ENV, {
    now: new Date("2026-12-28T11:30:00Z"),
    coordinator,
    fetchImpl,
  });
  assert.equal(res.event, "skip_public_json_ambiguous");
  assert.equal(dispatchCalled, false);
});

test("isPublicationComplete validates completeness and preserves genuine zeros", () => {
  assert.equal(isPublicationComplete(makeCompletePub("20261228"), "20261228").complete, true);
  assert.equal(isPublicationComplete(makeCompletePub("20261224"), "20261228").complete, false);
});
