import json
from pathlib import Path
import unittest
from unittest.mock import patch

import pandas as pd

import morning_report as report


ROOT = Path(__file__).resolve().parents[1]


class MorningReportTests(unittest.TestCase):
    def test_market_and_stock_dates_and_fields(self):
        dates = pd.date_range("2026-11-18", periods=22, freq="B").strftime("%Y-%m-%d").tolist()
        futures = pd.DataFrame([
            {"date": dates[-2], "institutional_investors": "外資", "long_open_interest_balance_volume": 100, "short_open_interest_balance_volume": 80},
            {"date": dates[-1], "institutional_investors": "外資", "long_open_interest_balance_volume": 110, "short_open_interest_balance_volume": 85},
        ])
        total_margin = pd.DataFrame([{"date": dates[-1], "name": "MarginPurchaseMoney", "TodayBalance": 400000000000, "YesBalance": 399000000000}])
        margin = pd.DataFrame([
            {"date": dates[-2], "MarginPurchaseTodayBalance": 100, "ShortSaleTodayBalance": 10},
            {"date": dates[-1], "MarginPurchaseTodayBalance": 110, "ShortSaleTodayBalance": 11},
        ])
        prices = pd.DataFrame([{"date": day, "close": 100 + i, "Trading_Volume": 1000} for i, day in enumerate(dates)])

        def dataset(name, code=None):
            return {
                "TaiwanFuturesInstitutionalInvestors": futures,
                "TaiwanStockTotalMarginPurchaseShortSale": total_margin,
                "TaiwanStockMarginPurchaseShortSale": margin,
                "TaiwanStockPrice": prices,
            }[name].copy()

        with patch.object(report, "get_finmind_data", side_effect=dataset):
            market = report.fetch_market()
            stock = report.fetch_stock("006208", "富邦台50")
        self.assertEqual(market["date"], dates[-1])
        self.assertEqual(market["margin_total_date"], dates[-1])
        self.assertEqual(market["futures_net"], 25)
        self.assertEqual(stock["as_of_date"], dates[-1])
        self.assertEqual(stock["margin"], 110)
        self.assertEqual(stock["short_sale"], 11)
        self.assertEqual(stock["price_close"], 121.0)
        self.assertNotIn("api.telegram.org", (ROOT / "morning_report.py").read_text(encoding="utf-8"))

    def test_site_renders_morning_section_at_phone_and_desktop_widths(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("Playwright unavailable")
        sample = {
            "market": {"date": "2026-12-17", "futures_net": -99571,
                       "margin_total_date": "2026-12-17", "margin_total_yi": 4196.47},
            "stocks": [{"code": code, "ok": True, "as_of_date": "2026-12-17",
                        "margin": 100, "short_sale": 10} for code in ("006208", "2330", "00878")],
        }
        holdings = json.loads((ROOT / "watchlist.json").read_text(encoding="utf-8"))
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe", headless=True, timeout=15000)
            try:
                for width in (390, 1280):
                    page = browser.new_page(viewport={"width": width, "height": 900})
                    def route(request):
                        path = request.request.url
                        data = sample if path.endswith("data/report.json") else holdings if path.endswith("watchlist.json") else {}
                        request.fulfill(status=200, content_type="application/json", body=json.dumps(data), headers={"Access-Control-Allow-Origin": "*"})
                    page.route("https://api.github.com/repos/dksbluesky/dk_stock_watch_claude/contents/**", route)
                    page.goto((ROOT / "index.html").as_uri(), wait_until="domcontentloaded", timeout=15000)
                    page.locator("#morning-content .card").first.wait_for(timeout=10000)
                    content = page.locator("#morning-content").inner_text()
                    for label in ("TX Net OI", "Margin Balance", "Short Balance", "Data Date"):
                        self.assertIn(label, content)
                    self.assertIn("2026-12-17", content)
                    self.assertNotIn("00981A", content)
                    self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), width)
                    page.close()
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
