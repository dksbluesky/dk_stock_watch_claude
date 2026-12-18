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
        sample = json.loads((ROOT / "data/report.json").read_text(encoding="utf-8"))
        online_sample = json.loads(json.dumps(sample))
        online_sample["market"]["futures_net"] = 123456
        holdings = json.loads((ROOT / "watchlist.json").read_text(encoding="utf-8"))
        actual_holding = json.loads((ROOT / "data/holding_radar.json").read_text(encoding="utf-8"))
        date = sample["stocks"][0]["as_of_date"]
        chips = {"holdings": [{"code": code, "date": date.replace('-', ''), "exhaustion": 5,
                              "foreign_net": 10, "total_net": 20, "conc_5d": 1,
                              "conc_20d": 2, "margin_balance": 100,
                              "signals": {}, "history_5d": [{"total_net": 10}, {"total_net": 20}]}
                             for code in ("2330", "006208", "00878")]}
        wash = {"generated": date.replace("-", "/") + " 12:00",
                "results": [{"code": code, "score": 3} for code in ("2330", "006208", "00878")]}
        preview = ROOT / ".preview"
        preview.mkdir(exist_ok=True)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe", headless=True, args=["--no-sandbox", "--disable-gpu"], timeout=15000)
            try:
                for width in (390, 1280):
                    page = browser.new_page(viewport={"width": width, "height": 900})
                    def route(request):
                        path = request.request.url
                        data = online_sample if path.endswith("data/report.json") else holdings if path.endswith("watchlist.json") else chips if path.endswith("data/holding_radar.json") else wash if path.endswith("data/wash_radar.json") else {}
                        request.fulfill(status=200, content_type="application/json", body=json.dumps(data), headers={"Access-Control-Allow-Origin": "*"})
                    page.route("https://api.github.com/repos/dksbluesky/dk_stock_watch_claude/contents/**", route)
                    page.goto((ROOT / "index.html").as_uri(), wait_until="domcontentloaded", timeout=15000)
                    self.assertEqual([t.inner_text() for t in page.locator('.tabs .tab').all()],
                                     ['大盤 Market', '2330', '006208', '00878', '營收 Revenue', '說明 Guide'])
                    page.locator("#tab-market .card").first.wait_for(timeout=10000)
                    self.assertIn('123,456', page.locator('#tab-market').inner_text())
                    page.route("https://api.github.com/repos/dksbluesky/dk_stock_watch_claude/contents/**", lambda request: request.abort())
                    page.reload(wait_until="domcontentloaded", timeout=15000)
                    page.locator("#tab-market .card").first.wait_for(timeout=10000)
                    market = page.locator("#tab-market").inner_text()
                    self.assertIn("TX Net OI", market)
                    self.assertIn("Margin Balance", market)
                    self.assertIn("Data Date", market)
                    self.assertIn(f"{sample['market']['futures_net']:,}", market)
                    self.assertNotIn('123,456', market)
                    page.screenshot(path=str(preview / f"market-{width}.png"), full_page=True)
                    page.locator('.tabs .tab', has_text='2330').click()
                    ticker = page.locator('#tab-2330').inner_text()
                    for label in ('最新收盤價 Latest Close', '分析日收盤價 Analysis Close',
                                  '券資比 Short/Margin Ratio', '融資餘額 Margin Balance',
                                  '借券餘額 Short Balance', '籌碼情境判定 Chip Scenario',
                                  '20MA 量能倍數 20MA Volume Multiple', '籌碼面專業解析 Chip Analysis',
                                  '① 外資買賣超 (Foreign Net)', '⑥ 守支撐 (Support Held)',
                                  '近期三法人 Recent Institutional Trend'):
                        self.assertIn(label, ticker)
                    self.assertIn(date, ticker)
                    close = next(s for s in sample['stocks'] if s['code'] == '2330')['latest_price_close']
                    self.assertIn(f"{close:.2f}", ticker)
                    score = next(h for h in actual_holding['holdings'] if h['code'] == '2330')['exhaustion']
                    self.assertIn(f'🔥 {score} 強烈訊號 Strong Signal', ticker)
                    self.assertNotIn('近期三法人 Recent Institutional Trend：—', ticker)
                    page.screenshot(path=str(preview / f"2330-{width}.png"), full_page=True)
                    self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), width)
                    page.close()
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
