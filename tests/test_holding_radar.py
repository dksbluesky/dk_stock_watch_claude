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


def _make_session(
    date,
    foreign_net=100,
    total_net=100,
    volume=1000,
    margin_balance=500,
    margin_prev=550,
    margin_source="twse_mi_margn",
    trust_net=0,
    dealer_net=0,
    inst_source="twse_t86",
    inst_complete=True,
):
    return {
        "date": date,
        "foreign_net": foreign_net,
        "trust_net": trust_net,
        "dealer_net": dealer_net,
        "total_net": total_net,
        "inst_date": date,
        "inst_source": inst_source,
        "inst_complete": inst_complete,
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
        history = json.loads((ROOT / "tests/fixtures/holding_history_dec23_snapshot.json").read_text(encoding="utf-8"))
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
            return {
                "foreign_net": row["foreign_net"],
                "trust_net": row.get("trust_net", 0),
                "dealer_net": row.get("dealer_net", 0),
                "total_net": row["total_net"],
                "inst_date": date,
                "inst_source": "twse_t86",
                "inst_complete": True,
            }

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
            self.assertIn("20261222", res["missing_dates_5d"])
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

        # Valid offset records (abs(total_net) < 30% * abs(foreign_net)) are NOT dropped from raw history
        # and are exposed as None (unknown) rather than certified until refreshed with provenance.
        dec21_006208 = next(d for d in r_006208["history_5d"] if d["date"] == "20261221")
        self.assertFalse(dec21_006208["missing"])
        self.assertIsNone(dec21_006208["foreign_net"])
        self.assertIsNone(dec21_006208["total_net"])
        self.assertIsNone(dec21_006208["margin_balance"])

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
        with patch.object(hr, "fetch_institutional", return_value={"foreign_net": 100, "trust_net": 0, "dealer_net": 0, "total_net": 100, "inst_date": "20261223", "inst_source": "twse_t86", "inst_complete": True}), \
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
        with patch.object(hr, "fetch_institutional", return_value={"foreign_net": 0, "trust_net": 0, "dealer_net": 0, "total_net": 0, "inst_date": dates[-1], "inst_source": "twse_t86", "inst_complete": True}), \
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
        with patch.object(hr, "fetch_institutional", return_value={"foreign_net": 50, "trust_net": 10, "dealer_net": 0, "total_net": 60, "inst_date": dates[4], "inst_source": "twse_t86", "inst_complete": True}), \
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
        with patch.object(hr, "fetch_institutional", return_value={"foreign_net": -770, "trust_net": 0, "dealer_net": -2089, "total_net": -2859, "inst_date": "20261223", "inst_source": "twse_t86", "inst_complete": True}), \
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
            "date": "20261223", "foreign_net": -770, "trust_net": 0, "dealer_net": -2089, "total_net": -2859, "volume": 5528,
            "margin_balance": 660, "margin_prev": 700, "short_balance": 2, "margin_shrink": True,
            "margin_date": "20261223", "margin_source": "twse_mi_margn",
            "inst_date": "20261223", "inst_source": "twse_t86", "inst_complete": True,
        }
        history_rev = {"006208": [verified_today]}
        with patch.object(hr, "fetch_institutional", return_value={"foreign_net": -770, "trust_net": 0, "dealer_net": -2089, "total_net": -2859, "inst_date": "20261223", "inst_source": "twse_t86", "inst_complete": True}), \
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
        # Missing Foreign_Dealer_Self must mark foreign_net and total_net as None (incomplete)
        missing_fds = hr._aggregate_finmind_inst_records([
            {"name": "Foreign_Investor", "buy": 5000, "sell": 0},
            {"name": "Investment_Trust", "buy": 0, "sell": 0},
            {"name": "Dealer_self", "buy": 0, "sell": 0},
            {"name": "Dealer_Hedging", "buy": 0, "sell": 0},
        ], inst_date="20261223")
        self.assertIsNone(missing_fds["foreign_net"])
        self.assertEqual(missing_fds["trust_net"], 0)
        self.assertEqual(missing_fds["dealer_net"], 0)
        self.assertIsNone(missing_fds["total_net"])
        self.assertFalse(missing_fds["inst_complete"])

        # Exact M repro: Foreign_Investor valid (buy=5000, sell=0), Investment_Trust missing buy, Foreign_Dealer_Self missing
        # All 3 category groups + total are incomplete, so {} is returned (no partial sum).
        partial = hr._aggregate_finmind_inst_records([
            {"name": "Foreign_Investor", "buy": 5000, "sell": 0},
            {"name": "Investment_Trust", "sell": 0},
        ], inst_date="20261223")
        self.assertEqual(partial, {})

        # With both foreign records valid, Investment_Trust missing buy still invalidates trust/total
        partial_with_fds = hr._aggregate_finmind_inst_records([
            {"name": "Foreign_Investor", "buy": 5000, "sell": 0},
            {"name": "Foreign_Dealer_Self", "buy": 0, "sell": 0},
            {"name": "Investment_Trust", "sell": 0},
        ], inst_date="20261223")
        self.assertEqual(partial_with_fds["foreign_net"], 5)
        self.assertIsNone(partial_with_fds["trust_net"])
        self.assertIsNone(partial_with_fds["dealer_net"])
        self.assertIsNone(partial_with_fds["total_net"])
        self.assertFalse(partial_with_fds["inst_complete"])

        # Bad Foreign_Dealer_Self invalidates foreign_net and total_net
        bad_foreign = hr._aggregate_finmind_inst_records([
            {"name": "Foreign_Investor", "buy": 5000, "sell": 0},
            {"name": "Foreign_Dealer_Self", "buy": None, "sell": 0},
            {"name": "Investment_Trust", "buy": 0, "sell": 0},
            {"name": "Dealer_self", "buy": 0, "sell": 0},
            {"name": "Dealer_Hedging", "buy": 0, "sell": 0},
        ], inst_date="20261223")
        self.assertIsNone(bad_foreign["foreign_net"])
        self.assertEqual(bad_foreign["trust_net"], 0)
        self.assertEqual(bad_foreign["dealer_net"], 0)
        self.assertIsNone(bad_foreign["total_net"])
        self.assertFalse(bad_foreign["inst_complete"])

        # Complete coverage of all 5 categories including explicit zero Foreign_Dealer_Self succeeds
        complete = hr._aggregate_finmind_inst_records([
            {"name": "Foreign_Investor", "buy": 5000, "sell": 0},
            {"name": "Foreign_Dealer_Self", "buy": 0, "sell": 0},
            {"name": "Investment_Trust", "buy": 0, "sell": 0},
            {"name": "Dealer_self", "buy": 0, "sell": 0},
            {"name": "Dealer_Hedging", "buy": 0, "sell": 0},
        ], inst_date="20261223")
        self.assertEqual(complete["foreign_net"], 5)
        self.assertEqual(complete["trust_net"], 0)
        self.assertEqual(complete["dealer_net"], 0)
        self.assertEqual(complete["total_net"], 5)
        self.assertEqual(complete["inst_date"], "20261223")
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

    def test_raw_share_aggregation_and_atomic_inst_provenance(self):
        # 1. Raw buy-minus-sell share aggregation before lot conversion:
        #    Per-row // 1000 would yield -5483; raw-share sum before // 1000 yields -5482.
        agg_2330 = hr._aggregate_finmind_inst_records([
            {"name": "Foreign_Investor", "buy": 10000000, "sell": 15482400},  # -5,482,400 shares
            {"name": "Foreign_Dealer_Self", "buy": 0, "sell": 0},             # 0
            {"name": "Investment_Trust", "buy": 500, "sell": 0},              # +500
            {"name": "Dealer_self", "buy": 200, "sell": 0},                   # +200
            {"name": "Dealer_Hedging", "buy": 100, "sell": 0},                # +100
        ], inst_date="20261222")
        self.assertTrue(agg_2330["inst_complete"])
        self.assertEqual(agg_2330["total_net"], -5482)
        self.assertEqual(agg_2330["foreign_net"], -5483)
        self.assertEqual(agg_2330["trust_net"], 0)
        self.assertEqual(agg_2330["dealer_net"], 0)

        # 2. Legacy unverified total=45 must NEVER receive inst_complete=True / inst_source via _merge_entry
        legacy = {
            "date": "20261222",
            "foreign_buy": 100, "foreign_sell": 50, "foreign_net": 50,
            "trust_buy": 0, "trust_sell": 0, "trust_net": 0,
            "dealer_net": -5, "total_net": 45,
            "volume": 1000,
        }
        corrected = {
            "date": "20261222",
            "foreign_net": 10, "trust_net": -10, "dealer_net": -5, "total_net": -5,
            "inst_date": "20261222", "inst_source": "finmind", "inst_complete": True,
        }
        merged = copy.deepcopy(legacy)
        hr._merge_entry(merged, corrected)
        self.assertEqual(merged["total_net"], 45)
        self.assertIsNone(merged.get("inst_complete"))
        self.assertIsNone(merged.get("inst_source"))
        self.assertIsNone(merged.get("inst_date"))
        self.assertIsNone(hr.normalized_inst_net(merged, "total_net"))
        self.assertFalse(hr._has_valid_conc_record(merged))

        # 3. Date-matched complete group atomically replaces legacy total=45 -> -5 and clears stale buy/sell
        atomic = copy.deepcopy(legacy)
        self.assertTrue(hr._apply_verified_inst(atomic, corrected, "20261222"))
        self.assertEqual(atomic["total_net"], -5)
        self.assertEqual(atomic["foreign_net"], 10)
        self.assertEqual(atomic["trust_net"], -10)
        self.assertEqual(atomic["dealer_net"], -5)
        self.assertIsNone(atomic["foreign_buy"])
        self.assertIsNone(atomic["foreign_sell"])
        self.assertIsNone(atomic["trust_buy"])
        self.assertIsNone(atomic["trust_sell"])
        self.assertEqual(atomic["inst_date"], "20261222")
        self.assertEqual(atomic["inst_source"], "finmind")
        self.assertTrue(atomic["inst_complete"])

        # 4. Partial refresh and mismatched inst_date MUST preserve existing verified record
        partial_refresh = {
            "date": "20261222",
            "foreign_net": 999, "trust_net": None, "dealer_net": None, "total_net": None,
            "inst_date": "20261222", "inst_source": "finmind", "inst_complete": False,
        }
        wrong_date = {**corrected, "inst_date": "20261221"}
        self.assertFalse(hr._apply_verified_inst(atomic, partial_refresh, "20261222"))
        self.assertFalse(hr._apply_verified_inst(atomic, wrong_date, "20261222"))
        self.assertEqual(atomic["total_net"], -5)
        self.assertEqual(atomic["foreign_net"], 10)
        self.assertTrue(atomic["inst_complete"])

        # 5. End-to-end analyze_holding replaces legacy total=45 with corrected -5 from FinMind
        history = {"2330": [copy.deepcopy(legacy)]}
        with patch.object(hr, "fetch_institutional", return_value={"foreign_net": -1, "trust_net": 0, "dealer_net": 0, "total_net": -1, "inst_date": "20261223", "inst_source": "twse_t86", "inst_complete": True}), \
             patch.object(hr, "fetch_margin", return_value={}), \
             patch.object(hr, "fetch_volume_history", return_value={"20261223": 1000}), \
             patch.object(hr, "fetch_finmind_history", return_value=[corrected]), \
             patch.object(hr, "fetch_margin_history_finmind", return_value={}):
            out = hr.analyze_holding("2330", "台積電", False, history, date="20261223", trading_dates=TRADING_DATES_DEC_2026)

        rec_22 = next(r for r in history["2330"] if r["date"] == "20261222")
        self.assertEqual(rec_22["total_net"], -5)
        self.assertTrue(rec_22["inst_complete"])
        self.assertEqual(next(d for d in out["history_5d"] if d["date"] == "20261222")["total_net"], -5)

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
        with patch.object(hr, "fetch_institutional", return_value={"foreign_net": 100, "trust_net": 0, "dealer_net": 0, "total_net": 100, "inst_date": "20261224", "inst_source": "twse_t86", "inst_complete": True}), \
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


