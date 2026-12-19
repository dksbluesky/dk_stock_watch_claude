"""FinMind morning snapshot, ported from dk-stock-watch-gemini without Telegram."""

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import requests


API_URL = "https://api.finmindtrade.com/api/v4/data"


def get_finmind_data(dataset, data_id=None):
    token = os.getenv("FINMIND_TOKEN")
    if not token:
        raise ValueError("FINMIND_TOKEN is not configured")
    today = datetime.now(timezone(timedelta(hours=8)))
    params = {
        "dataset": dataset,
        "start_date": (today - timedelta(days=40)).strftime("%Y-%m-%d"),
        "token": token,
    }
    if data_id:
        params["data_id"] = data_id
    response = requests.get(API_URL, params=params, timeout=30)
    response.raise_for_status()
    payload = response.json()
    if payload.get("status") != 200:
        raise ValueError(f"FinMind {dataset}: {payload.get('msg', payload.get('status'))}")
    return pd.DataFrame(payload.get("data", []))


def _parse_twse_num(val):
    return int(str(val).replace(",", "").strip())


def fetch_institutional_flows(target_date):
    base_dt = datetime.strptime(target_date, "%Y-%m-%d")
    for offset in range(10):
        dt = base_dt - timedelta(days=offset)
        day_str = dt.strftime("%Y%m%d")
        try:
            resp = requests.get(
                "https://www.twse.com.tw/rwd/zh/fund/BFI82U",
                params={"dayDate": day_str, "type": "day", "response": "json"},
                timeout=15,
            )
            resp.raise_for_status()
            payload = resp.json()
        except Exception:
            continue
        if payload.get("stat") != "OK" or not payload.get("data"):
            continue
        rows = {str(r[0]).strip(): _parse_twse_num(r[3]) for r in payload["data"] if len(r) >= 4}
        foreign = rows.get("外資及陸資(不含外資自營商)")
        trust = rows.get("投信")
        total = rows.get("合計")
        if "自營商(自行買賣)" in rows or "自營商(避險)" in rows:
            dealer = rows.get("自營商(自行買賣)", 0) + rows.get("自營商(避險)", 0)
        else:
            dealer = rows.get("自營商")
        if None in (foreign, trust, dealer, total):
            continue
        return {
            "inst_foreign_yi": round(foreign / 1e8, 1),
            "inst_trust_yi": round(trust / 1e8, 1),
            "inst_dealer_yi": round(dealer / 1e8, 1),
            "inst_total_yi": round(total / 1e8, 1),
            "inst_date": dt.strftime("%Y-%m-%d"),
        }
    return {
        "inst_foreign_yi": None,
        "inst_trust_yi": None,
        "inst_dealer_yi": None,
        "inst_total_yi": None,
        "inst_date": None,
    }


def fetch_market():
    futures = get_finmind_data("TaiwanFuturesInstitutionalInvestors", "TX")
    for column in ("institutional_investors", "name"):
        if column in futures.columns:
            futures = futures[futures[column].str.contains("外資", na=False)]
            break
    futures = futures.sort_values("date")
    if len(futures) < 2:
        raise ValueError("TX institutional position data is incomplete")
    net = futures["long_open_interest_balance_volume"] - futures["short_open_interest_balance_volume"]

    margin = get_finmind_data("TaiwanStockTotalMarginPurchaseShortSale")
    margin = margin[margin["name"] == "MarginPurchaseMoney"].sort_values("date")
    if margin.empty:
        raise ValueError("Market margin balance is unavailable")
    latest_margin = margin.iloc[-1]
    margin_diff = round((latest_margin["TodayBalance"] - latest_margin["YesBalance"]) / 1e8, 2)
    market_date = str(futures.iloc[-1]["date"])
    inst = fetch_institutional_flows(market_date)
    return {
        "date": market_date,
        "futures_net": int(net.iloc[-1]),
        "futures_diff": int(net.iloc[-1] - net.iloc[-2]),
        "margin_total_date": str(latest_margin["date"]),
        "margin_total_yi": round(latest_margin["TodayBalance"] / 1e8, 2),
        "margin_total_diff_yi": margin_diff,
        "margin_total_sentiment": "轉向積極" if margin_diff > 0 else "趨於保守",
        **inst,
    }


