# dk_stock_watch_claude

This repository is the single site for the stock radar and morning FinMind report. The former `dk-stock-watch-gemini` site is superseded; its repository is left untouched for DK to archive manually.

The existing `daily_radar.yml` runs on Taiwan trading weekdays at 16:30, 17:00, 18:00 and 19:00. It updates holding chips, wash radar and monthly revenue from the existing sources and calculations. `morning_report.yml` runs at 05:30 Taiwan time Tuesday–Saturday and updates `data/report.json` from FinMind using the existing `FINMIND_TOKEN` secret. GitHub Actions may delay either schedule; 05:30 is a buffer, not a delivery guarantee.

`morning_report.py` fetches TX foreign institutional net open interest (`TaiwanFuturesInstitutionalInvestors`), market-wide margin balance (`TaiwanStockTotalMarginPurchaseShortSale`), and each holding's margin/short balance and closing price (`TaiwanStockMarginPurchaseShortSale`, `TaiwanStockPrice`). Prices are aligned to each stock's margin data date. `market.date` is the TX date; the added `market.margin_total_date` is the market-wide margin date; each stock's `as_of_date` is its margin/price date. Other Gemini report field names are retained. Holdings are 006208, 2330 and 00878 in `watchlist.json`.

Telegram is disabled. Neither workflow sends Telegram messages or passes Telegram secrets.
