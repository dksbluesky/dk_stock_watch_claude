import copy
import json
from pathlib import Path
import unittest
from unittest.mock import MagicMock, patch

import holding_radar as hr


ROOT = Path(__file__).resolve().parents[1]

TRADING_DATES_DEC_2026 = [
    "20261124", "20261125", "20261126", "20261127", "20261130",
    "20261201", "20261202", "20261203", "20261204", "20261207",
    "20261208", "20261209", "20261210", "20261211", "20261214",
    "20261215", "20261216", "20261217", "20261218", "20261221",
    "20261222", "20261223",
]


def _make_session(date, foreign_net=100, total_net=100, volume=1000, margin_balance=500, margin_prev=550, margin_source="twse_mi_margn"):
    return {
        "date": date,
        "foreign_net": foreign_net,
        "total_net": total_net,
        "volume": volume,
        "margin_balance": margin_balance,
        "margin_prev": margin_prev,
        "short_balance": 10,
        "margin_shrink": margin_balance < margin_prev if (margin_balance is not None and margin_prev and margin_prev > 0) else None,
        "margin_date": date,
        "margin_source": margin_source,
    }


def _mock_response(payload, status_code=200):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload
    return resp


class HoldingRadarDataIntegrityTests(unittest.TestCase):
    def test_parse_optional_int_preserves_zero_and_rejects_missing(self):
        self.assertEqual(hr.parse_optional_int(0), 0)
        self.assertEqual(hr.parse_optional_int("0"), 0)
        self.assertEqual(hr.parse_optional_int("1,234"), 1234)
        self.assertEqual(hr.parse_optional_int("-2,500", 1000), -3)
        self.assertIsNone(hr.parse_optional_int(None))
        self.assertIsNone(hr.parse_optional_int(""))
        self.assertIsNone(hr.parse_optional_int("--"))
        self.assertIsNone(hr.parse_optional_int("-"))
        self.assertIsNone(hr.parse_optional_int("N/A"))
        self.assertIsNone(hr.parse_optional_int(False))

    def test_dec23_example_surfaces_gaps_and_does_not_drop_valid_offset_days(self):
        history = json.loads((ROOT / "data/holding_history.json").read_text(encoding="utf-8"))
        # Add back the two valid records that old is_bad_total_net wrongly deleted
        # (from git commits 1077e72 / acea4fc) to verify analyze_holding preserves them.
        history["006208"].append({
            "foreign_buy": 223, "foreign_sell": 1291, "foreign_net": -1069,
            "trust_buy": 0, "trust_sell": 0, "trust_net": 0,
            "dealer_net": 1151, "total_net": 83,
            "margin_balance": 694, "margin_prev": 678, "short_balance": 1,
            "margin_shrink": False, "volume": 4463, "date": "20261221",
        })
        history["2330"].append({
            "foreign_buy": 19553, "foreign_sell": 22782, "foreign_net": -3230,
            "trust_buy": 1163, "trust_sell": 670, "trust_net": 493,
            "dealer_net": 2623, "total_net": -114,
            "margin_balance": 28639, "margin_prev": 28243, "short_balance": 10,
            "margin_shrink": False, "volume": 39453, "date": "20261216",
        })
        expected_5 = ["20261217", "20261218", "20261221", "20261222", "20261223"]

        def fake_inst(code, date):
            row = next(r for r in history[code] if r["date"] == date)
            return {k: row[k] for k in ("foreign_net", "total_net") if k in row}

        def fake_margin(code, date):
            row = next(r for r in history[code] if r["date"] == date)
            return {
                "margin_balance": row["margin_balance"],
                "margin_prev": row["margin_prev"],
                "short_balance": row["short_balance"],
                "margin_shrink": row["margin_shrink"],
                "margin_date": date,
                "margin_source": "twse_mi_margn",
            }

        with patch.object(hr, "fetch_institutional", side_effect=fake_inst), \
             patch.object(hr, "fetch_margin", side_effect=fake_margin), \
             patch.object(hr, "fetch_volume_history", return_value={"20261223": 25710}), \
             patch.object(hr, "fetch_finmind_history", return_value=[]), \
             patch.object(hr, "fetch_margin_history_finmind", return_value={}):
            r_006208 = hr.analyze_holding("006208", "富邦台50", True, copy.deepcopy(history), date="20261223", trading_dates=TRADING_DATES_DEC_2026)
            r_2330 = hr.analyze_holding("2330", "台積電", False, copy.deepcopy(history), date="20261223", trading_dates=TRADING_DATES_DEC_2026)
            r_00878 = hr.analyze_holding("00878", "國泰高股息", True, copy.deepcopy(history), date="20261223", trading_dates=TRADING_DATES_DEC_2026)

        # All three strictly use actual last 5 TWSE trading sessions
        for res in (r_006208, r_2330, r_00878):
            self.assertEqual([d["date"] for d in res["history_5d"]], expected_5)
            self.assertEqual(res["missing_dates_5d"], ["20261222"])
            self.assertFalse(res["history_complete_5d"])
            self.assertFalse(res["history_complete_20d"])
            self.assertIsNone(res["conc_5d"])
            self.assertIsNone(res["conc_20d"])
            self.assertIsNone(res["signals"]["conc5_rising"])
            self.assertIsNone(res["signals"]["conc20_positive"])
            self.assertEqual(res["data_status"], "incomplete")
            dec22 = next(d for d in res["history_5d"] if d["date"] == "20261222")
            self.assertTrue(dec22["missing"])
            self.assertIsNone(dec22["foreign_net"])
            self.assertIsNone(dec22["total_net"])
            self.assertIsNone(dec22["margin_balance"])

        # Valid offset records (abs(total_net) < 30% * abs(foreign_net)) are NOT dropped
        dec21_006208 = next(d for d in r_006208["history_5d"] if d["date"] == "20261221")
        self.assertFalse(dec21_006208["missing"])
        self.assertEqual(dec21_006208["foreign_net"], -1069)
        self.assertEqual(dec21_006208["total_net"], 83)
        self.assertNotIn("20261216", r_2330["missing_dates_20d"])

        # Legacy unverified margin_balance=0 on 20261221 is exposed as None (unavailable), not 0
        dec21_2330 = next(d for d in r_2330["history_5d"] if d["date"] == "20261221")
        dec21_00878 = next(d for d in r_00878["history_5d"] if d["date"] == "20261221")
        self.assertIsNone(dec21_2330["margin_balance"])
        self.assertIsNone(dec21_00878["margin_balance"])

        # 00878 streak MUST stop at 1 due to missing 20261222 (previously misreported as 2)
        self.assertEqual(r_00878["streak"], 1)
        self.assertFalse(r_00878["streak_complete"])

        # Telegram formatter must handle None values safely without raising
        msg = hr.format_telegram([r_006208, r_2330, r_00878], "20261223")
        self.assertIn("--", msg)
        self.assertIn("前日缺漏", msg)

    def test_missing_day_blocks_concentration_and_streak_but_skips_holidays(self):
        # 2026-12-25 is a TWSE holiday; official trading calendar omits it
        trading_dates_with_holiday = TRADING_DATES_DEC_2026 + ["20261224", "20261228"]
        expected, source = hr.get_expected_trading_dates("20261228", 5, trading_dates_with_holiday)
        self.assertEqual(source, "official")
        self.assertEqual(expected, ["20261221", "20261222", "20261223", "20261224", "20261228"])
        self.assertNotIn("20261225", expected)

        # Complete 5 sessions produce exact concentration
        full_rows = [_make_session(d, foreign_net=100, total_net=200, volume=1000) for d in expected]
        self.assertEqual(hr.calc_concentration(full_rows, 5, expected), 20.0)
        self.assertEqual(hr.calc_streak(full_rows, expected), (5, True))

        # Remove 20261224: concentration becomes None, streak stops at 1 (incomplete)
        gapped_rows = [r for r in full_rows if r["date"] != "20261224"]
        self.assertIsNone(hr.calc_concentration(gapped_rows, 5, expected))
        self.assertEqual(hr.calc_streak(gapped_rows, expected), (1, False))

    def test_missing_financing_balance_does_not_fallback_or_fake_zero(self):
        # TWSE MI_MARGN unavailable for 20261223 must NOT fallback to 20261222
        with patch.object(hr.requests, "get", return_value=_mock_response({"stat": "很抱歉，沒有符合條件的資料!"})) as mock_get:
            res = hr.fetch_margin("2330", "20261223")
        self.assertEqual(res, {})
        self.assertEqual(mock_get.call_count, 1)

        # FinMind history uses MarginPurchaseTodayBalance / ShortSaleTodayBalance and returns None when absent
        finmind_payload = {
            "status": 200,
            "data": [
                {"date": "2026-12-21", "MarginPurchaseTodayBalance": 27413, "MarginPurchaseYesterdayBalance": 27964, "ShortSaleTodayBalance": 26},
                {"date": "2026-12-22", "MarginPurchaseTodayBalance": None, "ShortSaleTodayBalance": None},
                {"date": "2026-12-23", "MarginPurchaseTodayBalance": 0, "MarginPurchaseYesterdayBalance": 100, "ShortSaleTodayBalance": 0},
            ],
        }
        with patch.object(hr.requests, "get", return_value=_mock_response(finmind_payload)):
            hist = hr.fetch_margin_history_finmind("2330", end_date="20261223")
        self.assertEqual(hist["20261221"]["margin_balance"], 27413)
        self.assertEqual(hist["20261221"]["short_balance"], 26)
        self.assertTrue(hist["20261221"]["margin_shrink"])
        self.assertNotIn("20261222", hist)
        # Genuine zero is preserved as 0, not None or dropped
        self.assertEqual(hist["20261223"]["margin_balance"], 0)
        self.assertEqual(hist["20261223"]["short_balance"], 0)
        self.assertTrue(hist["20261223"]["margin_shrink"])
        self.assertEqual(hist["20261223"]["margin_source"], "finmind")

        # analyze_holding exposes margin_shrink=None (not False) when today's margin is unavailable
        rows = [_make_session(d) for d in TRADING_DATES_DEC_2026[:-1]]
        history = {"2330": rows}
        with patch.object(hr, "fetch_institutional", return_value={"foreign_net": 100, "total_net": 100, "inst_source": "twse_t86"}), \
             patch.object(hr, "fetch_margin", return_value={}), \
             patch.object(hr, "fetch_volume_history", return_value={"20261223": 1000}), \
             patch.object(hr, "fetch_finmind_history", return_value=[]), \
             patch.object(hr, "fetch_margin_history_finmind", return_value={}):
            out = hr.analyze_holding("2330", "台積電", False, history, date="20261223", trading_dates=TRADING_DATES_DEC_2026)
        self.assertIsNone(out["margin_balance"])
        self.assertIsNone(out["margin_shrink"])
        self.assertIsNone(out["signals"]["margin_shrink"])
        self.assertEqual(out["signals_available"], 5)
        self.assertEqual(out["data_status"], "incomplete")

    def test_genuine_zero_balance_and_zero_flows_are_preserved(self):
        dates = TRADING_DATES_DEC_2026[-21:]
        rows = [
            _make_session(d, foreign_net=100, total_net=0 if d == dates[-1] else 100, volume=1000, margin_balance=500, margin_prev=400)
            for d in dates[:-1]
        ]
        # Total_net=0 must NOT fall back to foreign_net=500 in calc_concentration
        rows_with_zero_total = rows[-4:] + [
            _make_session(dates[-1], foreign_net=500, total_net=0, volume=1000, margin_balance=0, margin_prev=100, margin_source="twse_mi_margn")
        ]
        self.assertEqual(hr.calc_concentration(rows_with_zero_total, 5, dates[-5:]), 8.0)  # (100*4 + 0) / 5000 * 100

        # Verified margin_balance=0 is preserved (not treated as missing/legacy) and shrink from 100 -> 0 is True
        history = {"TEST": rows}
        with patch.object(hr, "fetch_institutional", return_value={"foreign_net": 0, "total_net": 0, "inst_source": "twse_t86", "inst_complete": True}), \
             patch.object(hr, "fetch_margin", return_value={"margin_balance": 0, "margin_prev": 100, "short_balance": 0, "margin_shrink": True, "margin_date": dates[-1], "margin_source": "twse_mi_margn"}), \
             patch.object(hr, "fetch_volume_history", return_value={dates[-1]: 1000}), \
             patch.object(hr, "fetch_finmind_history", return_value=[]), \
             patch.object(hr, "fetch_margin_history_finmind", return_value={}):
            out = hr.analyze_holding("TEST", "測試", False, history, date=dates[-1], trading_dates=dates)
        self.assertEqual(out["margin_balance"], 0)
        self.assertEqual(out["short_balance"], 0)
        self.assertTrue(out["margin_shrink"])
        self.assertEqual(out["streak"], 0)
        self.assertTrue(out["streak_complete"])
        self.assertEqual(out["data_status"], "complete")
        self.assertEqual(out["signals_available"], 6)
        self.assertEqual(out["history_5d"][-1]["margin_balance"], 0)
        self.assertFalse(out["history_5d"][-1]["missing"])

    def test_rerun_merges_delayed_margin_and_backfills_legacy_zero(self):
        dates = TRADING_DATES_DEC_2026[-5:]
        history = {
            "2330": [
                {"date": dates[0], "foreign_net": 10, "total_net": 10, "volume": 1000, "margin_balance": 0, "short_balance": 0},  # legacy bogus 0
                _make_session(dates[1], margin_balance=0, margin_prev=0, margin_source="finmind"),  # verified genuine 0
                _make_session(dates[2]),
                _make_session(dates[3]),
                {"date": dates[4], "foreign_net": 50, "total_net": 60, "volume": 1000, "inst_source": "twse_t86"},  # missing today margin
            ]
        }
        with patch.object(hr, "fetch_institutional", return_value={"foreign_net": 50, "total_net": 60, "inst_source": "twse_t86", "inst_complete": True}), \
             patch.object(hr, "fetch_margin", return_value={"margin_balance": 27988, "margin_prev": 27968, "short_balance": 16, "margin_shrink": False, "margin_date": dates[4], "margin_source": "twse_mi_margn"}), \
             patch.object(hr, "fetch_volume_history", return_value={dates[4]: 1000}), \
             patch.object(hr, "fetch_finmind_history", return_value=[]), \
             patch.object(hr, "fetch_margin_history_finmind", return_value={
                 dates[0]: {"margin_balance": 27413, "margin_prev": 27964, "short_balance": 26, "margin_date": dates[0], "margin_source": "finmind"},
                 dates[1]: {"margin_balance": 99999, "short_balance": 99, "margin_date": dates[1], "margin_source": "finmind"},
             }):
            out = hr.analyze_holding("2330", "台積電", False, history, date=dates[4], trading_dates=TRADING_DATES_DEC_2026)

        by_date = {r["date"]: r for r in history["2330"]}
        self.assertEqual(by_date[dates[0]]["margin_balance"], 27413)  # legacy bogus 0 refreshed
        self.assertEqual(by_date[dates[0]]["margin_prev"], 27964)
        self.assertEqual(by_date[dates[0]]["margin_source"], "finmind")
        self.assertEqual(by_date[dates[1]]["margin_balance"], 0)      # verified genuine 0 NOT overwritten
        self.assertEqual(out["margin_balance"], 27988)                # delayed today margin merged
        self.assertFalse(out["margin_shrink"])

    def test_stale_nonzero_margin_never_relabeled_and_replaced_atomically(self):
        # Exact M repro: old 006208 20261221 has stale nonzero 694 (no margin_date/margin_source); actual is 700.
        stale_entry = {
            "date": "20261221",
            "foreign_buy": 223, "foreign_sell": 1291, "foreign_net": -1069,
            "trust_net": 0, "dealer_net": 1151, "total_net": 83,
            "margin_balance": 694, "margin_prev": 678, "short_balance": 1, "margin_shrink": False,
            "volume": 4463,
        }
        # _merge_entry MUST NEVER certify stale 694 with incoming margin_date/margin_source
        merged = copy.deepcopy(stale_entry)
        hr._merge_entry(merged, {
            "margin_balance": 700, "margin_prev": 694, "short_balance": 1,
            "margin_shrink": False, "margin_date": "20261221", "margin_source": "finmind",
        })
        self.assertEqual(merged["margin_balance"], 694)
        self.assertIsNone(merged.get("margin_date"))
        self.assertIsNone(merged.get("margin_source"))
        self.assertIsNone(hr.normalized_margin_balance(merged))
        self.assertTrue(hr.needs_margin_refresh(merged))

        # analyze_holding refreshes unverified nonzero legacy margin atomically from official source
        history = {"006208": [copy.deepcopy(stale_entry)]}
        with patch.object(hr, "fetch_institutional", return_value={"foreign_net": -770, "total_net": -2859, "inst_source": "twse_t86", "inst_complete": True}), \
             patch.object(hr, "fetch_margin", return_value={"margin_balance": 663, "margin_prev": 706, "short_balance": 1, "margin_shrink": True, "margin_date": "20261223", "margin_source": "twse_mi_margn"}), \
             patch.object(hr, "fetch_volume_history", return_value={"20261223": 5528}), \
             patch.object(hr, "fetch_finmind_history", return_value=[]), \
             patch.object(hr, "fetch_margin_history_finmind", return_value={
                 "20261221": {"margin_balance": 700, "margin_prev": 694, "short_balance": 1, "margin_date": "20261221", "margin_source": "finmind"},
             }):
            out = hr.analyze_holding("006208", "富邦台50", True, history, date="20261223", trading_dates=TRADING_DATES_DEC_2026)

        rec_21 = next(r for r in history["006208"] if r["date"] == "20261221")
        self.assertEqual(rec_21["margin_balance"], 700)
        self.assertEqual(rec_21["margin_prev"], 694)
        self.assertEqual(rec_21["short_balance"], 1)
        self.assertFalse(rec_21["margin_shrink"])
        self.assertEqual(rec_21["margin_date"], "20261221")
        self.assertEqual(rec_21["margin_source"], "finmind")
        self.assertEqual(next(d for d in out["history_5d"] if d["date"] == "20261221")["margin_balance"], 700)

        # Same-day verified revision replaces earlier verified same-day value atomically (clearing stale margin_prev)
        verified_today = {
            "date": "20261223", "foreign_net": -770, "total_net": -2859, "volume": 5528,
            "margin_balance": 660, "margin_prev": 700, "short_balance": 2, "margin_shrink": True,
            "margin_date": "20261223", "margin_source": "twse_mi_margn", "inst_complete": True,
        }
        history_rev = {"006208": [verified_today]}
        with patch.object(hr, "fetch_institutional", return_value={"foreign_net": -770, "total_net": -2859, "inst_source": "twse_t86", "inst_complete": True}), \
             patch.object(hr, "fetch_margin", return_value={"margin_balance": 663, "margin_prev": None, "short_balance": 1, "margin_shrink": None, "margin_date": "20261223", "margin_source": "twse_mi_margn"}), \
             patch.object(hr, "fetch_volume_history", return_value={"20261223": 5528}), \
             patch.object(hr, "fetch_finmind_history", return_value=[]), \
             patch.object(hr, "fetch_margin_history_finmind", return_value={}):
            rev_out = hr.analyze_holding("006208", "富邦台50", True, history_rev, date="20261223", trading_dates=TRADING_DATES_DEC_2026)

        self.assertEqual(rev_out["margin_balance"], 663)
        self.assertEqual(rev_out["short_balance"], 1)
        self.assertIsNone(history_rev["006208"][0]["margin_prev"])
        self.assertIsNone(rev_out["margin_shrink"])

    def test_partial_finmind_institutional_response_never_sums_total(self):
        # Exact M repro: Foreign_Investor valid (buy=5000, sell=0), Investment_Trust missing buy
        partial = hr._aggregate_finmind_inst_records([
            {"name": "Foreign_Investor", "buy": 5000, "sell": 0},
            {"name": "Investment_Trust", "sell": 0},
        ])
        self.assertEqual(partial["foreign_net"], 5)
        self.assertIsNone(partial["trust_net"])
        self.assertIsNone(partial["dealer_net"])
        self.assertIsNone(partial["total_net"])
        self.assertFalse(partial["inst_complete"])

        # Bad Foreign_Dealer_Self invalidates foreign_net and total_net
        bad_foreign = hr._aggregate_finmind_inst_records([
            {"name": "Foreign_Investor", "buy": 5000, "sell": 0},
            {"name": "Foreign_Dealer_Self", "buy": None, "sell": 0},
            {"name": "Investment_Trust", "buy": 0, "sell": 0},
            {"name": "Dealer_self", "buy": 0, "sell": 0},
            {"name": "Dealer_Hedging", "buy": 0, "sell": 0},
        ])
        self.assertIsNone(bad_foreign["foreign_net"])
        self.assertEqual(bad_foreign["trust_net"], 0)
        self.assertEqual(bad_foreign["dealer_net"], 0)
        self.assertIsNone(bad_foreign["total_net"])
        self.assertFalse(bad_foreign["inst_complete"])

        # Complete coverage with explicit zeros succeeds
        complete = hr._aggregate_finmind_inst_records([
            {"name": "Foreign_Investor", "buy": 5000, "sell": 0},
            {"name": "Investment_Trust", "buy": 0, "sell": 0},
            {"name": "Dealer_self", "buy": 0, "sell": 0},
            {"name": "Dealer_Hedging", "buy": 0, "sell": 0},
        ])
        self.assertEqual(complete["foreign_net"], 5)
        self.assertEqual(complete["trust_net"], 0)
        self.assertEqual(complete["dealer_net"], 0)
        self.assertEqual(complete["total_net"], 5)
        self.assertTrue(complete["inst_complete"])

        # Telegram formatter must NOT turn missing total_net into foreign_net
        msg = hr.format_telegram([{
            "code": "2330", "name": "台積電", "is_etf": False,
            "foreign_net": 5, "total_net": None, "margin_balance": None, "short_balance": None,
            "conc_5d": None, "conc_20d": None, "streak": None, "streak_complete": False,
            "exhaustion": 1, "signals_available": 1, "data_status": "incomplete", "calendar_verified": False,
            "signals": {"foreign_flip": True, "total_positive": None, "conc5_rising": None, "conc20_positive": None, "margin_shrink": None, "price_support": None},
            "history_5d": [
                {"date": "20261222", "foreign_net": 100, "total_net": None, "missing": False},
                {"date": "20261223", "foreign_net": 5, "total_net": None, "missing": False},
            ],
        }], "20261223")
        self.assertIn("1/6 已確認（1/6 可用", msg)
        self.assertIn("近期三法人：-- → --", msg)
        self.assertNotIn("強烈確認", msg)

    def test_stale_or_missing_calendar_suppresses_signals_and_never_uses_weekday_fallback(self):
        # Exact M repro 1: calendar ending 12/23 for analysis on 12/24 is stale (NOT official)
        dates, src = hr.get_expected_trading_dates("20261224", 21, TRADING_DATES_DEC_2026)
        self.assertEqual(dates, [])
        self.assertEqual(src, "unverified_stale")

        # Exact M repro 2: missing calendar on 12/28 must NOT fall back to weekdays including 12/25 holiday
        dates_no_cal, src_no_cal = hr.get_expected_trading_dates("20261228", 5, None)
        self.assertEqual(dates_no_cal, [])
        self.assertEqual(src_no_cal, "unverified")

        # analyze_holding with stale calendar suppresses conc/streak and does not substitute older days
        rows = [_make_session(d) for d in TRADING_DATES_DEC_2026]
        history = {"2330": rows}
        with patch.object(hr, "fetch_institutional", return_value={"foreign_net": 100, "total_net": 100, "inst_source": "twse_t86", "inst_complete": True}), \
             patch.object(hr, "fetch_margin", return_value={"margin_balance": 28000, "margin_prev": 27988, "short_balance": 16, "margin_shrink": False, "margin_date": "20261224", "margin_source": "twse_mi_margn"}), \
             patch.object(hr, "fetch_volume_history", return_value={"20261224": 1000}), \
             patch.object(hr, "fetch_finmind_history", return_value=[]), \
             patch.object(hr, "fetch_margin_history_finmind", return_value={}):
            out = hr.analyze_holding("2330", "台積電", False, history, date="20261224", trading_dates=TRADING_DATES_DEC_2026)

        self.assertFalse(out["calendar_verified"])
        self.assertEqual(out["calendar_source"], "unverified_stale")
        self.assertIsNone(out["conc_5d"])
        self.assertIsNone(out["conc_20d"])
        self.assertIsNone(out["signals"]["conc5_rising"])
        self.assertIsNone(out["signals"]["conc20_positive"])
        self.assertIsNone(out["streak"])
        self.assertFalse(out["streak_complete"])
        self.assertFalse(out["history_complete_5d"])
        self.assertFalse(out["history_complete_20d"])
        self.assertEqual(out["data_status"], "incomplete")
        self.assertEqual([d["date"] for d in out["history_5d"]], ["20261224"])
        self.assertTrue(out["history_5d"][0]["calendar_unverified"])


if __name__ == "__main__":
    unittest.main()