def fetch_stock(code, name):
    margin = get_finmind_data("TaiwanStockMarginPurchaseShortSale", code).sort_values("date")
    prices = get_finmind_data("TaiwanStockPrice", code).sort_values("date").reset_index(drop=True)
    if len(margin) < 2 or len(prices) < 2:
        raise ValueError(f"Insufficient margin or price history for {code}")
    current, previous = margin.iloc[-1], margin.iloc[-2]
    date = str(current["date"])
    matches = prices.index[prices["date"] == date]
    if not len(matches) or matches[0] == 0:
        raise ValueError(f"Price and margin dates do not align for {code}: {date}")
    i = matches[0]
    margin_now = int(current["MarginPurchaseTodayBalance"])
    margin_previous = int(previous["MarginPurchaseTodayBalance"])
    short_now = int(current["ShortSaleTodayBalance"])
    short_previous = int(previous["ShortSaleTodayBalance"])
    ratio = short_now / margin_now * 100 if margin_now else 0
    previous_ratio = short_previous / margin_previous * 100 if margin_previous else 0
    ratio_diff = round(ratio - previous_ratio, 2)
    close = float(prices.iloc[i]["close"])
    price_change = round(close - float(prices.iloc[i - 1]["close"]), 2)
    ratio_up, price_up = ratio_diff > 0, price_change > 0
    if ratio_up and price_up:
        situation = "🔥 軋空啟動：空方被迫買回，助長多頭氣勢。"
    elif not ratio_up and not price_up:
        situation = "⚠️ 殺多盤：多方認賠殺出，融資斷頭壓力大。"
    elif ratio_up and not price_up:
        situation = "🐻 空頭壓制：看空者眾且判斷正確，股價積弱不振。"
    else:
        situation = "🏳️ 軋空結束：空方已投降補回，後續推升力道減弱。"
    volume_average = prices["Trading_Volume"].rolling(20).mean().iloc[i]
    volume_ratio = float(prices.iloc[i]["Trading_Volume"] / volume_average)
    abnormal = volume_ratio >= 1.5
    if price_change > 0 and abnormal:
        volume_analysis = f"🚀 異常放量上漲 ({volume_ratio:.1f}倍量)，若券資比同步升高則具備軋空潛力。"
    elif price_change < 0 and abnormal:
        volume_analysis = f"⚠️ 異常放量下跌 ({volume_ratio:.1f}倍量)，需注意籌碼鬆動風險。"
    else:
        volume_analysis = "🛡️ 量能平穩，盤勢處於區間震盪。"
    return {
        "code": code, "name": name, "ok": True, "as_of_date": date,
        "margin": margin_now, "margin_diff": margin_now - margin_previous,
        "short_sale": short_now, "short_sale_diff": short_now - short_previous,
        "chip_ratio_pct": round(ratio, 2), "chip_ratio_diff_pct": ratio_diff,
        "chip_situation": situation, "vol_ratio": round(volume_ratio, 2),
        "vol_abnormal": abnormal, "vol_analysis": volume_analysis,
        "price_close": close, "price_change": price_change,
        "latest_price_date": str(prices.iloc[-1]["date"]),
        "latest_price_close": float(prices.iloc[-1]["close"]),
    }


def main():
    holdings = json.loads(Path("watchlist.json").read_text(encoding="utf-8"))["holdings"]
    market = fetch_market()
    stocks = [fetch_stock(h["code"], h["name"]) for h in holdings]
    report = {
        "generated": datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M"),
        "market": market,
        "stocks": stocks,
    }
    destination = Path("data/report.json")
    destination.parent.mkdir(exist_ok=True)
    destination.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    write_local_fallback()
    print(f"Updated {destination}: TX={market['date']}; stocks={[s['as_of_date'] for s in stocks]}")


def write_local_fallback():
    """Keep file:// previews usable without changing live-first fetching."""
    paths = {
        "report": "data/report.json",
        "holding": "data/holding_radar.json",
        "wash": "data/wash_radar.json",
        "revenue": "data/revenue.json",
        "watchlist": "watchlist.json",
    }
    snapshot = {key: json.loads(Path(path).read_text(encoding="utf-8"))
                for key, path in paths.items()}
    Path("data/report-fallback.js").write_text(
        "window.STOCK_LOCAL_FALLBACK = " + json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")) + ";\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
