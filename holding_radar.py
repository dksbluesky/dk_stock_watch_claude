"""
持倉籌碼分析雷達 - dk edition
每天抓三大法人 + 分點買賣資料，計算外資耗盡訊號
推送到 Telegram + 儲存 JSON 供網頁顯示
"""

import requests
import urllib3
import json
import os
from datetime import datetime, timedelta, timezone
from collections import defaultdict

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ============================================================
# 設定區
# ============================================================
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
CHAT_ID = os.environ.get("CHAT_ID")
FINMIND_TOKEN   = os.environ.get("FINMIND_TOKEN", "")
TW_TZ = timezone(timedelta(hours=8))


def parse_optional_int(value, divide_by: int = 1) -> int | None:
    """解析整數；缺失或無效回傳 None，保留真正的 0。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value) // divide_by
    s = str(value).replace(",", "").strip()
    if s in ("", "-", "--", "N/A", "null", "None"):
        return None
    try:
        return int(s) // divide_by
    except ValueError:
        try:
            return int(float(s)) // divide_by
        except ValueError:
            return None


def load_holdings():
    """讀取 watchlist.json 的 holdings 清單"""
    wl_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "watchlist.json")
    try:
        with open(wl_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        holdings = [
            {"code": h["code"], "name": h.get("name", h["code"]), "is_etf": h.get("is_etf", False)}
            for h in data.get("holdings", [])
        ]
        if holdings:
            print(f"watchlist.json 載入：持倉 {len(holdings)} 支")
            return holdings
    except Exception as e:
        print(f"watchlist.json 載入失敗: {e}，使用預設清單")
    return [
        {"code": "2330", "name": "台積電",     "is_etf": False},
        {"code": "006208", "name": "富邦台50", "is_etf": True},
        {"code": "00878", "name": "國泰高股息","is_etf": True},
    ]


HOLDINGS = load_holdings()

HISTORY_FILE = "data/holding_history.json"
OUTPUT_FILE  = "data/holding_radar.json"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0.0.0 Safari/537.36",
}
# ============================================================


def send_telegram(text: str):
    if os.environ.get("DISABLE_TELEGRAM", "").lower() == "true":
        print("Telegram delivery disabled")
        return False
    if not TELEGRAM_TOKEN or not CHAT_ID:
        raise ValueError("TELEGRAM_TOKEN or CHAT_ID is not configured")
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    try:
        r = requests.post(url, json={
            "chat_id": CHAT_ID, "text": text, "parse_mode": "HTML"
        }, timeout=10, verify=False)
    except requests.RequestException as e:
        raise RuntimeError(f"Telegram request failed: {type(e).__name__}") from None
    try:
        result = r.json()
    except ValueError:
        raise RuntimeError("Telegram returned an invalid response") from None
    if not (200 <= r.status_code < 300 and result.get("ok") is True):
        raise RuntimeError(f"Telegram rejected message (HTTP {r.status_code})")
    return True


def get_trading_date():
    """取得最近交易日（台灣時間 UTC+8）。
    Workflow 排在 UTC 8:00 AM = 台灣 4:00 PM，T86 已發佈，直接用當日。"""
    tw_now = datetime.now(TW_TZ).replace(tzinfo=None)
    d = tw_now
    if d.hour < 16:          # 台灣 4PM 前用前一交易日
        d -= timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d.strftime("%Y%m%d")


def fetch_trading_dates(end_date: str, lookback_days: int = 60) -> list[str]:
    """從 FinMind TaiwanStockTradingDate 取得實際台股交易日清單（YYYYMMDD）。"""
    end_dt = datetime.strptime(end_date, "%Y%m%d").date()
    start_dt = end_dt - timedelta(days=lookback_days)
    url = "https://api.finmindtrade.com/api/v4/data"
    params = {
        "dataset":    "TaiwanStockTradingDate",
        "start_date": start_dt.strftime("%Y-%m-%d"),
        "end_date":   end_dt.strftime("%Y-%m-%d"),
    }
    if FINMIND_TOKEN:
        params["token"] = FINMIND_TOKEN
    try:
        r = requests.get(url, params=params, headers=HEADERS, timeout=20, verify=False)
        data = r.json()
        if data.get("status") != 200:
            return []
        dates = sorted({
            str(rec["date"]).replace("-", "")
            for rec in data.get("data", [])
            if rec.get("date")
        })
        return [d for d in dates if d <= end_date]
    except Exception as e:
        print(f"  FinMind 交易日曆抓取失敗: {e}")
        return []


def get_expected_trading_dates(
    end_date: str,
    count: int,
    trading_dates: list[str] | None = None,
) -> tuple[list[str], str]:
    """回傳截至 end_date（含當日）的實際最近 count 個官方交易日與日曆來源。
    若官方交易日曆不可用、過舊（未含 end_date）或筆數不足，回傳 ([], 'unverified*' )，
    不以舊交易日或可能誤含國定假日的工作日冒充官方交易日曆。"""
    if not trading_dates:
        return [], "unverified"
    eligible = sorted({d for d in trading_dates if d <= end_date})
    if not eligible:
        return [], "unverified"
    if end_date not in eligible:
        return [], "unverified_stale"
    if len(eligible) < count:
        return [], "unverified_incomplete"
    return eligible[-count:], "official"


# ── T86：當日三大法人 ────────────────────────────────────────
def fetch_institutional(code: str, date: str) -> dict:
    """
    T86 現為 19 欄（TWSE 新增外資自營商欄後索引位移）：
    [2-4] 外資(不含自營商)  [5-7] 外資自營商  [8-10] 投信
    [11] 自營商合計  [18] 三大法人合計
    """
    url = f"https://www.twse.com.tw/rwd/zh/fund/T86?response=json&date={date}&selectType=ALL"
    try:
        r = requests.get(url, headers=HEADERS, timeout=20, verify=False)
        if r.status_code != 200:
            return {}
        data = r.json()
        if data.get("stat") != "OK":
            return {}
        for row in data.get("data", []):
            if len(row) < 19:
                continue
            if str(row[0]).strip() == code:
                foreign_net = parse_optional_int(row[4], 1000)
                trust_net = parse_optional_int(row[10], 1000)
                dealer_net = parse_optional_int(row[11], 1000)
                total_net = parse_optional_int(row[18], 1000)
                if foreign_net is None and total_net is None:
                    return {}
                inst_complete = all(
                    v is not None for v in (foreign_net, trust_net, dealer_net, total_net)
                )
                return {
                    "foreign_buy":   parse_optional_int(row[2], 1000),
                    "foreign_sell":  parse_optional_int(row[3], 1000),
                    "foreign_net":   foreign_net,
                    "trust_buy":     parse_optional_int(row[8], 1000),
                    "trust_sell":    parse_optional_int(row[9], 1000),
                    "trust_net":     trust_net,
                    "dealer_net":    dealer_net,
                    "total_net":     total_net,   # 三大法人合計
                    "inst_date":     date,
                    "inst_source":   "twse_t86",
                    "inst_complete": inst_complete,
                }
    except Exception as e:
        print(f"  T86 抓取失敗: {e}")
    return {}


# ── FinMind：當日三大法人（T86 被擋時的備援） ───────────────
REQUIRED_FINMIND_INST_NAMES = {
    "Foreign_Investor",
    "Foreign_Dealer_Self",
    "Investment_Trust",
    "Dealer_self",
    "Dealer_Hedging",
}
FINMIND_INST_CATEGORY = {
    "Foreign_Investor": "foreign_net",
    "Foreign_Dealer_Self": "foreign_net",
    "Investment_Trust": "trust_net",
    "Dealer_self": "dealer_net",
    "Dealer_Hedging": "dealer_net",
}


def _aggregate_finmind_inst_records(records: list, inst_date: str | None = None) -> dict:
    """彙總 FinMind 三大法人明細（先加總原始股數 buy - sell，再除以 1000 換算成張）。
    必須明確涵蓋全部五個類別（含 Foreign_Dealer_Self 與真正的 0）且無缺失欄位；
    否則 total_net 與受影響類別回傳 None，絕不將部分群組加總冒充完整三大法人合計。"""
    share_sums = {"foreign_net": 0, "trust_net": 0, "dealer_net": 0, "total_net": 0}
    seen_names = set()
    invalid_cats = set()
    has_invalid_any = False

    for rec in records:
        name = rec.get("name", "")
        cat = FINMIND_INST_CATEGORY.get(name)
        buy = parse_optional_int(rec.get("buy"))
        sell = parse_optional_int(rec.get("sell"))
        if buy is None or sell is None:
            has_invalid_any = True
            if cat:
                invalid_cats.add(cat)
            continue
        net_shares = buy - sell
        if name:
            seen_names.add(name)
        if cat:
            share_sums[cat] += net_shares
        share_sums["total_net"] += net_shares

    if "Foreign_Investor" not in seen_names or "Foreign_Dealer_Self" not in seen_names:
        invalid_cats.add("foreign_net")
    if "Investment_Trust" not in seen_names:
        invalid_cats.add("trust_net")
    if "Dealer_self" not in seen_names or "Dealer_Hedging" not in seen_names:
        invalid_cats.add("dealer_net")

    complete = (
        (not has_invalid_any)
        and REQUIRED_FINMIND_INST_NAMES.issubset(seen_names)
        and not invalid_cats
    )

    result = {
        "foreign_net":   None if "foreign_net" in invalid_cats else share_sums["foreign_net"] // 1000,
        "trust_net":     None if "trust_net" in invalid_cats else share_sums["trust_net"] // 1000,
        "dealer_net":    None if "dealer_net" in invalid_cats else share_sums["dealer_net"] // 1000,
        "total_net":     share_sums["total_net"] // 1000 if complete else None,
        "inst_date":     inst_date,
        "inst_source":   "finmind",
        "inst_complete": complete,
    }
    if all(result[k] is None for k in ("foreign_net", "trust_net", "dealer_net", "total_net")):
        return {}
    return result


def fetch_institutional_finmind(code: str, date: str) -> dict:
    """TWSE T86 在雲端 IP（如 GitHub Actions）常回傳空陣列，改用 FinMind 補抓當日資料。"""
    d_str = f"{date[:4]}-{date[4:6]}-{date[6:]}"
    url = "https://api.finmindtrade.com/api/v4/data"
    params = {
        "dataset":    "TaiwanStockInstitutionalInvestorsBuySell",
        "data_id":    code,
        "start_date": d_str,
        "end_date":   d_str,
    }
    if FINMIND_TOKEN:
        params["token"] = FINMIND_TOKEN
    try:
        r = requests.get(url, params=params, headers=HEADERS, timeout=20, verify=False)
        data = r.json()
        if data.get("status") != 200 or not data.get("data"):
            return {}
        return _aggregate_finmind_inst_records(data["data"], inst_date=date)
    except Exception as e:
        print(f"  FinMind 當日三大法人抓取失敗: {e}")
        return {}


# ── FinMind：30 日歷史三大法人（補充 20 日集中度） ───────────
def fetch_finmind_history(code: str, days: int = 35, end_date: str | None = None) -> list:
    """
    FinMind TaiwanStockInstitutionalInvestorsBuySell（免費）
    回傳 [{"date":"20260504","inst_date":"20260504","foreign_net":9111,"trust_net":809,
            "dealer_net":377,"total_net":10298,"inst_source":"finmind","inst_complete":True}, ...]
    """
    end = datetime.strptime(end_date, "%Y%m%d").date() if end_date else datetime.now(TW_TZ).date()
    start = end - timedelta(days=days + 10)
    url   = "https://api.finmindtrade.com/api/v4/data"
    params = {
        "dataset":    "TaiwanStockInstitutionalInvestorsBuySell",
        "data_id":    code,
        "start_date": start.strftime("%Y-%m-%d"),
        "end_date":   end.strftime("%Y-%m-%d"),
    }
    if FINMIND_TOKEN:
        params["token"] = FINMIND_TOKEN
    try:
        r = requests.get(url, params=params, headers=HEADERS, timeout=20, verify=False)
        data = r.json()
        if data.get("status") != 200:
            print(f"  FinMind 回傳狀態異常: {data.get('status')}")
            return []

        grouped = defaultdict(list)
        for rec in data.get("data", []):
            if rec.get("date"):
                grouped[str(rec["date"]).replace("-", "")].append(rec)

        results = []
        for d in sorted(grouped):
            agg = _aggregate_finmind_inst_records(grouped[d], inst_date=d)
            if agg:
                results.append({"date": d, **agg})
        return results
    except Exception as e:
        print(f"  FinMind 歷史抓取失敗: {e}")
        return []


# ── FinMind：融資融券歷史（免費，補充歷史融資餘額） ──────────────
def fetch_margin_history_finmind(code: str, days: int = 35, end_date: str | None = None) -> dict:
    """
    FinMind TaiwanStockMarginPurchaseShortSale（免費）
    使用正確欄位 MarginPurchaseTodayBalance / ShortSaleTodayBalance；
    缺失值回傳 None，保留真正的 0。
    """
    end = datetime.strptime(end_date, "%Y%m%d").date() if end_date else datetime.now(TW_TZ).date()
    start = end - timedelta(days=days + 10)
    url   = "https://api.finmindtrade.com/api/v4/data"
    params = {
        "dataset":    "TaiwanStockMarginPurchaseShortSale",
        "data_id":    code,
        "start_date": start.strftime("%Y-%m-%d"),
        "end_date":   end.strftime("%Y-%m-%d"),
    }
    if FINMIND_TOKEN:
        params["token"] = FINMIND_TOKEN
    try:
        r = requests.get(url, params=params, headers=HEADERS, timeout=20, verify=False)
        data = r.json()
        if data.get("status") != 200:
            return {}
        result = {}
        for rec in data.get("data", []):
            if not rec.get("date"):
                continue
            d = str(rec["date"]).replace("-", "")
            margin_today = parse_optional_int(rec.get("MarginPurchaseTodayBalance"))
            margin_prev = parse_optional_int(rec.get("MarginPurchaseYesterdayBalance"))
            short_today = parse_optional_int(rec.get("ShortSaleTodayBalance"))
            if margin_today is None and short_today is None:
                continue
            entry = {
                "margin_balance": margin_today,
                "short_balance":  short_today,
                "margin_date":    d,
                "margin_source":  "finmind",
            }
            if margin_prev is not None:
                entry["margin_prev"] = margin_prev
                entry["margin_shrink"] = (
                    margin_today < margin_prev if (margin_today is not None and margin_prev > 0) else None
                )
            result[d] = entry
        return result
    except Exception as e:
        print(f"  FinMind 融資歷史抓取失敗: {e}")
        return {}


# ── TWSE MI_MARGN：融資融券（免費，無需授權） ──────────────────
def fetch_margin(code: str, date: str) -> dict:
    """
    TWSE MI_MARGN 融資融券餘額（僅抓指定交易日，不以先前交易日靜默替代）
    欄位：[5]融資前日餘額 [6]融資今日餘額 [11]融券前日餘額 [12]融券今日餘額
    """
    url = f"https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN?response=json&date={date}&selectType=ALL"
    try:
        r = requests.get(url, headers=HEADERS, timeout=20, verify=False)
        if r.status_code != 200:
            return {}
        data = r.json()
        if data.get("stat") != "OK":
            return {}
        all_rows = []
        for tbl in data.get("tables", []):
            all_rows.extend(tbl.get("data", []))
        all_rows.extend(data.get("data", []))
        for row in all_rows:
            if len(row) < 13:
                continue
            if str(row[0]).strip() == code:
                margin_prev  = parse_optional_int(row[5])
                margin_today = parse_optional_int(row[6])
                short_today  = parse_optional_int(row[12])
                if margin_today is None and short_today is None:
                    return {}
                margin_shrink = (
                    margin_today < margin_prev
                    if (margin_today is not None and margin_prev is not None and margin_prev > 0)
                    else None
                )
                return {
                    "margin_balance": margin_today,
                    "margin_prev":    margin_prev,
                    "short_balance":  short_today,
                    "margin_shrink":  margin_shrink,
                    "margin_date":    date,
                    "margin_source":  "twse_mi_margn",
                }
    except Exception as e:
        print(f"  融資融券抓取失敗 ({date}): {e}")
    return {}


# ── Yahoo Finance：當日成交量 ────────────────────────────────
def fetch_volume(code: str, date: str, vol_map: dict = None) -> int | None:
    """回傳指定交易日的成交量（張）；缺失回傳 None，保留真正的 0。"""
    if vol_map is None:
        vol_map = fetch_volume_history(code)
    return vol_map.get(date)


# ── Yahoo Finance：歷史成交量（補充 FinMind 歷史記錄） ────────
def fetch_volume_history(code: str) -> dict:
    """回傳 {date_str: volume_張} for last 3 months（以台灣時間對齊交易日）"""
    vol_map = {}
    for suffix in [".TW", ".TWO"]:
        try:
            r = requests.get(
                f"https://query1.finance.yahoo.com/v8/finance/chart/{code}{suffix}?interval=1d&range=3mo",
                headers=HEADERS, timeout=15, verify=False
            )
            result = r.json().get("chart", {}).get("result", [])
            if not result:
                continue
            timestamps = result[0].get("timestamp", [])
            vols = result[0].get("indicators", {}).get("quote", [{}])[0].get("volume", [])
            for ts, v in zip(timestamps, vols):
                if v is not None:
                    d = datetime.fromtimestamp(ts, tz=TW_TZ).strftime("%Y%m%d")
                    vol_map[d] = int(v) // 1000
            if vol_map:
                break
        except Exception:
            continue
    return vol_map


# ── 歷史資料 I/O ────────────────────────────────────────────
def load_history() -> dict:
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except:
            pass
    return {}


def save_history(history: dict):
    os.makedirs("data", exist_ok=True)
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=2)


# ── 資料完整性輔助 ────────────────────────────────────────────
MARGIN_FIELDS = (
    "margin_balance",
    "margin_prev",
    "short_balance",
    "margin_shrink",
    "margin_date",
    "margin_source",
)


def _is_verified_margin_for_date(rec: dict | None, target_date: str | None) -> bool:
    """回傳 rec 是否包含指定交易日且具驗證來源的完整融資餘額。"""
    if not rec or not target_date:
        return False
    mb = rec.get("margin_balance")
    return (
        rec.get("margin_date") == target_date
        and bool(rec.get("margin_source"))
        and isinstance(mb, (int, float))
        and not isinstance(mb, bool)
    )


def needs_margin_refresh(entry: dict) -> bool:
    """缺失、無來源、或日期不符的融資記錄（含非零舊值如 694 與舊版預設 0）都需重新向官方驗證。"""
    d = entry.get("date")
    if not d:
        return False
    return not _is_verified_margin_for_date(entry, d)


def _apply_verified_margin(entry: dict, incoming: dict, entry_date: str) -> bool:
    """以原子群組方式覆寫融資欄位（previous/current/short/shrink/date/source）。
    僅接受與 entry_date 完全相符且具驗證來源的官方融資資料，絕不局部更新或重標舊值。"""
    if not _is_verified_margin_for_date(incoming, entry_date):
        return False
    margin_balance = incoming["margin_balance"]
    margin_prev = incoming.get("margin_prev")
    if not (isinstance(margin_prev, (int, float)) and not isinstance(margin_prev, bool)):
        margin_prev = None
    short_balance = incoming.get("short_balance")
    if not (isinstance(short_balance, (int, float)) and not isinstance(short_balance, bool)):
        short_balance = None
    margin_shrink = (
        margin_balance < margin_prev
        if (margin_prev is not None and margin_prev > 0)
        else None
    )
    entry["margin_balance"] = margin_balance
    entry["margin_prev"] = margin_prev
    entry["short_balance"] = short_balance
    entry["margin_shrink"] = margin_shrink
    entry["margin_date"] = entry_date
    entry["margin_source"] = incoming["margin_source"]
    return True


INST_FIELDS = (
    "foreign_buy",
    "foreign_sell",
    "foreign_net",
    "trust_buy",
    "trust_sell",
    "trust_net",
    "dealer_net",
    "total_net",
    "inst_date",
    "inst_source",
    "inst_complete",
)


def _is_verified_inst_for_date(rec: dict | None, target_date: str | None) -> bool:
    """回傳 rec 是否包含指定交易日且具驗證來源的完整三大法人資料。"""
    if not rec or not target_date:
        return False
    if rec.get("inst_date") != target_date or not rec.get("inst_source") or rec.get("inst_complete") is not True:
        return False
    for k in ("foreign_net", "trust_net", "dealer_net", "total_net"):
        v = rec.get(k)
        if not (isinstance(v, (int, float)) and not isinstance(v, bool)):
            return False
    return True


def _apply_verified_inst(entry: dict, incoming: dict, entry_date: str) -> bool:
    """以原子群組方式覆寫三大法人欄位。
    僅接受與 entry_date 完全相符、具驗證來源且完整 (inst_complete=True) 的資料；
    若為部分/未驗證資料，絕不覆寫既有已驗證記錄，也不得將舊數字標記為已驗證。"""
    if not _is_verified_inst_for_date(incoming, entry_date):
        return False
    for k in ("foreign_buy", "foreign_sell", "trust_buy", "trust_sell"):
        v = incoming.get(k)
        entry[k] = v if (isinstance(v, (int, float)) and not isinstance(v, bool)) else None
    entry["foreign_net"] = incoming["foreign_net"]
    entry["trust_net"] = incoming["trust_net"]
    entry["dealer_net"] = incoming["dealer_net"]
    entry["total_net"] = incoming["total_net"]
    entry["inst_date"] = entry_date
    entry["inst_source"] = incoming["inst_source"]
    entry["inst_complete"] = True
    return True


def normalized_inst_net(entry: dict | None, field: str) -> int | None:
    if not entry:
        return None
    if not _is_verified_inst_for_date(entry, entry.get("date")):
        return None
    return entry.get(field)


def is_unverified_legacy_margin_zero(entry: dict) -> bool:
    """辨識舊版 FinMind 欄位錯誤 (MarginPurchaseBalance -> 0) 產生的未驗證零值。
    若已有 margin_source、margin_prev 或 TWSE T86 欄位 (foreign_buy)，則視為已驗證資料。"""
    return (
        entry.get("margin_balance") == 0
        and entry.get("margin_source") is None
        and entry.get("margin_prev") is None
        and "foreign_buy" not in entry
    )


def normalized_margin_balance(entry: dict | None) -> int | None:
    if not entry:
        return None
    d = entry.get("date")
    if not _is_verified_margin_for_date(entry, d):
        return None
    return entry["margin_balance"]


def _has_valid_conc_record(entry: dict | None) -> bool:
    if not entry:
        return False
    if not _is_verified_inst_for_date(entry, entry.get("date")):
        return False
    vol = entry.get("volume")
    return (
        isinstance(vol, (int, float)) and not isinstance(vol, bool)
        and vol > 0
    )


# ── 集中度 ──────────────────────────────────────────────────
def calc_concentration(
    history_list: list,
    days: int,
    expected_dates: list[str] | None = None,
) -> float | None:
    """
    集中度 = 近N個實際交易日三大法人合計買賣超 / 近N個實際交易日總成交量 * 100
    若任何應有交易日缺失、三大法人未驗證/不完整、或成交量缺失/<=0，回傳 None，
    不以舊日期遞補，也不將真正的 0 視為缺失。
    """
    if expected_dates is not None:
        if len(expected_dates) < days:
            return None
        window_dates = expected_dates[-days:]
        by_date = {d["date"]: d for d in history_list if d.get("date")}
        recent = [by_date.get(d) for d in window_dates]
    else:
        if len(history_list) < days:
            return None
        recent = history_list[-days:]

    if not all(_has_valid_conc_record(d) for d in recent):
        return None
    net_sum = sum(d["total_net"] for d in recent)
    vol_sum = sum(d["volume"] for d in recent)
    if vol_sum == 0:
        return None
    return round(net_sum / vol_sum * 100, 2)


def calc_streak(history_list: list, expected_dates: list[str]) -> tuple[int | None, bool]:
    """
    計算外資連續買超/賣超交易日數，嚴格依照實際 TWSE 交易日順序回溯。
    遇缺漏交易日或未驗證/缺失 foreign_net 即停止並標記 complete=False，避免跨缺口誤算連買/連賣。
    真正的 foreign_net == 0 視為中性日（回傳 0）。
    """
    if not expected_dates:
        return None, False
    by_date = {d["date"]: d for d in history_list if d.get("date")}
    today_net = normalized_inst_net(by_date.get(expected_dates[-1]), "foreign_net")
    if today_net is None:
        return None, False
    if today_net == 0:
        return 0, True

    streak = 0
    complete = True
    for d in reversed(expected_dates):
        net = normalized_inst_net(by_date.get(d), "foreign_net")
        if net is None:
            complete = False
            break
        if today_net > 0 and net > 0:
            streak += 1
        elif today_net < 0 and net < 0:
            streak -= 1
        else:
            break
    return streak, complete


def build_history_5d(history_list: list, expected_5: list[str]) -> list[dict]:
    """嚴格輸出最近 5 個實際交易日；缺失日期以明確 placeholder 標記，絕不遞補舊日期。"""
    by_date = {d["date"]: d for d in history_list if d.get("date")}
    out = []
    for d in expected_5:
        entry = by_date.get(d)
        if entry is None:
            out.append({
                "date": d,
                "foreign_net": None,
                "total_net": None,
                "margin_balance": None,
                "missing": True,
            })
        else:
            out.append({
                "date": d,
                "foreign_net": normalized_inst_net(entry, "foreign_net"),
                "total_net": normalized_inst_net(entry, "total_net"),
                "margin_balance": normalized_margin_balance(entry),
                "missing": False,
            })
    return out


def _merge_entry(existing: dict, incoming: dict):
    """僅合併非原子欄位（例如 volume），絕不局部更新或重標任何融資或三大法人欄位。"""
    for k, v in incoming.items():
        if k in MARGIN_FIELDS or k in INST_FIELDS or v is None:
            continue
        if existing.get(k) is None:
            existing[k] = v


# ── 主分析 ──────────────────────────────────────────────────
def analyze_holding(
    code: str,
    name: str,
    is_etf: bool,
    history: dict,
    date: str | None = None,
    trading_dates: list[str] | None = None,
) -> dict | None:
    date = date or get_trading_date()
    print(f"  抓取 {code} {name} ({date})...")

    inst = fetch_institutional(code, date)
    if not inst:
        print(f"  T86 無資料（可能被雲端 IP 擋掉），改用 FinMind 補抓 {date}...")
        inst = fetch_institutional_finmind(code, date)

    if not inst:
        print("  當日三大法人資料尚未發布，保留上一筆確認資料並等待下一次排程重試。")
        return None
    margin = fetch_margin(code, date)

    vol_map = fetch_volume_history(code)
    vol     = fetch_volume(code, date, vol_map)

    today_scalar = {"volume": vol, "date": date}
    fresh_today_inst = False
    fresh_today_margin = False

    # 取得實際最近 21 個官方 TWSE 交易日（20 日集中度 + conc5_rising 前一日 5 日視窗）
    expected_21, calendar_source = get_expected_trading_dates(date, 21, trading_dates)
    calendar_verified = calendar_source == "official"
    expected_20 = expected_21[-20:] if calendar_verified else []
    expected_prev5 = expected_21[-6:-1] if calendar_verified else []
    expected_5 = expected_21[-5:] if calendar_verified else []

    # 載入 / 補充歷史（保留所有既有來源記錄，不再以 heuristic 誤刪有效交易日）
    h_list = list(history.get(code, []))
    by_date = {d["date"]: d for d in h_list if d.get("date")}

    # 補充既有記錄缺失的成交量
    for entry in h_list:
        if entry.get("volume") is None and entry["date"] in vol_map:
            entry["volume"] = vol_map[entry["date"]]
        elif entry.get("volume") == 0 and entry["date"] in vol_map and vol_map[entry["date"]] > 0:
            entry["volume"] = vol_map[entry["date"]]

    # 加入或合併今日已抓到的資料；完整日期相符的法人/融資資料皆採原子群組覆寫
    if date in by_date:
        existing_today = by_date[date]
        _merge_entry(existing_today, today_scalar)
        fresh_today_inst = _apply_verified_inst(existing_today, inst, date)
        fresh_today_margin = _apply_verified_margin(existing_today, margin, date)
    else:
        new_today = dict(today_scalar)
        fresh_today_inst = _apply_verified_inst(new_today, inst, date)
        fresh_today_margin = _apply_verified_margin(new_today, margin, date)
        h_list.append(new_today)
        by_date[date] = new_today

    # 若日曆已驗證且近 21 個交易日有缺漏/未驗證，從 FinMind 補抓
    if calendar_verified:
        missing_for_backfill = [
            d for d in expected_21
            if not _has_valid_conc_record(by_date.get(d))
        ]
    else:
        eligible_hist = [d for d in by_date if d <= date and _has_valid_conc_record(by_date.get(d))]
        missing_for_backfill = [] if len(eligible_hist) >= 21 else ["unverified_calendar"]

    if missing_for_backfill:
        print(f"  近 21 個交易日缺漏/待補 ({missing_for_backfill})，從 FinMind 補充...")
        fin_records = fetch_finmind_history(code, end_date=date)
        for rec in fin_records:
            d = rec["date"]
            if d not in by_date:
                new_entry = {"date": d, "volume": vol_map.get(d)}
                _apply_verified_inst(new_entry, rec, d)
                h_list.append(new_entry)
                by_date[d] = new_entry
            else:
                _merge_entry(by_date[d], {"volume": vol_map.get(d)})
                if not (d == date and fresh_today_inst):
                    _apply_verified_inst(by_date[d], rec, d)
        print(f"  FinMind 補充後歷史筆數: {len(h_list)}")

    # 補充/重新驗證歷史融資餘額：任何缺失、無來源、或日期不符的記錄（含非零舊值如 694）
    missing_margin = [d for d in h_list if needs_margin_refresh(d)]
    if missing_margin:
        margin_hist = fetch_margin_history_finmind(code, end_date=date)
        if margin_hist:
            for entry in h_list:
                d = entry["date"]
                if d == date and fresh_today_margin:
                    continue
                if needs_margin_refresh(entry) and d in margin_hist:
                    _apply_verified_margin(entry, margin_hist[d], d)

    h_list = sorted(h_list, key=lambda x: x["date"])[-30:]
    history[code] = h_list
    by_date = {d["date"]: d for d in h_list if d.get("date")}
    current_entry = by_date.get(date, {"date": date, "volume": vol})

    # 指標（嚴格保留 None，不以 0、False 或未驗證舊數字偽裝）
    foreign_net    = normalized_inst_net(current_entry, "foreign_net")
    total_net      = normalized_inst_net(current_entry, "total_net")
    current_vol    = current_entry.get("volume")
    margin_balance = normalized_margin_balance(current_entry)
    short_balance  = current_entry.get("short_balance") if _is_verified_margin_for_date(current_entry, date) else None
    margin_prev    = current_entry.get("margin_prev")
    if (
        margin_balance is not None
        and _is_verified_margin_for_date(current_entry, date)
        and isinstance(margin_prev, (int, float))
        and not isinstance(margin_prev, bool)
        and margin_prev > 0
    ):
        margin_shrink = margin_balance < margin_prev
    else:
        margin_shrink = None

    if calendar_verified:
        conc_5d      = calc_concentration(h_list, 5, expected_5)
        prev_conc_5d = calc_concentration(h_list, 5, expected_prev5)
        conc_20d     = calc_concentration(h_list, 20, expected_20)
        streak, streak_complete = calc_streak(h_list, expected_20)
        history_5d = build_history_5d(h_list, expected_5)
        missing_5d = [d for d in expected_5 if not _has_valid_conc_record(by_date.get(d))]
        missing_20d = [d for d in expected_20 if not _has_valid_conc_record(by_date.get(d))]
        history_complete_5d = len(missing_5d) == 0
        history_complete_20d = len(missing_20d) == 0
    else:
        conc_5d = None
        prev_conc_5d = None
        conc_20d = None
        streak = None
        streak_complete = False
        history_5d = [{
            "date": date,
            "foreign_net": foreign_net,
            "total_net": total_net,
            "margin_balance": margin_balance,
            "missing": False,
            "calendar_unverified": True,
        }]
        missing_5d = []
        missing_20d = []
        history_complete_5d = False
        history_complete_20d = False

    signals = {
        "foreign_flip":    (foreign_net > 0) if foreign_net is not None else None,
        "total_positive":  (total_net > 0) if total_net is not None else None,
        "conc5_rising":    (conc_5d > prev_conc_5d) if (conc_5d is not None and prev_conc_5d is not None) else None,
        "conc20_positive": (conc_20d > 0) if conc_20d is not None else None,
        "margin_shrink":   margin_shrink,   # 融資餘額下降 = 散戶放棄（缺失/未驗證時為 None）
        "price_support":   (current_vol > 0) if current_vol is not None else None,
    }
    signals_available = sum(1 for v in signals.values() if v is not None)
    exhaustion = sum(1 for v in signals.values() if v is True)
    data_status = (
        "complete"
        if (calendar_verified and history_complete_5d and history_complete_20d and margin_balance is not None and signals_available == 6)
        else "incomplete"
    )

    return {
        "code":                 code,
        "name":                 name,
        "is_etf":               is_etf,
        "date":                 date,
        "foreign_net":          foreign_net,
        "total_net":            total_net,
        "margin_balance":       margin_balance,
        "short_balance":        short_balance,
        "margin_shrink":        margin_shrink,
        "conc_5d":              conc_5d,
        "conc_20d":             conc_20d,
        "streak":               streak,
        "streak_complete":      streak_complete,
        "signals":              signals,
        "signals_available":    signals_available,
        "exhaustion":           exhaustion,
        "missing_dates_5d":     missing_5d,
        "missing_dates_20d":    missing_20d,
        "history_complete_5d":  history_complete_5d,
        "history_complete_20d": history_complete_20d,
        "calendar_source":      calendar_source,
        "calendar_verified":    calendar_verified,
        "data_status":          data_status,
        "history_5d":           history_5d,
    }


# ── Telegram 格式 ────────────────────────────────────────────
def format_telegram(results: list, date: str) -> str:
    lines = [f"📊 <b>持倉籌碼分析｜{date[:4]}/{date[4:6]}/{date[6:]}</b>"]

    for r in results:
        fn   = r.get("foreign_net")
        tn   = r.get("total_net")
        mb   = r.get("margin_balance")
        sb   = r.get("short_balance")
        c5   = r.get("conc_5d")
        c20  = r.get("conc_20d")
        exh  = r.get("exhaustion", 0)
        sigs = r.get("signals", {})
        streak = r.get("streak")

        def arrow(v):  return "⚪" if v is None else ("🟢" if v > 0 else "🔴" if v < 0 else "⚪")
        def fmt(v):    return "--" if v is None else (f"+{v:,}" if v > 0 else f"{v:,}")
        def mark(v):   return "⚠️" if v is None else ("✅" if v else "❌")

        lines.append(f"\n{'─'*20}")
        lines.append(f"<b>{r['code']} {r['name']}</b>")

        if r["is_etf"]:
            lines.append("（ETF）")

        lines.append(f"① 外資買賣超：{arrow(fn)} {fmt(fn)} 張 {mark(sigs.get('foreign_flip'))}")
        lines.append(f"② 三大法人：{arrow(tn)} {fmt(tn)} 張 {mark(sigs.get('total_positive'))}")
        c5_str = f"{c5:+.2f}%" if c5 is not None else "--"
        c20_str = f"{c20:+.2f}%" if c20 is not None else "--"
        lines.append(f"③ 5日集中：{c5_str} {mark(sigs.get('conc5_rising'))}")
        lines.append(f"④ 20日集中：{c20_str} {mark(sigs.get('conc20_positive'))}")
        mb_str = f"{mb:,}" if mb is not None else "--"
        sb_str = f"{sb:,}" if sb is not None else "--"
        lines.append(f"⑤ 融資餘額：{mb_str}張（融券{sb_str}）{mark(sigs.get('margin_shrink'))}")
        lines.append(f"⑥ 守支撐：{mark(sigs.get('price_support'))}")

        if streak is None:
            streak_str = "資料不足"
        else:
            suffix = "" if r.get("streak_complete", True) else "（前日缺漏）"
            streak_str = (
                f"連續賣超 {abs(streak)} 天{suffix}" if streak < 0 else
                f"連續買超 {streak} 天{suffix}" if streak > 0 else "今日翻轉"
            )
        lines.append(f"外資：{streak_str}")

        avail = r.get("signals_available", 6)
        complete = r.get("data_status") != "incomplete" and avail == 6 and r.get("calendar_verified", True)
        if not complete:
            lines.append(f"⚠️ 賣壓耗盡訊號：{exh}/6 已確認（{avail}/6 可用，資料不完整）")
        elif exh >= 5:
            lines.append(f"🔥 <b>賣壓耗盡訊號：{exh}/6 強烈確認</b>")
        elif exh >= 3:
            lines.append(f"⚡ 賣壓耗盡訊號：{exh}/6 觀察中")
        else:
            lines.append(f"❌ 賣壓耗盡訊號：{exh}/6 尚未確認")

        hist5 = r.get("history_5d", [])
        if len(hist5) >= 2:
            trend = [None if d.get("missing") else d.get("total_net") for d in hist5]
            trend_str = " → ".join([fmt(v) for v in trend])
            lines.append(f"近期三法人：{trend_str}")

    lines.append(f"\n{'─'*20}")
    lines.append("⚠️ 僅供參考，請自行判斷")
    return "\n".join(lines)


def main():
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M')}] 持倉籌碼雷達啟動...")
    date = get_trading_date()
    print(f"交易日：{date}")

    trading_dates = fetch_trading_dates(date)
    if trading_dates and date in trading_dates:
        print(f"官方交易日曆載入：{len(trading_dates)} 日（含 {date}）")
    elif trading_dates:
        print(f"官方交易日曆過舊（未含 {date}），將標記為 unverified_stale 並停用集中度/連續天數")
    else:
        print("官方交易日曆不可用，將標記為 unverified 並停用集中度/連續天數")

    history = load_history()

    results = []
    for h in HOLDINGS:
        r = analyze_holding(h["code"], h["name"], h["is_etf"], history, date=date, trading_dates=trading_dates)
        if r is None:
            print(f"  {h['code']}: 當日法人資料未就緒，保留上一筆確認資料，等待下一次排程重試。")
            raise RuntimeError("Holding data is not ready; retry at the next scheduled run")
        results.append(r)
        fn_str = f"{r['foreign_net']:+,}" if r['foreign_net'] is not None else "--"
        tn_str = f"{r['total_net']:+,}" if r['total_net'] is not None else "--"
        c5_str = f"{r['conc_5d']:+.2f}%" if r['conc_5d'] is not None else "--"
        c20_str = f"{r['conc_20d']:+.2f}%" if r['conc_20d'] is not None else "--"
        avail = r.get("signals_available", 6)
        print(f"  {h['code']}: 外資{fn_str}張 三法人{tn_str}張 5d{c5_str} 20d{c20_str} 耗盡{r['exhaustion']}/6({avail}可用) ({r['data_status']})")

    save_history(history)

    out = {
        "generated": datetime.now().strftime("%Y/%m/%d %H:%M"),
        "date": date,
        "holdings": results,
    }
    os.makedirs("data", exist_ok=True)
    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print(f"JSON 已存到 {OUTPUT_FILE}")

    msg = format_telegram(results, date)
    ok = send_telegram(msg)
    print(f"Telegram：{'成功' if ok else '失敗'}")


if __name__ == "__main__":
    main()