class HoldingRadarScheduleAndCalendarTests(unittest.TestCase):
    def _complete_pub(self, date="20261228", zero_holding=False):
        def row(code, name, is_etf):
            fn = 0 if zero_holding else -10
            tn = 0 if zero_holding else 20
            mb = 0 if zero_holding else 500
            return {
                "code": code,
                "name": name,
                "is_etf": is_etf,
                "date": date,
                "foreign_net": fn,
                "total_net": tn,
                "margin_balance": mb,
                "short_balance": 0,
                "margin_shrink": True,
                "conc_5d": 1.0,
                "conc_20d": 2.0,
                "streak": 1,
                "streak_complete": True,
                "signals": {
                    "foreign_flip": False,
                    "total_positive": True,
                    "conc5_rising": False,
                    "conc20_positive": True,
                    "margin_shrink": True,
                    "price_support": True,
                },
                "signals_available": 6,
                "exhaustion": 3,
                "missing_dates_5d": [],
                "missing_dates_20d": [],
                "history_complete_5d": True,
                "history_complete_20d": True,
                "calendar_source": "official",
                "calendar_verified": True,
                "data_status": "complete",
                "history_5d": [{"date": date, "foreign_net": fn, "total_net": tn, "margin_balance": mb, "missing": False}],
            }
        return {
            "generated": f"{date[:4]}/{date[4:6]}/{date[6:]} 19:23",
            "date": date,
            "holdings": [
                row("006208", "富邦台50", True),
                row("2330", "台積電", False),
                row("00878", "國泰高股息", True),
            ],
        }

    def test_get_trading_date_respects_asia_taipei_midnight(self):
        from datetime import datetime, timezone
        # 2026-12-28 19:22 UTC = 2026-12-29 03:22 Asia/Taipei -> targets 20261228
        delayed_utc = datetime(2026, 12, 28, 19, 22, tzinfo=timezone.utc)
        self.assertEqual(hr.get_trading_date(delayed_utc), "20261228")
        # 2026-12-28 08:37 UTC = 2026-12-28 16:37 Asia/Taipei -> targets 20261228
        ontime_utc = datetime(2026, 12, 28, 8, 37, tzinfo=timezone.utc)
        self.assertEqual(hr.get_trading_date(ontime_utc), "20261228")

    def test_classify_trading_day_handles_normal_holiday_weekend_and_unknown(self):
        cal_with_future = TRADING_DATES_DEC_2026 + ["20261224", "20261228", "20261229", "20261230", "20261231", "20270104"]
        # Verified normal trading day (2026-12-28)
        d_open = hr.classify_trading_day("20261228", trading_dates=cal_with_future)
        self.assertEqual(d_open["status"], "trading_day")
        self.assertTrue(d_open["verified"])
        self.assertIn("20261228", d_open["trading_dates_up_to_date"])

        # Verified holidays (2026-12-25 Constitution Day, 2027-01-01 New Year's Day)
        for holiday in ("20261225", "20270101"):
            d_hol = hr.classify_trading_day(holiday, trading_dates=cal_with_future)
            self.assertEqual(d_hol["status"], "holiday")
            self.assertTrue(d_hol["verified"])
            self.assertEqual(d_hol["source"], "finmind_trading_date")

        # Exceptional Saturday session explicitly listed in official calendar
        d_makeup = hr.classify_trading_day("20261226", trading_dates=cal_with_future + ["20261226"])
        self.assertEqual(d_makeup["status"], "trading_day")
        self.assertTrue(d_makeup["verified"])

        # Unknown when calendar is missing on a weekday (never silently treated as open)
        d_missing = hr.classify_trading_day("20261228", trading_dates=None, twse_holidays=None)
        self.assertEqual(d_missing["status"], "unknown")
        self.assertFalse(d_missing["verified"])

        # Unknown when calendar is stale (ends before target weekday)
        d_stale = hr.classify_trading_day("20261228", trading_dates=["20261223", "20261224"], twse_holidays=None)
        self.assertEqual(d_stale["status"], "unknown")
        self.assertEqual(d_stale["source"], "unverified_stale")
        self.assertFalse(d_stale["verified"])

        # Unknown when FinMind list is sparse even if max date is after target weekday
        d_sparse = hr.classify_trading_day("20261228", trading_dates=["20261224", "20270104"], twse_holidays=None)
        self.assertEqual(d_sparse["status"], "unknown")
        self.assertEqual(d_sparse["source"], "unverified_incomplete")
        self.assertFalse(d_sparse["verified"])

        # Conflict: 2027-02-01 marked open/last-trading in TWSE but absent from FinMind
        d_conflict = hr.classify_trading_day(
            "20270201",
            trading_dates=["20270129", "20270210"],
            twse_holidays={"20270204"},
            twse_open_days={"20270201"},
        )
        self.assertEqual(d_conflict["status"], "unknown")
        self.assertEqual(d_conflict["source"], "calendar_conflict")
        self.assertFalse(d_conflict["verified"])

        # Holiday fallback via TWSE holidaySchedule even when FinMind is unavailable
        d_twse_hol = hr.classify_trading_day("20261225", trading_dates=None, twse_holidays={"20261225", "20270101"})
        self.assertEqual(d_twse_hol["status"], "holiday")
        self.assertEqual(d_twse_hol["source"], "twse_holiday_schedule")
        self.assertTrue(d_twse_hol["verified"])

    def test_fetch_twse_holidays_lowercase_ok_wrong_year_settlement_and_last_trading_day(self):
        # Actual TWSE API returns lowercase stat="ok", explicit open 2027-02-01, and
        # settlement-only closed rows 2027-02-02 / 2027-02-03 with empty remark column.
        payload_2027 = {
            "stat": "ok",
            "data": [
                ["2027-01-01", "中華民國開國紀念日", "依規定放假1日。"],
                ["2027-01-04", "國曆新年開始交易日", "照常交易"],
                ["2027-02-01", "農曆春節前最後交易日", ""],
                ["2027-02-02", "市場無交易，僅辦理結算交割作業。", ""],
                ["2027-02-03", "市場無交易，僅辦理結算交割作業。", ""],
                ["2027-02-04", "農曆春節", "無交易，僅辦理結算交割。"],
            ],
        }
        with patch.object(hr.requests, "get", return_value=_mock_response(payload_2027)) as mock_get:
            info_2027 = hr.fetch_twse_holiday_schedule(2027)
        self.assertIn("date=20270101&response=json", mock_get.call_args.args[0])
        self.assertEqual(info_2027["source"], "twse_holiday_schedule")
        self.assertTrue(info_2027["year_covered"])
        self.assertIn("20270101", info_2027["holidays"])
        self.assertIn("20270202", info_2027["holidays"])
        self.assertIn("20270203", info_2027["holidays"])
        self.assertIn("20270204", info_2027["holidays"])
        self.assertNotIn("20270104", info_2027["holidays"])
        self.assertNotIn("20270201", info_2027["holidays"])
        self.assertIn("20270201", info_2027["open_days"])
        self.assertIn("20270104", info_2027["open_days"])

        # Both 2027-02-02 and 2027-02-03 classify as verified holiday even when FinMind is unavailable
        for d_closed in ("20270202", "20270203", "20270101"):
            cls = hr.classify_trading_day(
                d_closed,
                trading_dates=None,
                twse_holidays=info_2027["holidays"],
                twse_open_days=info_2027["open_days"],
            )
            self.assertEqual(cls["status"], "holiday")
            self.assertTrue(cls["verified"])

        # 2027-02-01 remains open/trading_day, never misclassified as holiday
        cls_open = hr.classify_trading_day(
            "20270201",
            trading_dates=None,
            twse_holidays=info_2027["holidays"],
            twse_open_days=info_2027["open_days"],
        )
        self.assertEqual(cls_open["status"], "trading_day")
        self.assertTrue(cls_open["verified"])

        # Wrong-year boundary: requesting 2026 (e.g. 2026-12-31) when TWSE returns only 2027 rows fails safe
        with patch.object(hr.requests, "get", return_value=_mock_response(payload_2027)) as mock_get_2026:
            wrong = hr.fetch_twse_holiday_schedule(2026)
        self.assertIn("date=20260101&response=json", mock_get_2026.call_args.args[0])
        self.assertEqual(wrong["source"], "wrong_year")
        self.assertFalse(wrong["year_covered"])
        self.assertIsNone(wrong["holidays"])
        cls_boundary = hr.classify_trading_day(
            "20261231",
            trading_dates=None,
            twse_holidays=wrong["holidays"],
            twse_open_days=wrong["open_days"],
        )
        self.assertEqual(cls_boundary["status"], "unknown")
        self.assertFalse(cls_boundary["verified"])

    def test_is_publication_complete_for_date_and_preserves_genuine_zeros(self):
        codes = ["006208", "2330", "00878"]
        ok, reason = hr.is_publication_complete_for_date(self._complete_pub("20261228", zero_holding=True), "20261228", codes)
        self.assertTrue(ok)
        self.assertEqual(reason, "complete")

        # Stale date
        ok_stale, r_stale = hr.is_publication_complete_for_date(self._complete_pub("20261224"), "20261228", codes)
        self.assertFalse(ok_stale)
        self.assertTrue(r_stale.startswith("stale_date:"))

        # Missing ticker
        partial = self._complete_pub("20261228")
        partial["holdings"] = [h for h in partial["holdings"] if h["code"] != "00878"]
        ok_part, r_part = hr.is_publication_complete_for_date(partial, "20261228", codes)
        self.assertFalse(ok_part)
        self.assertEqual(r_part, "missing_tickers:00878")

        # Incomplete data_status
        inc = self._complete_pub("20261228")
        inc["holdings"][1]["data_status"] = "incomplete"
        ok_inc, r_inc = hr.is_publication_complete_for_date(inc, "20261228", codes)
        self.assertFalse(ok_inc)
        self.assertIn("ticker_incomplete:2330", r_inc)

    def test_preflight_backup_overlap_skips_if_complete_and_manual_force_runs_same_date(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "holding_radar.json"
            out_path.write_text(json.dumps(self._complete_pub("20261228"), ensure_ascii=False), encoding="utf-8")
            env_backup = Path(tmp) / "env_backup"
            env_manual = Path(tmp) / "env_manual"

            with patch.object(hr, "OUTPUT_FILE", str(out_path)), \
                 patch.object(hr, "get_trading_date", return_value="20261228"), \
                 patch.object(hr, "resolve_day_status", return_value={
                     "date": "20261228", "status": "trading_day", "source": "finmind_trading_date",
                     "reason": "Listed", "verified": True, "trading_dates_up_to_date": ["20261228"],
                 }):
                with patch.dict("os.environ", {"GITHUB_ENV": str(env_backup)}, clear=False):
                    rc_backup = hr.run_preflight(skip_if_complete=True, requested_target_date="20261228")
                self.assertEqual(rc_backup, 0)
                self.assertIn("SKIP=true", env_backup.read_text(encoding="utf-8"))
                self.assertIn("SKIP_REASON=already_complete", env_backup.read_text(encoding="utf-8"))

                with patch.dict("os.environ", {"GITHUB_ENV": str(env_manual)}, clear=False):
                    rc_manual = hr.run_preflight(skip_if_complete=False, requested_target_date="20261228")
                self.assertEqual(rc_manual, 0)
                self.assertIn("SKIP=false", env_manual.read_text(encoding="utf-8"))

    def test_rejects_stale_and_future_target_dates_and_blocks_overwriting_newer_publication(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "holding_radar.json"
            sentinel_29 = json.dumps(self._complete_pub("20261229"), ensure_ascii=False, indent=2)
            out_path.write_text(sentinel_29, encoding="utf-8")

            # Exact M repro: existing complete 20261229, requested 20261228, computed 20261229
            # MUST reject for both backup/scheduled AND manual force (never rc=0 SKIP=false)
            for skip_flag in (True, False):
                env_f = Path(tmp) / f"env_older_{skip_flag}"
                with patch.object(hr, "OUTPUT_FILE", str(out_path)), \
                     patch.object(hr, "get_trading_date", return_value="20261229"), \
                     patch.dict("os.environ", {"GITHUB_ENV": str(env_f)}, clear=False):
                    rc = hr.run_preflight(skip_if_complete=skip_flag, requested_target_date="20261228")
                self.assertEqual(rc, 2)
                env_txt = env_f.read_text(encoding="utf-8")
                self.assertIn("SKIP=true", env_txt)
                self.assertIn("SKIP_REASON=older_than_published", env_txt)

                with patch.object(hr, "OUTPUT_FILE", str(out_path)), \
                     patch.object(hr, "get_trading_date", return_value="20261229"):
                    with self.assertRaises(RuntimeError):
                        hr.main(["--target-date", "20261228"] + (["--skip-if-complete"] if skip_flag else []))
                self.assertEqual(out_path.read_text(encoding="utf-8"), sentinel_29)

            # Future date rejected (requested 20261230 when computed 20261229)
            env_future = Path(tmp) / "env_future"
            with patch.object(hr, "OUTPUT_FILE", str(out_path)), \
                 patch.object(hr, "get_trading_date", return_value="20261229"), \
                 patch.dict("os.environ", {"GITHUB_ENV": str(env_future)}, clear=False):
                rc_f = hr.run_preflight(skip_if_complete=True, requested_target_date="20261230")
            self.assertEqual(rc_f, 2)
            self.assertIn("SKIP_REASON=future_target_date", env_future.read_text(encoding="utf-8"))

            # Stale backup date rejected even when existing file is still 20261228
            out_path.write_text(json.dumps(self._complete_pub("20261228"), ensure_ascii=False), encoding="utf-8")
            env_stale = Path(tmp) / "env_stale"
            with patch.object(hr, "OUTPUT_FILE", str(out_path)), \
                 patch.object(hr, "get_trading_date", return_value="20261229"), \
                 patch.dict("os.environ", {"GITHUB_ENV": str(env_stale)}, clear=False):
                rc_s = hr.run_preflight(skip_if_complete=True, requested_target_date="20261228")
            self.assertEqual(rc_s, 2)
            self.assertIn("SKIP_REASON=stale_target_date", env_stale.read_text(encoding="utf-8"))

    def test_pre_push_publish_safety_and_workflow_checks_out_latest_branch_tip(self):
        import tempfile
        # Workflow MUST checkout latest branch tip (ref: ${{ github.ref_name }}), not stale queued github.sha,
        # and run --check-publish-safety before commit/push.
        wf_text = (ROOT / ".github/workflows/daily_radar.yml").read_text(encoding="utf-8")
        self.assertIn("ref: ${{ github.ref_name }}", wf_text)
        self.assertIn("--check-publish-safety", wf_text)

        with tempfile.TemporaryDirectory() as tmp:
            # Stale queued run produced 20261228, but origin/main already published complete 20261229 -> reject!
            env_older = Path(tmp) / "env_push_older"
            with patch.object(hr, "get_trading_date", return_value="20261229"), \
                 patch.dict("os.environ", {"GITHUB_ENV": str(env_older)}, clear=False):
                rc_older = hr.check_publish_safety(
                    remote_data=self._complete_pub("20261229"),
                    local_data=self._complete_pub("20261228"),
                    skip_if_complete=True,
                )
            self.assertEqual(rc_older, 2)
            self.assertIn("SKIP=true", env_older.read_text(encoding="utf-8"))

            # Primary finished and published complete 20261229 while queued backup ran -> skip push cleanly!
            env_dup = Path(tmp) / "env_push_dup"
            with patch.object(hr, "get_trading_date", return_value="20261229"), \
                 patch.dict("os.environ", {"GITHUB_ENV": str(env_dup)}, clear=False):
                rc_dup = hr.check_publish_safety(
                    remote_data=self._complete_pub("20261229"),
                    local_data=self._complete_pub("20261229"),
                    skip_if_complete=True,
                )
            self.assertEqual(rc_dup, 0)
            self.assertIn("SKIP=true", env_dup.read_text(encoding="utf-8"))
            self.assertIn("SKIP_REASON=already_complete", env_dup.read_text(encoding="utf-8"))

    def test_check_publish_safety_fails_closed_on_remote_read_or_malformed_json(self):
        import subprocess
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            valid_local = self._complete_pub("20261229")

            # Exact M/S repro: git show origin/main:data/holding_radar.json returns rc=128, empty stdout
            cases = [
                ("rc128", subprocess.CompletedProcess(["git"], 128, stdout="", stderr="fatal"), "remote_read_failed"),
                ("empty", subprocess.CompletedProcess(["git"], 0, stdout="   \n", stderr=""), "remote_read_failed"),
                ("malformed", subprocess.CompletedProcess(["git"], 0, stdout="{bad json", stderr=""), "remote_json_invalid"),
                ("non_dict", subprocess.CompletedProcess(["git"], 0, stdout="[]", stderr=""), "remote_json_invalid"),
            ]
            for label, proc_result, expected_reason in cases:
                env_f = Path(tmp) / f"env_{label}"
                with patch.object(hr, "get_trading_date", return_value="20261229"), \
                     patch.object(hr.subprocess, "run", return_value=proc_result), \
                     patch.dict("os.environ", {"GITHUB_ENV": str(env_f)}, clear=False):
                    rc = hr.check_publish_safety(
                        remote_ref="origin/main",
                        local_data=valid_local,
                        skip_if_complete=True,
                    )
                self.assertEqual(rc, 2, f"Expected fail-closed rc=2 for {label}")
                env_txt = env_f.read_text(encoding="utf-8")
                self.assertIn("SKIP=true", env_txt)
                self.assertIn(f"SKIP_REASON={expected_reason}", env_txt)

    def test_competing_publish_between_check_and_push_aborts_non_fast_forward(self):
        import os
        import subprocess
        import tempfile
        wf_text = (ROOT / ".github/workflows/daily_radar.yml").read_text(encoding="utf-8")
        self.assertNotIn("git pull --rebase", wf_text)
        self.assertIn("CHECKED_REMOTE_SHA", wf_text)
        self.assertIn('git push origin "HEAD:${{ github.ref_name }}"', wf_text)

        def git(cwd, *args):
            return subprocess.run(
                ["git", *args],
                cwd=cwd,
                capture_output=True,
                text=True,
                check=False,
            )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            origin = tmp_path / "origin.git"
            worker = tmp_path / "worker"
            competitor = tmp_path / "competitor"

            self.assertEqual(git(tmp_path, "init", "--bare", str(origin)).returncode, 0)
            self.assertEqual(git(tmp_path, "clone", str(origin), str(worker)).returncode, 0)
            git(worker, "checkout", "-b", "main")
            git(worker, "config", "user.name", "test")
            git(worker, "config", "user.email", "test@example.com")
            (worker / "data").mkdir(parents=True, exist_ok=True)
            (worker / "data/holding_radar.json").write_text(
                json.dumps(self._complete_pub("20261228"), ensure_ascii=False), encoding="utf-8"
            )
            git(worker, "add", "data/holding_radar.json")
            self.assertEqual(git(worker, "commit", "-m", "T1 20261228").returncode, 0)
            self.assertEqual(git(worker, "push", "-u", "origin", "main").returncode, 0)

            self.assertEqual(git(tmp_path, "clone", "-b", "main", str(origin), str(competitor)).returncode, 0)
            git(competitor, "config", "user.name", "comp")
            git(competitor, "config", "user.email", "comp@example.com")

            # Worker produces local 20261229, fetches origin/main, pins CHECKED_SHA=T1, and passes safety check
            (worker / "data/holding_radar.json").write_text(
                json.dumps(self._complete_pub("20261229"), ensure_ascii=False), encoding="utf-8"
            )
            self.assertEqual(git(worker, "fetch", "origin", "main").returncode, 0)
            checked_sha = git(worker, "rev-parse", "origin/main").stdout.strip()

            prev_cwd = os.getcwd()
            try:
                os.chdir(worker)
                with patch.object(hr, "get_trading_date", return_value="20261229"):
                    rc = hr.check_publish_safety(remote_ref=checked_sha, skip_if_complete=True)
                self.assertEqual(rc, 0)
            finally:
                os.chdir(prev_cwd)

            # Competing publish advances origin/main from T1 -> T2 AFTER worker's check and BEFORE worker's push
            (competitor / "data/holding_radar.json").write_text(
                json.dumps(self._complete_pub("20261229"), ensure_ascii=False), encoding="utf-8"
            )
            git(competitor, "add", "data/holding_radar.json")
            self.assertEqual(git(competitor, "commit", "-m", "T2 competing publish").returncode, 0)
            self.assertEqual(git(competitor, "push", "origin", "main").returncode, 0)
            t2_sha = git(origin, "rev-parse", "refs/heads/main").stdout.strip()

            # Worker commits and attempts ordinary non-force push from exact checked tip (no git pull --rebase)
            git(worker, "add", "data/holding_radar.json")
            self.assertEqual(git(worker, "commit", "-m", "worker update").returncode, 0)
            if git(worker, "merge-base", "--is-ancestor", checked_sha, "HEAD").returncode != 0:
                self.assertEqual(git(worker, "rebase", checked_sha).returncode, 0)
            push_res = git(worker, "push", "origin", "HEAD:main")
            self.assertNotEqual(push_res.returncode, 0)
            # Competing T2 tip on origin/main remains untouched
            self.assertEqual(git(origin, "rev-parse", "refs/heads/main").stdout.strip(), t2_sha)

    def test_source_fetchers_reject_mismatched_trading_date(self):
        # T86 payload with wrong date must be rejected
        t86_wrong = {"stat": "OK", "date": "20261228", "data": [["2330"] + ["0"] * 18]}
        with patch.object(hr.requests, "get", return_value=_mock_response(t86_wrong)):
            self.assertEqual(hr.fetch_institutional("2330", "20261229"), {})

        # MI_MARGN payload with wrong date must be rejected
        margn_wrong = {"stat": "OK", "date": "20261228", "data": [["2330"] + ["100"] * 12]}
        with patch.object(hr.requests, "get", return_value=_mock_response(margn_wrong)):
            self.assertEqual(hr.fetch_margin("2330", "20261229"), {})

        # FinMind institutional payload with mismatched record date must be rejected
        fm_wrong = {
            "status": 200,
            "data": [
                {"date": "2026-12-28", "name": "Foreign_Investor", "buy": 1000, "sell": 0},
                {"date": "2026-12-28", "name": "Foreign_Dealer_Self", "buy": 0, "sell": 0},
                {"date": "2026-12-28", "name": "Investment_Trust", "buy": 0, "sell": 0},
                {"date": "2026-12-28", "name": "Dealer_self", "buy": 0, "sell": 0},
                {"date": "2026-12-28", "name": "Dealer_Hedging", "buy": 0, "sell": 0},
            ],
        }
        with patch.object(hr.requests, "get", return_value=_mock_response(fm_wrong)):
            self.assertEqual(hr.fetch_institutional_finmind("2330", "20261229"), {})

    def test_main_and_preflight_preserve_prior_json_on_holiday_and_unknown(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "holding_radar.json"
            hist_path = Path(tmp) / "holding_history.json"
            sentinel = json.dumps(self._complete_pub("20261224"), ensure_ascii=False, indent=2)
            out_path.write_text(sentinel, encoding="utf-8")
            hist_path.write_text("{}", encoding="utf-8")

            env_file = Path(tmp) / "github_env"
            with patch.object(hr, "OUTPUT_FILE", str(out_path)), \
                 patch.object(hr, "HISTORY_FILE", str(hist_path)), \
                 patch.object(hr, "get_trading_date", return_value="20261225"), \
                 patch.object(hr, "resolve_day_status", return_value={
                     "date": "20261225", "status": "holiday", "source": "finmind_trading_date",
                     "reason": "Market holiday", "verified": True, "trading_dates_up_to_date": ["20261224"],
                 }), \
                 patch.dict("os.environ", {"GITHUB_ENV": str(env_file)}, clear=False):
                rc = hr.run_preflight(skip_if_complete=True)
                self.assertEqual(rc, 0)
                self.assertIn("SKIP=true", env_file.read_text(encoding="utf-8"))
                self.assertIn("SKIP_REASON=holiday", env_file.read_text(encoding="utf-8"))
                # Calling main() directly on a holiday also exits cleanly without touching JSON
                hr.main([])
                self.assertEqual(out_path.read_text(encoding="utf-8"), sentinel)

            # Unknown calendar fails safe (preflight exit 2, main raises RuntimeError) and preserves JSON
            env_file2 = Path(tmp) / "github_env2"
            with patch.object(hr, "OUTPUT_FILE", str(out_path)), \
                 patch.object(hr, "HISTORY_FILE", str(hist_path)), \
                 patch.object(hr, "get_trading_date", return_value="20261228"), \
                 patch.object(hr, "resolve_day_status", return_value={
                     "date": "20261228", "status": "unknown", "source": "unverified",
                     "reason": "Calendar unavailable", "verified": False, "trading_dates_up_to_date": [],
                 }), \
                 patch.dict("os.environ", {"GITHUB_ENV": str(env_file2)}, clear=False):
                rc2 = hr.run_preflight(skip_if_complete=True)
                self.assertEqual(rc2, 2)
                self.assertIn("SKIP=true", env_file2.read_text(encoding="utf-8"))
                self.assertIn("SKIP_REASON=calendar_unknown", env_file2.read_text(encoding="utf-8"))
                with self.assertRaises(RuntimeError):
                    hr.main([])
                self.assertEqual(out_path.read_text(encoding="utf-8"), sentinel)


if __name__ == "__main__":
    unittest.main()
