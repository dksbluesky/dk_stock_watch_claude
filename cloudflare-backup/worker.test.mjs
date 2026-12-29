import assert from "node:assert/strict";
import test from "node:test";
import {
  classifyTradingDay,
  getTargetDateTaipei,
  isPublicationComplete,
  runBackupCheck,
} from "./worker.js";

function createMockKv() {
  const store = new Map();
  return {
    store,
    async get(key, type) {
      const val = store.get(key);
      if (val === undefined) return null;
      return type === "json" ? JSON.parse(val) : val;
    },
    async put(key, value) {
      store.set(key, String(value));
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

const BASE_ENV = {
  GITHUB_OWNER: "dksbluesky",
  GITHUB_REPO: "dk_stock_watch_claude",
  WORKFLOW_FILE: "daily_radar.yml",
  TARGET_BRANCH: "main",
  PUBLIC_JSON_URL: "https://dksbluesky.github.io/dk_stock_watch_claude/data/holding_radar.json",
  REQUIRED_CODES: "006208,2330,00878",
  GITHUB_DISPATCH_TOKEN: "ghp_placeholder_for_test",
};

test("getTargetDateTaipei handles 19:30 TW and delayed post-midnight runs", () => {
  // 2026-12-28 11:30 UTC = 19:30 Asia/Taipei
  assert.equal(getTargetDateTaipei(new Date("2026-12-28T11:30:00Z")), "20261228");
  // 2026-12-28 19:22 UTC = 2026-12-29 03:22 Asia/Taipei -> targets 20261228
  assert.equal(getTargetDateTaipei(new Date("2026-12-28T19:22:00Z")), "20261228");
});

test("skips verified holidays (2026-12-25 and 2027-01-01) without dispatching", async () => {
  for (const [isoTime, targetDate] of [
    ["2026-12-25T11:30:00Z", "20261225"],
    ["2027-01-01T11:30:00Z", "20270101"],
  ]) {
    const kv = createMockKv();
    let dispatchCalled = false;
    const fetchImpl = async (url) => {
      if (url.includes("api.finmindtrade.com")) {
        return mockJsonResponse({
          status: 200,
          data: [
            { date: "2026-12-24" },
            { date: "2026-12-28" },
            { date: "2026-12-31" },
            { date: "2027-01-04" },
          ],
        });
      }
      if (url.includes("/dispatches")) dispatchCalled = true;
      throw new Error(`Unexpected call: ${url}`);
    };

    const res = await runBackupCheck(BASE_ENV, { now: new Date(isoTime), kv, fetchImpl });
    assert.equal(res.event, "skip_non_trading_day");
    assert.equal(res.targetDate, targetDate);
    assert.equal(res.dayStatus, "holiday");
    assert.equal(dispatchCalled, false);
    assert.equal(kv.store.size, 0);
  }
});

test("fails safe on unknown or stale calendar without dispatching", async () => {
  const kv = createMockKv();
  let dispatchCalled = false;
  const fetchImpl = async (url) => {
    if (url.includes("api.finmindtrade.com")) {
      return mockJsonResponse({ status: 200, data: [{ date: "2026-12-24" }] });
    }
    if (url.includes("holidaySchedule")) {
      return mockJsonResponse({ stat: "error" }, 503);
    }
    if (url.includes("/dispatches")) dispatchCalled = true;
    throw new Error(`Unexpected call: ${url}`);
  };

  const res = await runBackupCheck(BASE_ENV, {
    now: new Date("2026-12-28T11:30:00Z"),
    kv,
    fetchImpl,
  });
  assert.equal(res.event, "skip_unknown_calendar");
  assert.equal(res.action, "skip_fail_safe");
  assert.equal(dispatchCalled, false);
});

test("skips dispatch when all three tickers are current and complete (including genuine zeros)", async () => {
  const kv = createMockKv();
  let dispatchCalled = false;
  const fetchImpl = async (url) => {
    if (url.includes("api.finmindtrade.com")) {
      return mockJsonResponse({ status: 200, data: [{ date: "2026-12-28" }, { date: "2026-12-29" }] });
    }
    if (url.includes("holding_radar.json")) {
      return mockJsonResponse(makeCompletePub("20261228"));
    }
    if (url.includes("/dispatches")) dispatchCalled = true;
    throw new Error(`Unexpected call: ${url}`);
  };

  const res = await runBackupCheck(BASE_ENV, {
    now: new Date("2026-12-28T11:30:00Z"),
    kv,
    fetchImpl,
  });
  assert.equal(res.event, "skip_already_complete");
  assert.equal(dispatchCalled, false);
  assert.equal(kv.store.size, 0);
});

test("dispatches exact workflow once for stale or partial data and blocks duplicate invocation", async () => {
  const kv = createMockKv();
  const dispatchCalls = [];
  const partialPub = makeCompletePub("20261228");
  partialPub.holdings = partialPub.holdings.filter((h) => h.code !== "00878");

  const fetchImpl = async (url, init = {}) => {
    if (url.includes("api.finmindtrade.com")) {
      return mockJsonResponse({ status: 200, data: [{ date: "2026-12-28" }, { date: "2026-12-29" }] });
    }
    if (url.includes("holding_radar.json")) {
      return mockJsonResponse(partialPub);
    }
    if (url.includes("/runs?")) {
      return mockJsonResponse({ workflow_runs: [{ id: 1, status: "completed", conclusion: "success" }] });
    }
    if (url.includes("/dispatches")) {
      dispatchCalls.push({ url, method: init.method, body: JSON.parse(init.body) });
      return { ok: true, status: 204 };
    }
    throw new Error(`Unexpected call: ${url}`);
  };

  const first = await runBackupCheck(BASE_ENV, {
    now: new Date("2026-12-28T11:30:00Z"),
    kv,
    fetchImpl,
  });
  assert.equal(first.event, "dispatched_backup_workflow");
  assert.equal(dispatchCalls.length, 1);
  assert.equal(
    dispatchCalls[0].url,
    "https://api.github.com/repos/dksbluesky/dk_stock_watch_claude/actions/workflows/daily_radar.yml/dispatches"
  );
  assert.equal(dispatchCalls[0].method, "POST");
  assert.deepEqual(dispatchCalls[0].body, { ref: "main" });

  // Duplicate invocation on same day must NOT dispatch again
  const second = await runBackupCheck(BASE_ENV, {
    now: new Date("2026-12-28T11:35:00Z"),
    kv,
    fetchImpl,
  });
  assert.equal(second.event, "skip_duplicate_invocation");
  assert.equal(dispatchCalls.length, 1);
});

test("skips dispatch when matching GitHub workflow run is already queued or in progress", async () => {
  for (const activeStatus of ["queued", "in_progress"]) {
    const kv = createMockKv();
    let dispatchCalled = false;
    const fetchImpl = async (url) => {
      if (url.includes("api.finmindtrade.com")) {
        return mockJsonResponse({ status: 200, data: [{ date: "2026-12-28" }, { date: "2026-12-29" }] });
      }
      if (url.includes("holding_radar.json")) {
        return mockJsonResponse(makeCompletePub("20261224")); // stale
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
      kv,
      fetchImpl,
    });
    assert.equal(res.event, "skip_active_workflow_run");
    assert.equal(res.runStatus, activeStatus);
    assert.equal(dispatchCalled, false);
    assert.equal(kv.store.size, 0);
  }
});

test("fails safe on ambiguous public JSON without dispatching", async () => {
  const kv = createMockKv();
  let dispatchCalled = false;
  const fetchImpl = async (url) => {
    if (url.includes("api.finmindtrade.com")) {
      return mockJsonResponse({ status: 200, data: [{ date: "2026-12-28" }, { date: "2026-12-29" }] });
    }
    if (url.includes("holding_radar.json")) {
      return mockJsonResponse({ unexpected: true });
    }
    if (url.includes("/dispatches")) dispatchCalled = true;
    throw new Error(`Unexpected call: ${url}`);
  };

  const res = await runBackupCheck(BASE_ENV, {
    now: new Date("2026-12-28T11:30:00Z"),
    kv,
    fetchImpl,
  });
  assert.equal(res.event, "skip_public_json_ambiguous");
  assert.equal(res.action, "skip_fail_safe");
  assert.equal(dispatchCalled, false);
});

test("logs actionable diagnostic on dispatch failure and does not claim recovery", async () => {
  const kv = createMockKv();
  const fetchImpl = async (url) => {
    if (url.includes("api.finmindtrade.com")) {
      return mockJsonResponse({ status: 200, data: [{ date: "2026-12-28" }, { date: "2026-12-29" }] });
    }
    if (url.includes("holding_radar.json")) {
      return mockJsonResponse(makeCompletePub("20261224")); // stale
    }
    if (url.includes("/runs?")) {
      return mockJsonResponse({ workflow_runs: [] });
    }
    if (url.includes("/dispatches")) {
      return { ok: false, status: 403 };
    }
    throw new Error(`Unexpected call: ${url}`);
  };

  const res = await runBackupCheck(BASE_ENV, {
    now: new Date("2026-12-28T11:30:00Z"),
    kv,
    fetchImpl,
  });
  assert.equal(res.event, "dispatch_failed");
  assert.equal(res.httpStatus, 403);
  const stored = await kv.get("dispatch:20261228", "json");
  assert.equal(stored.status, "dispatch_failed");
  assert.equal(stored.httpStatus, 403);
});

test("classifyTradingDay and isPublicationComplete unit invariants", () => {
  assert.equal(classifyTradingDay("20261228", null, null).status, "unknown");
  assert.equal(isPublicationComplete(makeCompletePub("20261228"), "20261228").complete, true);
  assert.equal(isPublicationComplete(makeCompletePub("20261224"), "20261228").complete, false);
});
