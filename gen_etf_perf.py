#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
gen_etf_perf.py — ETF 績效比較頁面產生器（上市櫃全部股票型 ETF，新上市的自動加入）

資料來源：
  每日收盤、除息、分割 → 證交所與櫃買中心整批抓，不逐檔抓
  新納入 ETF 的歷史股價 → FinMind，每檔只抓一次，每次執行最多補 MAX_NEW_PER_RUN 檔

用法:
  python gen_etf_perf.py           # 增量更新並產生 etf_performance.html、etf_perf_data.js
  python gen_etf_perf.py --force   # 清除快取重抓（歷史股價分批補，要執行數次才齊）
"""

import hashlib, json, os, re, sys, time
from datetime import datetime, date, timedelta, timezone
import requests

# ── 設定 ─────────────────────────────────────────────────────────────────

CACHE_FILE  = "etf_perf_cache.json"
OUTPUT_HTML = "etf_performance.html"
OUTPUT_DATA = "etf_perf_data.js"   # 走勢資料獨立成檔：內容一天只變一次，頁面每半小時重產也不必重存
FINMIND_URL = "https://api.finmindtrade.com/api/v4/data"

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
# 證交所除息表 2009 年起才有 ETF，更早的 5 筆取自 FinMind
OLD_DIVS = {
    "0050": {"2005-05-19": 1.85, "2006-10-26": 4.0, "2007-10-24": 2.5, "2008-10-24": 2.0},
    "0051": {"2007-11-23": 0.77},
}
# 還原後單日漲跌超過此幅度（%）就標示，提醒可能漏了分割或配息；台股有 10% 漲跌停，海外沒有
WARN_PCT = {"tw": 10.5, "os": 30}
# 高股息：看簡稱判斷，新 ETF 自動適用；00921 簡稱看不出來，但追蹤的是「龍頭存股」指數。特別股不算
HIGH_DIV_RE    = re.compile(r"高息|股息|優息|股利|存股|填息|收益|鑫收")
HIGH_DIV_EXTRA = {"00921"}
# 市值型：追蹤依市值加權的大盤或大範圍指數（日經225、道瓊是股價加權，不算）。官方沒有這個分類，人工整理，新 ETF 要自己加
CAP_WEIGHTED = set("""
0050 0051 0057 006201 006203 006204 006208 00692 00850 00922 00923 009804 009816
0061 006205 006206 006207 00636 00639 00643 00645 00646 00652 00660 00662 00700 00703 00709 00736 00739 00752 00783
00858 00885 009800 009806 009810 009811 009812 009813 009814 009823 009826 009829
""".split())
MAX_NEW_PER_RUN = 60   # FinMind 免費額度有限，新 ETF 的歷史股價分批補

# 市場指數
# TWII：Yahoo Finance 抓價格指數，僅當交易日曆（in_chart=False 不顯示）
# TWIIR：TWSE MI_INDEX 抓「發行量加權股價報酬指數」（含息，2009-01-05 起）
INDEX_LIST = [
    {"code": "TWII",  "name": "加權指數",    "color": "#c9d1d9", "source": "yahoo",   "yahoo": "^TWII",  "start": "2003-01-01", "in_chart": False},
    {"code": "TWIIR", "name": "加權報酬指數", "color": "#c9d1d9", "source": "twse_tr", "start": "2009-01-05", "in_chart": True},
    {"code": "TPEXR", "name": "櫃買報酬指數", "color": "#b08968", "source": "tpex_roe", "start": "2009-01-05", "in_chart": True},
]

# ── FinMind 抓取 ──────────────────────────────────────────────────────────

def yahoo_fetch(ticker: str, start_date: str) -> list:
    """Yahoo Finance v8 API 抓取日收盤價。回傳 [[date_str, close], ...]"""
    TW = timezone(timedelta(hours=8))
    dt = datetime.strptime(start_date, "%Y-%m-%d").replace(tzinfo=TW)
    p1 = int(dt.timestamp())
    p2 = int(datetime.now(TW).timestamp()) + 86400
    resp = requests.get(
        f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}",
        params={"period1": p1, "period2": p2, "interval": "1d"},
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
        timeout=60,
    )
    resp.raise_for_status()
    js   = resp.json()
    res0 = js["chart"]["result"][0]
    timestamps = res0["timestamp"]
    closes     = res0["indicators"]["quote"][0]["close"]
    result = []
    for ts, cl in zip(timestamps, closes):
        if cl is None:
            continue
        d = datetime.fromtimestamp(ts, tz=TW).strftime("%Y-%m-%d")
        result.append([d, round(float(cl), 2)])
    return result


def finmind_fetch(dataset: str, data_id: str, start_date: str) -> list:
    resp = requests.get(FINMIND_URL, params={
        "dataset": dataset, "data_id": data_id, "start_date": start_date,
    }, timeout=90)
    resp.raise_for_status()
    js = resp.json()
    if js.get("status") != 200:
        raise ValueError(f"FinMind [{dataset}] {data_id}: {js.get('msg')}")
    return js.get("data", [])

# ── 快取 ──────────────────────────────────────────────────────────────────

def load_cache() -> dict:
    if os.path.exists(CACHE_FILE):
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}

def save_cache(cache: dict):
    with open(CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, separators=(",", ":"))

# ── 資料更新 ──────────────────────────────────────────────────────────────

def _tw_now() -> datetime:
    return datetime.now(timezone(timedelta(hours=8))).replace(tzinfo=None)

def _num(v) -> float:
    try:
        return float(str(v).replace(",", "").strip())
    except ValueError:
        return 0.0

def _roc(s: str) -> str:
    """115年12月01日、115/12/01 → 2026-12-01"""
    y, m, d = re.findall(r"\d+", s)[:3]
    return f"{int(y) + 1911}-{m}-{d}"

def _cols(t: dict, *names) -> list:
    """證交所／櫃買表格只取指定欄位；欄位改名會丟例外，不會默默取錯欄"""
    if not t.get("data"):
        return []
    f = [x.strip() for x in t["fields"]]
    idx = [f.index(n) for n in names]
    return [[str(r[i]).strip() for i in idx] for r in t["data"]]

def _get(url: str, **params) -> dict | list:
    r = requests.get(url, params=params, headers=UA, timeout=30)
    r.raise_for_status()
    return r.json()


def fetch_universe() -> list:
    """上市櫃股票型 ETF：[{code, name, cat, listed}]。listed 為上市日（上櫃沒有提供，為空字串）。cat：tw 台股／os 海外／atw 主動台股／aos 主動海外。
    不含債券、槓桿反向、期貨、平衡型，以及外幣加掛（與原幣別同一檔基金）。"""
    out = []
    trading = {x["Code"]: x["Name"].strip() for x in _get("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL")}
    for x in _get("https://openapi.twse.com.tw/v1/opendata/t187ap47_L"):
        code, kind = x["基金代號"].strip(), x["基金類型"]
        if code not in trading or code.endswith("B"):   # 彙總表含已下市與尚未上市的；債券 ETF 的類型與股票型相同，只能靠代號分
            continue
        if "主動式" in kind and "股票" in kind:
            pre = "a"
        elif kind.endswith("成分證券指數股票型基金") or kind.startswith("連結式證券"):
            pre = ""
        else:
            continue
        out.append({"code": code, "name": trading[code],
                    "cat": pre + ("os" if x["是否包含國外成分股"] == "是" else "tw"),
                    "listed": datetime.strptime(str(int(x["上市日期"]) + 19110000), "%Y%m%d").strftime("%Y-%m-%d")})
    for x in _get("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"):
        code = x["SecuritiesCompanyCode"].strip()
        if not re.fullmatch(r"00\d{2,4}A?", code):   # 尾碼 B 債券、C 外幣、D 主動債券、T 平衡、L/R 槓桿反向
            continue
        # 櫃買沒有提供成分股別；只含國內成分股的 ETF 才有 10% 漲跌停，含國外的漲停價為 9999.95 以上
        pre = "a" if code.endswith("A") else ""
        out.append({"code": code, "name": x["CompanyName"].strip(),
                    "cat": pre + ("os" if _num(x["NextLimitUp"]) > 9000 else "tw"), "listed": ""})
    if not any(e["listed"] for e in out) or all(e["listed"] for e in out):
        raise ValueError("上市或上櫃清單是空的")
    return sorted(out, key=lambda e: e["code"])


def fetch_day_closes(d: str) -> dict:
    """某日全部 ETF 收盤價 {code: close}；上市、上櫃都沒有資料（休市或尚未收盤）回傳 {}，只有一邊有則丟例外"""
    twse, tpex = {}, {}
    js = _get("https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX",
              response="json", date=d.replace("-", ""), type="0099P")
    if str(js.get("date")) == d.replace("-", ""):
        for t in js.get("tables", []):
            if "每日收盤行情" in (t.get("title") or ""):
                twse.update({c: _num(p) for c, p in _cols(t, "證券代號", "收盤價")})
    js = _get("https://www.tpex.org.tw/www/zh-tw/afterTrading/otc",
              response="json", date=d.replace("-", "/"), type="EW")
    if str(js.get("date")) == d.replace("-", ""):
        for t in js.get("tables", []):
            tpex.update({c: _num(p) for c, p in _cols(t, "代號", "收盤")})
    if bool(twse) != bool(tpex):
        raise ValueError(f"{d} 只有{'上市' if twse else '上櫃'}行情")
    return {**twse, **tpex}


def update_actions(act: dict, today: str):
    """除息與分割（證交所、櫃買整批）。act = {upto, divs:{code:{date:現金}}, splits:{code:{date:前價/後價}}}
    從上次更新日往前 7 天重抓到今天，一次查一年（證交所查太長會逾時）；失敗會丟例外，下次接著補。"""
    frm = (datetime.strptime(act["upto"], "%Y-%m-%d") - timedelta(days=7)).strftime("%Y-%m-%d") if act.get("upto") else "2003-05-05"
    while frm <= today:
        to = min(today, frm[:4] + "-12-31")
        a, b = frm.replace("-", ""), to.replace("-", "")
        twse = []
        for path in ("exRight/TWT49U", "split/TWTCAU"):
            js = _get(f"https://www.twse.com.tw/rwd/zh/{path}", response="json", startDate=a, endDate=b)
            if js.get("stat") != "OK" and "沒有符合" not in str(js.get("stat")):
                raise ValueError(f"{path} {a}~{b}: {js.get('stat')}")
            twse.append(js)
        tpex = [_get(f"https://www.tpex.org.tw/www/zh-tw/bulletin/{name}", response="json",
                     startDate=frm.replace("-", "/"), endDate=to.replace("-", "/"))["tables"][0]
                for name in ("exDailyQ", "etfSplitRslt")]
        rows  = (_cols(twse[0], "資料日期", "股票代號", "權值+息值")
                 + _cols(tpex[0], "除權息日期", "代號", "權值+息值"))
        srows = (_cols(twse[1], "恢復買賣日期", "ETF代號", "停止買賣前收盤價格", "恢復買賣參考價")
                 + _cols(tpex[1], "恢復買賣日期", "證券代號", "最後交易日之收盤價格", "恢復買賣開始參考價"))
        for d, code, cash in rows:
            if code.startswith("00") and _num(cash) > 0:
                act["divs"].setdefault(code, {})[_roc(d)] = _num(cash)
        for d, code, before, after in srows:
            if _num(before) > 0 and _num(after) > 0:
                act["splits"].setdefault(code, {})[_roc(d)] = round(_num(before) / _num(after), 2)
        act["upto"] = to
        print(f"  [除息分割] {frm}~{to}：除息 {len(rows)} 筆、分割 {len(srows)} 筆")
        frm = f"{int(frm[:4]) + 1}-01-01"
        time.sleep(1.5)


def _last_date(cache: dict, code: str) -> str | None:
    px = cache.get(code, {}).get("prices")
    return px[-1][0] if px else None


def update_etfs(cache: dict):
    """更新 ETF 清單、每日收盤、除息分割，並補新 ETF 的歷史股價"""
    meta = cache.setdefault("_meta", {})
    act  = cache.setdefault("_actions", {"divs": {}, "splits": {}})
    now  = _tw_now()
    today = now.strftime("%Y-%m-%d")

    if meta.get("etf_date") != today:
        try:
            meta["etfs"] = fetch_universe()
            meta["etf_date"] = today
            print(f"  [清單] 股票型 ETF {len(meta['etfs'])} 檔")
        except Exception as e:
            print(f"  [清單] 更新失敗，沿用上次：{e}")
    codes  = [e["code"] for e in meta.get("etfs", [])]
    listed = {e["code"]: e["listed"] for e in meta.get("etfs", [])}

    # 每日收盤：從上次的隔天逐日補到今天（收盤後）；抓取失敗就停下來等下次，不留缺口
    upto = meta.get("upto") or _last_date(cache, "0050") or _last_date(cache, "TWIIR")
    last = today if now.hour * 100 + now.minute >= 1430 else (now - timedelta(days=1)).strftime("%Y-%m-%d")
    if upto is None:
        print("  [收盤] 沒有可用的起始日（指數也沒抓到），下次再補")
        return
    days, d = [], datetime.strptime(upto, "%Y-%m-%d") + timedelta(days=1)
    while d.strftime("%Y-%m-%d") <= last:
        if d.weekday() < 5:
            days.append(d.strftime("%Y-%m-%d"))
        d += timedelta(days=1)
    try:
        if days or act.get("upto", "") < upto:
            update_actions(act, today)   # 先確定除息分割是最新的，才加入新的收盤價，避免漏算配息
        for d in days:
            closes = fetch_day_closes(d)
            if not closes and d == today:
                print(f"  [收盤] {d} 尚無資料（休市或尚未公布）")
                break
            n = 0
            for c, close in closes.items():   # 依快取而非清單，清單某天缺漏也不會留下缺口
                if close > 0 and cache.get(c, {}).get("prices"):
                    cache[c]["prices"].append([d, close])
                    n += 1
            upto = d
            print(f"  [收盤] {d} +{n} 檔")
            time.sleep(1.5)
    except Exception as e:
        print(f"  [收盤／除息分割] 失敗，下次再補：{e}")
    meta["upto"] = upto

    # 新 ETF 的歷史股價：FinMind 已有最近交易日的資料才抓，避免和每日收盤之間留下缺口
    new = [c for c in codes if not cache.get(c, {}).get("prices")]
    if not new:
        return
    last_px = _last_date(cache, "0050") or upto
    try:
        if not finmind_fetch("TaiwanStockPrice", "0050", last_px):
            print(f"  [歷史] FinMind 尚無 {last_px} 資料，{len(new)} 檔下次再補")
            return
        for c in new[:MAX_NEW_PER_RUN]:
            px = [[r["date"], float(r["close"])] for r in finmind_fetch("TaiwanStockPrice", c, "2003-01-01")
                  if float(r.get("close") or 0) > 0 and listed[c] <= r["date"] <= upto]   # FinMind 有上市前的錯價
            if px:
                cache[c] = {"prices": sorted(px)}
            print(f"  [歷史] {c} {len(px)} 筆")
            time.sleep(0.5)
    except Exception as e:
        print(f"  [歷史] 中斷，下次接著補：{e}")
    print(f"  [歷史] 尚缺 {sum(not cache.get(c, {}).get('prices') for c in codes)} 檔")

# ── 指數資料更新 ──────────────────────────────────────────────────────────

def fetch_twse_tr_index(date_str: str) -> float | None:
    """從 TWSE MI_INDEX 抓單一交易日的「發行量加權股價報酬指數」。"""
    try:
        resp = requests.get(
            "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX",
            params={"response": "json", "date": date_str.replace("-", ""), "type": "IND"},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=15,
        )
        for table in resp.json().get("tables", []):
            fields = table.get("fields", [])
            try:
                col = fields.index("收盤指數")
            except ValueError:
                continue
            for row in table.get("data", []):
                if row and "加權股價報酬指數" in (row[0] or ""):
                    try:
                        return float(row[col].replace(",", "").strip())
                    except ValueError:
                        pass
    except Exception:
        pass
    return None


def fetch_tpex_roe_month(ym: str) -> list:
    """從櫃買中心「櫃買指數與報酬指數(月查詢)」抓某月每日的櫃買報酬指數（含息）。ym = 'YYYY-MM'"""
    resp = requests.get(
        "https://www.tpex.org.tw/www/zh-tw/indexInfo/ROE",
        params={"date": ym.replace("-", "/") + "/01", "response": "json"},
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=15,
    )
    out = []
    for row in resp.json()["tables"][0]["data"]:
        roc = row[0]   # 民國年 YYYMMDD 或 YYMMDD
        d = f"{int(roc[:-4]) + 1911}-{roc[-4:-2]}-{roc[-2:]}"
        out.append([d, float(row[2].replace(",", ""))])
    return out


def update_index(idx: dict, cache: dict) -> dict:
    code   = idx["code"]
    name   = idx["name"]
    start  = idx["start"]
    source = idx.get("source", "yahoo")

    if source == "yahoo":
        ec = cache.get(code, {"prices": []})
        prices = ec.get("prices", [])
        if prices:
            fetch_from = (datetime.strptime(prices[-1][0], "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
        else:
            fetch_from = start
        today = date.today().strftime("%Y-%m-%d")
        if fetch_from > today:
            print(f"  [{code}] 已是最新（{prices[-1][0] if prices else '-'}）")
            cache[code] = ec
            return cache
        print(f"  [{code}] 抓指數 {fetch_from}~{today}...", end="", flush=True)
        try:
            new_p = yahoo_fetch(idx["yahoo"], fetch_from)
            print(f" +{len(new_p)} 筆")
        except Exception as e:
            print(f" ❌ {e}")
            cache[code] = ec
            return cache
        seen = {p[0] for p in prices}
        for p in new_p:
            if p[0] not in seen:
                prices.append(p)
                seen.add(p[0])
        prices.sort(key=lambda x: x[0])
        ec["prices"] = prices
        ec["name"]   = name
        cache[code]  = ec
        return cache

    elif source == "twse_tr":
        ec = cache.get(code, {"prices": []})
        prices = ec.get("prices", [])
        # 以 TWII 的交易日列表為日曆
        twii_dates = [p[0] for p in cache.get("TWII", {}).get("prices", []) if p[0] >= start]
        if not twii_dates:
            print(f"  [{code}] 尚無 TWII 日曆，請先更新 TWII")
            cache[code] = ec
            return cache
        seen = {p[0] for p in prices}
        # 缺口填補：找 TWII 有但 TWIIR 缺的日期，從最新往舊優先補（確保近期先完整）
        missing = sorted([d for d in twii_dates if d not in seen], reverse=True)
        if not missing:
            print(f"  [{code}] 已是最新（{prices[-1][0] if prices else '-'}）")
            cache[code] = ec
            return cache
        MAX_PER_RUN = 300   # 每次最多補 300 筆，避免 TWSE 限流
        to_fetch = missing[:MAX_PER_RUN]
        print(f"  [{code}] 補缺口 {len(to_fetch)} 筆（共缺 {len(missing)} 筆）...", end="", flush=True)
        new_count = 0
        for i, d in enumerate(to_fetch):
            val = fetch_twse_tr_index(d)
            if val is None:
                time.sleep(5)
                val = fetch_twse_tr_index(d)   # retry once
            if val is not None:
                prices.append([d, val])
                seen.add(d)
                new_count += 1
            if i < len(to_fetch) - 1:
                time.sleep(1.5)
        prices.sort(key=lambda x: x[0])
        print(f" +{new_count} 筆")
        ec["prices"] = prices
        ec["name"]   = name
        cache[code]  = ec
        return cache

    elif source == "tpex_roe":
        ec = cache.get(code, {"prices": []})
        prices = ec.get("prices", [])
        # 從快取最後一天所在月份（重抓以補齊該月）抓到本月，一次一個月
        y, m = map(int, (prices[-1][0] if prices else start)[:7].split("-"))
        today = date.today()
        months = []
        while (y, m) <= (today.year, today.month):
            months.append(f"{y:04d}-{m:02d}")
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        print(f"  [{code}] 抓 {months[0]}~{months[-1]} 共 {len(months)} 個月...", end="", flush=True)
        got = {p[0]: p for p in prices}
        before = len(got)
        for i, ym in enumerate(months):
            try:
                for p in fetch_tpex_roe_month(ym):
                    if p[0] >= start:
                        got[p[0]] = p
            except Exception as e:
                print(f" {ym} 失敗（{e}），下次再補", end="")
                break   # 中斷以免留下缺口，下次從最後一天的月份接著抓
            if i < len(months) - 1:
                time.sleep(1.5)
        ec["prices"] = sorted(got.values(), key=lambda x: x[0])
        ec["name"]   = name
        cache[code]  = ec
        print(f" +{len(got) - before} 筆")
        return cache

    return cache


# ── 計算含息報酬 ──────────────────────────────────────────────────────────

def _ref_price(prev: list, d: str, divs: dict, splits: dict) -> float:
    """前一筆 [日期, 收盤] 到 d 的除權息參考價：前收÷分割比例−配息。
    除息日當天可能沒成交或停市，所以取前一筆之後、到 d 為止的全部事件。"""
    ref = prev[1]
    for e in sorted(x for x in {*divs, *splits} if prev[0] < x <= d):
        ref = ref / splits.get(e, 1.0) - divs.get(e, 0.0)
    return ref


def compute_tr(prices: list, divs: dict, splits: dict = None) -> list:
    """
    prices : [[date_str, close], ...]
    divs   : {ex_date_str: cash_amount}
    splits : {split_date_str: 前價/後價}，如 1 拆 4 = 4.0
    return : [[date_str, tr_value], ...], tr[0] = 100
    """
    splits = splits or {}
    result = []
    tr     = 100.0
    prev   = None
    for p in prices:
        if prev is not None:
            ref = _ref_price(prev, p[0], divs, splits)   # 與還原股價相同：以除權息參考價為基準
            if ref > 0:
                tr = tr * p[1] / ref
        result.append([p[0], round(tr, 4)])
        prev = p
    return result

# ── 產生 HTML ──────────────────────────────────────────────────────────────

def etf_type(code: str, name: str) -> str:
    """cap 市值型／div 高股息／空字串 其他"""
    if code in CAP_WEIGHTED:
        return "cap"
    if code in HIGH_DIV_EXTRA or (HIGH_DIV_RE.search(name) and "特別股" not in name):
        return "div"
    return ""


def generate_html(cache: dict):
    chart_data = []
    act = cache["_actions"]
    for etf in cache["_meta"].get("etfs", []):
        code = etf["code"]
        px = cache.get(code, {}).get("prices")
        if not px:
            continue
        divs   = {**OLD_DIVS.get(code, {}), **act["divs"].get(code, {})}
        splits = act["splits"].get(code, {})
        tr     = compute_tr(px, divs, splits)
        chg = None
        if len(px) >= 2:
            ref = _ref_price(px[-2], px[-1][0], divs, splits)
            chg = round((px[-1][1] / ref - 1) * 100, 2) if ref > 0 else None
        chart_data.append({
            "code":   code,
            "name":   etf["name"],
            "cat":    etf["cat"],
            "type":   etf_type(code, etf["name"]),
            "close":  px[-1][1],
            "chg":    chg,
            "listed": px[0][0],
            "asof":   px[-1][0],
            "series": tr,
        })
        moves = [(b[0], round((b[1] / a[1] - 1) * 100, 1)) for a, b in zip(tr, tr[1:])]
        warn  = [f"{d} {m:+}%" for d, m in moves if abs(m) > WARN_PCT[etf["cat"][-2:]]]
        if warn:
            chart_data[-1]["warn"] = "、".join(warn)
            print(f"  ⚠️ {code} {etf['name']} 單日漲跌特別大，請確認是否漏了分割：{chart_data[-1]['warn']}")
    for idx in INDEX_LIST:
        if not idx.get("in_chart", True):
            continue
        code = idx["code"]
        if code not in cache:
            continue
        ec = cache[code]
        tr = compute_tr(ec["prices"], {})   # 指數不含息調整（已是報酬指數）
        if not tr:
            continue
        chart_data.append({
            "code":     code,
            "name":     idx["name"],
            "color":    idx["color"],
            "is_index": True,
            "series":   tr,
        })

    # 日期共用一份，各檔只存起始位置與數值（沒成交的日子為 null），檔案約為逐筆存日期的三分之一
    dates = sorted({d for e in chart_data for d, _ in e["series"]})
    pos   = {d: i for i, d in enumerate(dates)}
    for e in chart_data:
        s = e.pop("series")
        e["s"] = pos[s[0][0]]
        e["v"] = [None] * (pos[s[-1][0]] - e["s"] + 1)
        for d, v in s:
            e["v"][pos[d] - e["s"]] = round(v, 3)
    data_js = "window.ETF_PERF=" + json.dumps({"dates": dates, "items": chart_data}, ensure_ascii=False, separators=(",", ":")) + ";"
    with open(OUTPUT_DATA, "w", encoding="utf-8", newline="\n") as f:
        f.write(data_js)

    html = HTML_TEMPLATE.replace("__DATA_VER__", hashlib.md5(data_js.encode()).hexdigest()[:10])   # 內容有變才換網址，避免讀到舊快取
    html = html.replace("__DATA_DATE__", max((e["asof"] for e in chart_data if "asof" in e), default="—"))
    html = html.replace("__GENERATED_AT__", _tw_now().strftime("%Y-%m-%d %H:%M"))

    with open(OUTPUT_HTML, "w", encoding="utf-8") as f:
        f.write(html)

# ── 主程式 ────────────────────────────────────────────────────────────────

def main():
    force = "--force" in sys.argv
    print("=== ETF 績效頁面產生器 ===\n")

    cache = {}
    if not force:
        cache = load_cache()
    else:
        print("（強制模式：清除快取重抓）\n")

    for idx in INDEX_LIST:
        try:
            cache = update_index(idx, cache)
        except Exception as e:
            print(f"  [{idx['code']}] 錯誤: {e}")

    update_etfs(cache)   # 需要 TWII 的交易日曆，放在指數之後

    save_cache(cache)
    print(f"\n快取已儲存 → {CACHE_FILE}")

    generate_html(cache)
    print(f"HTML 已產生 → {OUTPUT_HTML}、{OUTPUT_DATA}")

# ── HTML 模板 ─────────────────────────────────────────────────────────────

HTML_TEMPLATE = '''<!DOCTYPE html>
<html lang="zh-TW">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>ETF 績效比較</title>
<script src="https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.0/chart.umd.min.js"></script>
<script src="https://cdnjs.cloudflare.com/ajax/libs/luxon/3.4.4/luxon.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/chartjs-adapter-luxon@1.3.1/dist/chartjs-adapter-luxon.umd.min.js"></script>
<style>
:root{
  --bg:#0d1117; --bg2:#161b22; --bg3:#21262d;
  --bdr:#30363d; --txt:#e6edf3; --txt2:#8b949e;
  --accent:#4a9eff; --gold:#f0c040; --pos:#f85149; --neg:#3fb950; --warn:#f85149;
}
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--txt);font-family:"Microsoft JhengHei","PingFang TC",sans-serif;padding:16px;min-height:100vh}
.hdr{display:flex;justify-content:space-between;align-items:center;margin-bottom:14px}
.hdr{flex-wrap:wrap;gap:8px}
.hdr-l,.add-form{display:flex;align-items:center;flex-wrap:wrap;gap:8px 16px}
.add-form{gap:8px}
.hdr-title{font-size:20px;font-weight:600}
.hdr-time{font-size:12px;color:var(--txt2)}
/* chips */
.chips-row{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:12px}
.chip{display:flex;align-items:center;gap:6px;padding:5px 10px 5px 10px;background:var(--bg2);border:1px solid var(--bdr);border-radius:20px;font-size:13px;cursor:pointer;transition:opacity .15s}
.chip.pin{border-color:var(--txt)}
.chip.off{opacity:.35}
.chip-dot{width:10px;height:10px;border-radius:50%;flex-shrink:0}
.chip-rm{background:none;border:none;color:var(--txt2);cursor:pointer;font-size:16px;line-height:1;padding:0 0 0 4px;margin-left:2px}
.chip-rm:hover{color:var(--warn)}
/* controls */
.ctrl-row{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;margin-bottom:10px}
.range-btns{display:flex;gap:2px;flex-wrap:wrap}
.rbtn,.tbtn{padding:4px 9px;background:transparent;border:1px solid transparent;border-radius:4px;color:var(--txt2);font-size:12px;cursor:pointer;font-family:inherit;transition:all .15s}
.rbtn:hover,.tbtn:hover{color:var(--txt);background:var(--bg3)}
.rbtn.on,.tbtn.on{color:var(--accent);background:rgba(74,158,255,.1);border-color:rgba(74,158,255,.3)}
.type-btns{display:flex;border:1px solid var(--bdr);border-radius:6px;padding:2px;gap:2px}
/* chart wrapper */
.chart-wrap{position:relative;background:var(--bg2);border:1px solid var(--bdr);border-radius:8px;padding:14px;margin-bottom:8px;height:420px}
#mainChart{width:100%!important;height:100%!important}
/* tooltip */
#tip{position:absolute;pointer-events:none;background:rgba(13,17,23,.96);border:1px solid var(--bdr);border-radius:8px;padding:10px 14px;font-size:12px;min-width:160px;z-index:100;display:none;white-space:nowrap}
.tip-date{color:var(--txt2);margin-bottom:6px;font-size:11px}
.tip-row{display:flex;align-items:center;gap:8px;margin-bottom:3px}
.tip-dot{width:8px;height:8px;border-radius:50%;flex-shrink:0}
.tip-lbl{flex:1;color:var(--txt2)}
.tip-val{font-weight:600}
.pos{color:var(--pos)} .neg{color:var(--neg)} .neu{color:var(--txt)}
/* navigator */
.nav-wrap{position:relative;background:var(--bg2);border:1px solid var(--bdr);border-radius:8px;overflow:hidden;margin-bottom:10px;height:64px}
#navCanvas{display:block;width:100%;height:64px;cursor:default}
/* period return */
.period-box{background:var(--bg2);border:1px solid var(--bdr);border-radius:8px;padding:12px 16px}
.period-dates{font-size:12px;color:var(--txt2);margin-bottom:8px;display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.period-dates input{background:var(--bg3);border:1px solid var(--bdr);border-radius:4px;color:var(--txt);font-size:12px;font-family:inherit;padding:2px 6px;color-scheme:dark}
.period-dates input:focus{outline:none;border-color:var(--accent)}
.ret-list{display:flex;flex-wrap:wrap;gap:16px}
.ret-item{display:flex;align-items:center;gap:8px}
.ret-dot{width:10px;height:10px;border-radius:50%}
.ret-lbl{font-size:13px;color:var(--txt2)}
.ret-val{font-size:15px;font-weight:700}
/* ETF table */
.flt-bar{flex-wrap:wrap;justify-content:flex-start}
#typeFlt{border-left:1px solid var(--bdr);padding-left:12px}
#etfSearch{margin-left:auto}
.flt-bar + .tbl-bar{margin-top:0}
#etfSearch,#addCode{background:var(--bg2);border:1px solid var(--bdr);border-radius:6px;color:var(--txt);font-size:13px;font-family:inherit;padding:6px 10px;width:200px;color-scheme:dark}
#etfSearch:focus,#addCode:focus{outline:none;border-color:var(--accent)}
.tbl-bar{display:flex;justify-content:space-between;align-items:center;gap:12px;margin:18px 0 8px}
.sel-note{font-size:13px;color:var(--txt2);transition:color .2s}
.sel-note.full{color:var(--gold)} .sel-note.flash{color:var(--warn)}
.etf-tbl input:disabled{cursor:not-allowed;opacity:.35}
.sw{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:6px;vertical-align:-1px}
.more-btn{padding:6px 12px;background:var(--bg2);border:1px solid var(--bdr);border-radius:6px;color:var(--txt);font-size:13px;cursor:pointer;font-family:inherit}
.more-btn:hover{background:var(--bg3)}
.tbl-wrap{background:var(--bg2);border:1px solid var(--bdr);border-radius:8px;overflow-x:auto}
.etf-tbl{width:100%;border-collapse:collapse;font-size:13px;white-space:nowrap}
.etf-tbl th{padding:10px 12px;color:var(--txt2);font-weight:500;text-align:right;border-bottom:1px solid var(--bdr);cursor:pointer;user-select:none}
.etf-tbl th.l,.etf-tbl td.l{text-align:left}
.etf-tbl th.c,.etf-tbl td.c{text-align:center}
.etf-tbl th.nosort{cursor:default}
.etf-tbl th .ar{opacity:.4;margin-left:2px;font-size:11px}
.etf-tbl th.sorted{color:var(--txt)} .etf-tbl th.sorted .ar{opacity:1;color:var(--accent)}
.etf-tbl td{padding:10px 12px;text-align:right;border-top:1px solid rgba(48,54,61,.6);font-variant-numeric:tabular-nums}
.etf-tbl tbody tr:hover{background:var(--bg3)}
.etf-tbl input{width:16px;height:16px;cursor:pointer;accent-color:var(--accent)}
.etf-tbl .code{font-weight:700} .etf-tbl .nm{color:var(--txt2);margin-left:4px;font-size:12px}
.etf-tbl .muted{color:var(--txt2)} .etf-tbl .warn{color:var(--gold);margin-left:4px;cursor:help}
.etf-tbl .more{display:none} .etf-tbl.show-more .more{display:table-cell}
.etf-tbl .rngcol{background:rgba(74,158,255,.08)} .etf-tbl th.rngcol{color:var(--accent);white-space:nowrap}
</style>
</head>
<body>

<div class="hdr">
  <div class="hdr-l">
    <div class="hdr-title">ETF 績效比較</div>
    <form class="add-form" id="addForm">
      <input type="text" id="addCode" list="addList" placeholder="輸入代號加入比較" autocomplete="off">
      <button class="more-btn" type="submit">加入</button>
      <span class="sel-note" id="addMsg"></span>
    </form>
    <datalist id="addList"></datalist>
  </div>
  <div class="hdr-time">收盤資料到 __DATA_DATE__｜來源：證交所、櫃買中心、FinMind｜更新：__GENERATED_AT__</div>
</div>

<div class="chips-row" id="chipsRow"></div>

<div class="ctrl-row">
  <div class="range-btns" id="rangeBtns">
    <button class="rbtn" data-r="ytd">年初至今</button>
    <button class="rbtn" data-r="1m">近1月</button>
    <button class="rbtn" data-r="3m">近1季</button>
    <button class="rbtn" data-r="6m">近半年</button>
    <button class="rbtn on" data-r="1y">近1年</button>
    <button class="rbtn" data-r="3y">近3年</button>
    <button class="rbtn" data-r="5y">近5年</button>
    <button class="rbtn" data-r="10y">近10年</button>
    <button class="rbtn" data-r="all">全歷史</button>
  </div>
  <div class="type-btns">
    <button class="tbtn on" data-t="line">折線</button>
    <button class="tbtn" data-t="bar">柱狀圖</button>
  </div>
</div>

<div class="chart-wrap" id="chartWrap">
  <canvas id="mainChart"></canvas>
  <div id="tip"></div>
</div>

<div class="nav-wrap"><canvas id="navCanvas"></canvas></div>

<div class="period-box">
  <div class="period-dates"><input type="date" id="pdStart"> → <input type="date" id="pdEnd"> <span id="pdLbl"></span></div>
  <div class="ret-list" id="retList"></div>
</div>

<div class="tbl-bar flt-bar">
  <div class="range-btns" id="catBtns"></div>
  <div class="range-btns" id="typeFlt"></div>
  <input type="search" id="etfSearch" placeholder="搜尋代號或名稱">
</div>
<div class="tbl-bar"><span class="sel-note" id="selNote"></span><button class="more-btn" id="moreBtn">更多期間（3/5/10年、年化）▸</button></div>
<div class="tbl-wrap">
  <table class="etf-tbl" id="etfTbl">
    <thead><tr id="etfHead"></tr></thead>
    <tbody id="etfBody"></tbody>
  </table>
</div>

<script src="etf_perf_data.js?v=__DATA_VER__"></script>
<script>
/* ── 讀入資料 ──────────────────────────────────────────────────────── */
const ETF_DATA = ETF_PERF.items.map(({s, v, ...e}) => ({
  ...e,
  series: v.map((x, i) => [ETF_PERF.dates[s + i], x]).filter(p => p[1] !== null),
}));

/* ── 狀態 ─────────────────────────────────────────────────────────── */
let activeRange = '1y';
let chartType   = 'line';
const MAX_SEL = 12;
const PALETTE = ['#4a9eff', '#f0883e', '#3fb950', '#d2a8ff', '#ff7b72', '#f2cc60', '#56d4dd', '#ff9bce',
                 '#cc33aa', '#6666ee', '#66aaaa', '#668833'];
let activeSet   = new Set(ETF_DATA.filter(e => e.is_index || e.code === '0050').map(e => e.code));
const colorOf   = new Map();   // ETF 代號 → 色盤顏色（依勾選順序分配，取消即釋放）

function syncColors() {
  for (const c of [...colorOf.keys()]) if (!activeSet.has(c)) colorOf.delete(c);
  for (const e of ETF_DATA) {
    if (e.is_index) continue;
    if (activeSet.has(e.code) && !colorOf.has(e.code)) {
      const used = new Set(colorOf.values());
      colorOf.set(e.code, PALETTE.find(p => !used.has(p)) || PALETTE[0]);
    }
    e.color = colorOf.get(e.code) || '#8b949e';
  }
}
function selCount() { return ETF_DATA.filter(e => !e.is_index && activeSet.has(e.code)).length; }
let mainChart   = null;
let hoverCode = null, pinCode = null;   // 點亮的線：滑鼠移到標籤（暫時）、點標籤（固定）

/* 點亮一條線：該線變粗並移到最上層，其他變淡 */
function applyFocus() {
  const f = hoverCode || pinCode;
  document.querySelectorAll('.chip').forEach(c => c.classList.toggle('pin', c.dataset.code === pinCode));
  if (chartType !== 'line' || !mainChart) return;
  const on = mainChart.data.datasets.some(ds => ds._etf.code === f);
  for (const ds of mainChart.data.datasets) {
    const me = on && ds._etf.code === f, w = ds._etf.is_index ? 1.5 : 2;
    ds.borderColor = on && !me ? ds._etf.color + '30' : ds._etf.color;
    ds.borderWidth = me ? w + 1.5 : w;
    ds.order = me ? -1 : 0;
  }
  mainChart.update('none');
}

// Navigator state
let navLeft = 0, navRight = 1;
let navDrag = null;
let navDragX = 0, navDragL0 = 0, navDragR0 = 0;

let allDates = [], dateIdx = new Map();

/* ── 日期工具 ─────────────────────────────────────────────────────── */
function rangeStartDate(rng, dates) {
  const last = dates[dates.length - 1];
  const d = new Date(last);
  switch (rng) {
    case 'ytd': return `${d.getFullYear()}-01-01`;
    case '1m':  d.setMonth(d.getMonth()-1); return d.toISOString().slice(0,10);
    case '3m':  d.setMonth(d.getMonth()-3); return d.toISOString().slice(0,10);
    case '6m':  d.setMonth(d.getMonth()-6); return d.toISOString().slice(0,10);
    case '1y':  d.setFullYear(d.getFullYear()-1); return d.toISOString().slice(0,10);
    case '3y':  d.setFullYear(d.getFullYear()-3); return d.toISOString().slice(0,10);
    case '5y':  d.setFullYear(d.getFullYear()-5); return d.toISOString().slice(0,10);
    case '10y': d.setFullYear(d.getFullYear()-10); return d.toISOString().slice(0,10);
    default:    return dates[0];
  }
}

function fmt(s) { return s.replace(/-/g,'/'); }

function timeUnit(sd, ed) {
  const days = (new Date(ed) - new Date(sd)) / 86400000;
  if (days <= 92)  return 'day';
  if (days <= 800) return 'month';
  return 'year';
}

/* ── YTD 基準：去年最後一個交易日 ──────────────────────────────── */
function ytdBase(etf, sd) {
  const yearStr = sd.slice(0, 4);
  const prev = etf.series.filter(([d]) => d < `${yearStr}-01-01`);
  return prev.length ? prev[prev.length - 1][1] : null;
}

/* ── 折線圖 datasets ─────────────────────────────────────────────── */
function buildLineDatasets(sd, ed) {
  return ETF_DATA.filter(e => activeSet.has(e.code)).map(etf => {
    const filtered = etf.series.filter(([d]) => d >= sd && d <= ed);
    if (!filtered.length) return null;
    const base = (activeRange === 'ytd' ? ytdBase(etf, sd) : null) ?? filtered[0][1];
    return {
      label: etf.code,
      data: filtered.map(([d, v]) => ({ x: d, y: +((v / base - 1) * 100).toFixed(3) })),
      borderColor: etf.color,
      backgroundColor: 'transparent',
      borderWidth: etf.is_index ? 1.5 : 2,
      borderDash: etf.is_index ? [6, 4] : [],
      pointRadius: 0,
      pointHoverRadius: 4.5,
      pointHoverBackgroundColor: etf.color,
      pointHoverBorderColor: '#0d1117',
      pointHoverBorderWidth: 2,
      pointHitRadius: 0,
      tension: 0,
      _etf: etf,
    };
  }).filter(Boolean);
}

/* ── 柱狀圖 data（水平長條，比較各 ETF 區間總報酬）──────────────── */
function buildBarData(sd, ed) {
  const labels = [], values = [], colors = [];
  for (const etf of ETF_DATA) {
    if (!activeSet.has(etf.code)) continue;
    const pts = etf.series.filter(([d]) => d >= sd && d <= ed);
    if (pts.length < 2) continue;
    const baseVal = (activeRange === 'ytd' ? ytdBase(etf, sd) : null) ?? pts[0][1];
    labels.push(`${etf.code} ${etf.name}`);
    values.push(+((pts[pts.length-1][1] / baseVal - 1) * 100).toFixed(2));
    colors.push(etf.color);
  }
  return { labels, values, colors };
}

/* ── Chart.js 插件：crosshair（折線圖用）──────────────────────────── */
const crosshairPlugin = {
  id: 'xhair',
  afterEvent(chart, args) {
    const t = args.event.type;
    if (t === 'mousemove') { chart._xhairX = args.event.x; args.changed = true; }
    else if (t === 'mouseout') { chart._xhairX = null; args.changed = true; }
  },
  afterDraw(chart) {
    if (chart._xhairX == null || chart.config.type !== 'line') return;
    const { ctx, chartArea } = chart;
    const x = chart._xhairX;
    if (x < chartArea.left || x > chartArea.right) return;
    ctx.save();
    ctx.beginPath(); ctx.moveTo(x, chartArea.top); ctx.lineTo(x, chartArea.bottom);
    ctx.strokeStyle = 'rgba(139,148,158,.45)';
    ctx.lineWidth = 1; ctx.setLineDash([4,4]); ctx.stroke();
    ctx.restore();
  }
};

/* ── Chart.js 插件：bar 右端標籤 ──────────────────────────────────── */
const barLabelPlugin = {
  id: 'barLabel',
  afterDatasetsDraw(chart) {
    if (chart.config.options.indexAxis !== 'y') return;
    const { ctx } = chart;
    const ds = chart.data.datasets[0];
    if (!ds) return;
    ctx.save();
    ctx.font = 'bold 13px "Microsoft JhengHei",sans-serif';
    ctx.textBaseline = 'middle';
    chart.getDatasetMeta(0).data.forEach((bar, i) => {
      const v   = ds.data[i];
      const txt = (v >= 0 ? '+' : '') + v.toFixed(2) + '%';
      ctx.fillStyle = v >= 0 ? '#f85149' : '#3fb950';
      ctx.fillText(txt, bar.x + 8, bar.y);
    });
    ctx.restore();
  }
};

Chart.register(crosshairPlugin, barLabelPlugin);

// 各線各自取離滑鼠最近的日期（各 ETF 上市日不同，'index' 模式會對錯日期）；
// 滑鼠在該線資料範圍外則不取
Chart.Interaction.modes.perSeriesX = function(chart, e) {
  const pos = Chart.helpers.getRelativePosition(e, chart);
  const items = [];
  chart.data.datasets.forEach((ds, di) => {
    const pts = chart.getDatasetMeta(di).data;
    if (!pts.length) return;
    const step = pts.length > 1 ? Math.abs(pts[1].x - pts[0].x) : 0;
    if (pos.x < pts[0].x - step || pos.x > pts[pts.length - 1].x + step) return;
    let lo = 0, hi = pts.length - 1;
    while (hi - lo > 1) { const m = (lo + hi) >> 1; pts[m].x < pos.x ? lo = m : hi = m; }
    const i = Math.abs(pts[lo].x - pos.x) <= Math.abs(pts[hi].x - pos.x) ? lo : hi;
    items.push({ element: pts[i], datasetIndex: di, index: i });
  });
  return items;
};

/* ── 建主圖 ──────────────────────────────────────────────────────── */
function buildChart(sd, ed) {
  if (mainChart) mainChart.destroy();
  const ctx = document.getElementById('mainChart').getContext('2d');

  if (chartType === 'line') {
    document.getElementById('chartWrap').style.height = '420px';
    const unit = timeUnit(sd, ed);
    mainChart = new Chart(ctx, {
      type: 'line',
      data: { datasets: buildLineDatasets(sd, ed) },
      options: {
        responsive: true, maintainAspectRatio: false, animation: false,
        interaction: { mode: 'perSeriesX', intersect: false },
        plugins: {
          legend: { display: false },
          tooltip: { enabled: false, external: externalLineTooltip },
        },
        scales: {
          x: {
            type: 'time',
            time: {
              unit,
              displayFormats: { day: 'MM/dd', month: "yy/MM", year: 'yyyy' },
              tooltipFormat: 'yyyy/MM/dd',
            },
            grid: { color: 'rgba(48,54,61,.5)' },
            ticks: { color: '#8b949e', maxRotation: 0, font: { size: 11 }, maxTicksLimit: 12 },
            border: { color: '#30363d' },
          },
          y: {
            grid: { color: 'rgba(48,54,61,.5)' },
            ticks: {
              color: '#8b949e', font: { size: 11 },
              callback: v => (v >= 0 ? '+' : '') + v.toFixed(0) + '%',
            },
            border: { color: '#30363d' },
          }
        }
      }
    });
    if (pinCode) applyFocus();
  } else {
    // 水平柱狀圖：比較各 ETF 區間總報酬
    const { labels, values, colors } = buildBarData(sd, ed);
    const barH = Math.max(60, labels.length * 56);
    document.getElementById('chartWrap').style.height = (barH + 60) + 'px';

    mainChart = new Chart(ctx, {
      type: 'bar',
      data: {
        labels,
        datasets: [{
          data: values,
          backgroundColor: colors.map(c => c + 'cc'),
          borderColor: colors,
          borderWidth: 1.5,
          borderRadius: 4,
          borderSkipped: false,
        }]
      },
      options: {
        indexAxis: 'y',
        responsive: true, maintainAspectRatio: false, animation: false,
        layout: { padding: { right: 90 } },
        plugins: {
          legend: { display: false },
          tooltip: { enabled: false },
          barLabel: {},
        },
        scales: {
          x: {
            grid: { color: 'rgba(48,54,61,.5)' },
            ticks: {
              color: '#8b949e', font: { size: 11 },
              callback: v => (v >= 0 ? '+' : '') + v.toFixed(0) + '%',
            },
            border: { color: '#30363d' },
          },
          y: {
            grid: { color: 'rgba(0,0,0,0)' },
            ticks: { color: '#e6edf3', font: { size: 13 } },
            border: { color: '#30363d' },
          }
        }
      }
    });
  }
}

/* ── 折線圖外部 tooltip ──────────────────────────────────────────── */
function externalLineTooltip({ chart, tooltip }) {
  const el = document.getElementById('tip');
  if (!tooltip.dataPoints || !tooltip.dataPoints.length) { el.style.display = 'none'; return; }

  const date = tooltip.dataPoints[0].label || tooltip.dataPoints[0].raw?.x || '';
  let html = `<div class="tip-date">${date}</div>`;
  for (const dp of tooltip.dataPoints) {
    const etf = dp.dataset._etf;
    if (!etf) continue;
    const v   = typeof dp.raw === 'object' ? dp.raw.y : dp.raw;
    const cls = v > 0 ? 'pos' : v < 0 ? 'neg' : 'neu';
    const sgn = v >= 0 ? '+' : '';
    html += `<div class="tip-row">
      <div class="tip-dot" style="background:${etf.color}"></div>
      <span class="tip-lbl">${etf.code}</span>
      <span class="tip-val ${cls}">${sgn}${v.toFixed(2)}%</span>
    </div>`;
  }

  el.innerHTML = html;
  el.style.display = 'block';

  const wrap = document.getElementById('chartWrap');
  const wW   = wrap.offsetWidth;
  const TW   = 190;
  let tx = tooltip.caretX + 16;
  const ty = Math.max(4, Math.min(tooltip.caretY - 30, wrap.offsetHeight - el.offsetHeight - 4));
  if (tx + TW > wW - 8) tx = tooltip.caretX - TW - 16;
  el.style.left = tx + 'px';
  el.style.top  = ty + 'px';
}

/* ── Navigator ───────────────────────────────────────────────────── */
let navCtx = null;
const navCache = new Map(); // ETF 代號 → [{fx,fy}]，勾選時才計算

function initNav() {
  const canvas = document.getElementById('navCanvas');
  navCtx = canvas.getContext('2d');

  // Resize canvas to actual pixel size
  const dpr = window.devicePixelRatio || 1;
  const W   = canvas.offsetWidth;
  const H   = canvas.offsetHeight;
  canvas.width  = W * dpr;
  canvas.height = H * dpr;
  navCtx.scale(dpr, dpr);

  setupNavEvents();
}

function navPts(etf) {
  if (!navCache.has(etf.code)) {
    // 依日期定位（上市較晚的 ETF 只畫在其上市後區段）
    const N = Math.max(1, allDates.length - 1);
    const vals = etf.series.map(([, v]) => v);
    const mn = Math.min(...vals), rng = Math.max(...vals) - mn || 1;
    navCache.set(etf.code, etf.series.map(([d, v]) => ({ fx: dateIdx.get(d) / N, fy: 1 - (v - mn) / rng })));
  }
  return navCache.get(etf.code);
}

function drawNav() {
  if (!navCtx) return;
  const canvas = document.getElementById('navCanvas');
  const W = canvas.offsetWidth, H = canvas.offsetHeight;
  const PAD = 5;
  navCtx.clearRect(0, 0, W, H);

  // bg
  navCtx.fillStyle = '#161b22';
  navCtx.fillRect(0, 0, W, H);

  // dim zones
  const lx = navLeft * W, rx = navRight * W;
  navCtx.fillStyle = 'rgba(0,0,0,.45)';
  navCtx.fillRect(0, 0, lx, H);
  navCtx.fillRect(rx, 0, W - rx, H);

  // lines
  for (const etf of ETF_DATA) {
    if (!activeSet.has(etf.code)) continue;
    const pts = navPts(etf);
    navCtx.beginPath();
    navCtx.strokeStyle = etf.color;
    navCtx.lineWidth = 1.5;
    navCtx.globalAlpha = .7;
    for (let i = 0; i < pts.length; i++) {
      const px = pts[i].fx * W;
      const py = PAD + pts[i].fy * (H - PAD * 2);
      i === 0 ? navCtx.moveTo(px, py) : navCtx.lineTo(px, py);
    }
    navCtx.stroke();
    navCtx.globalAlpha = 1;
  }

  // selection box (gold dashed)
  navCtx.strokeStyle = '#f0c040';
  navCtx.lineWidth = 1.5;
  navCtx.setLineDash([3, 3]);
  navCtx.strokeRect(lx + .5, .5, rx - lx - 1, H - 1);
  navCtx.setLineDash([]);

  // handles (solid gold lines)
  navCtx.strokeStyle = '#f0c040';
  navCtx.lineWidth = 2;
  navCtx.beginPath(); navCtx.moveTo(lx, 0); navCtx.lineTo(lx, H); navCtx.stroke();
  navCtx.beginPath(); navCtx.moveTo(rx, 0); navCtx.lineTo(rx, H); navCtx.stroke();
}

function navFxFromEvent(e) {
  const canvas = document.getElementById('navCanvas');
  const rect   = canvas.getBoundingClientRect();
  return Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
}

function navRegion(fx) {
  const HW = 0.012;
  if (Math.abs(fx - navLeft)  < HW) return 'L';
  if (Math.abs(fx - navRight) < HW) return 'R';
  if (fx > navLeft && fx < navRight) return 'M';
  return null;
}

function setupNavEvents() {
  const canvas = document.getElementById('navCanvas');

  canvas.addEventListener('mousemove', e => {
    const r = navRegion(navFxFromEvent(e));
    canvas.style.cursor = r === 'L' || r === 'R' ? 'ew-resize' : r === 'M' ? 'grab' : 'default';
  });

  canvas.addEventListener('mousedown', e => {
    const fx = navFxFromEvent(e);
    const r  = navRegion(fx);
    if (!r) return;
    navDrag  = r;
    navDragX = fx;
    navDragL0 = navLeft;
    navDragR0 = navRight;
    e.preventDefault();
  });

  document.addEventListener('mousemove', e => {
    if (!navDrag) return;
    const fx = navFxFromEvent(e);
    const dx = fx - navDragX;
    const MIN_W = 0.01;
    if (navDrag === 'L') {
      navLeft = Math.max(0, Math.min(navDragL0 + dx, navRight - MIN_W));
    } else if (navDrag === 'R') {
      navRight = Math.max(navLeft + MIN_W, Math.min(1, navDragR0 + dx));
    } else {
      const w = navDragR0 - navDragL0;
      let nl = navDragL0 + dx;
      let nr = nl + w;
      if (nl < 0) { nl = 0; nr = w; }
      if (nr > 1) { nr = 1; nl = 1 - w; }
      navLeft = nl; navRight = nr;
    }
    // 拖動時清除 range 按鈕選取
    document.querySelectorAll('.rbtn').forEach(b => b.classList.remove('on'));
    activeRange = 'custom';
    drawNav();
    applyNavRange();
  });

  document.addEventListener('mouseup', () => {
    navDrag = null;
    document.getElementById('navCanvas').style.cursor = 'default';
  });
}

function applyNavRange() {
  const n  = allDates.length;
  const si = Math.min(Math.round(navLeft  * (n - 1)), n - 2);
  const ei = Math.min(Math.round(navRight * (n - 1)), n - 1);
  const sd = allDates[Math.max(0, si)];
  const ed = allDates[ei];
  buildChart(sd, ed);
  updatePeriod(sd, ed, null);
}

function syncNavToRange() {
  if (!allDates.length) return;
  const sd  = rangeStartDate(activeRange, allDates);
  const ed  = allDates[allDates.length - 1];
  const si  = allDates.findIndex(d => d >= sd);
  navLeft   = si < 0 ? 0 : si / (allDates.length - 1);
  navRight  = 1;
}

/* ── Period return ────────────────────────────────────────────────── */
const RANGE_LABEL = {
  ytd:'年初至今', '1m':'近1月', '3m':'近1季', '6m':'近半年',
  '1y':'近1年',  '3y':'近3年', '5y':'近5年', '10y':'近10年', all:'全歷史',
};

function updatePeriod(sd, ed, rnglbl) {
  // 使用者正在輸入的欄位不覆寫，離開欄位時再同步
  for (const [id, v] of [['pdStart', sd], ['pdEnd', ed]]) {
    const el = document.getElementById(id);
    if (document.activeElement !== el) el.value = v;
  }
  document.getElementById('pdLbl').textContent = rnglbl ? `（${rnglbl}）` : '';

  let html = '';
  for (const etf of ETF_DATA) {
    if (!activeSet.has(etf.code)) continue;
    const pts = etf.series.filter(([d]) => d >= sd && d <= ed);
    if (pts.length < 2) continue;
    const baseVal = (rnglbl === '年初至今' ? ytdBase(etf, sd) : null) ?? pts[0][1];
    const ret = (pts[pts.length - 1][1] / baseVal - 1) * 100;
    const sgn = ret >= 0 ? '+' : '';
    const cls = ret >= 0 ? 'pos' : 'neg';
    const retDot = etf.is_index
      ? `<div class="ret-dot" style="background:transparent;border:2px dashed ${etf.color};border-radius:2px"></div>`
      : `<div class="ret-dot" style="background:${etf.color}"></div>`;
    const retLbl = etf.is_index ? `${etf.name}<span style="font-size:10px;color:var(--txt2);margin-left:3px">(含息)</span>` : `${etf.code} ${etf.name}`;
    html += `<div class="ret-item">
      ${retDot}
      <span class="ret-lbl">${retLbl}</span>
      <span class="ret-val ${cls}">${sgn}${ret.toFixed(2)}%</span>
    </div>`;
  }
  document.getElementById('retList').innerHTML = html;
}

/* ── Chips ─────────────────────────────────────────────────────────── */
function renderChips() {
  let html = '';
  for (const etf of ETF_DATA) {
    const on = activeSet.has(etf.code);
    if (!etf.is_index && !on) continue;   // ETF 由下方表格勾選才顯示
    const dot = etf.is_index
      ? `<div class="chip-dot" style="background:transparent;border:2px dashed ${etf.color};border-radius:2px"></div>`
      : `<div class="chip-dot" style="background:${etf.color}"></div>`;
    const lbl = etf.is_index ? etf.name : `${etf.code} ${etf.name}`;
    html += `<div class="chip${on?'':' off'}" data-code="${etf.code}">
      ${dot}
      <span>${lbl}</span>
      <button class="chip-rm" data-code="${etf.code}" title="隱藏/顯示">×</button>
    </div>`;
  }
  document.getElementById('chipsRow').innerHTML = html;
  document.querySelectorAll('.chip').forEach(chip => {
    const c = chip.dataset.code;
    const hover = code => e => { if (e.pointerType === 'mouse') { hoverCode = code; applyFocus(); } };
    chip.addEventListener('pointerenter', hover(c));
    chip.addEventListener('pointerleave', hover(null));
    chip.addEventListener('click', () => { pinCode = pinCode === c ? null : c; applyFocus(); });
  });
  document.querySelectorAll('.chip-rm').forEach(btn => {
    btn.addEventListener('click', ev => {
      ev.stopPropagation();
      const c = btn.dataset.code;
      activeSet.has(c) ? activeSet.delete(c) : activeSet.add(c);
      onSelChange();
    });
  });
}

function onSelChange() {
  hoverCode = null;
  if (!activeSet.has(pinCode)) pinCode = null;
  syncColors(); renderChips(); renderTable(); updateAll(); applyFocus();
}

/* ── ETF 表格 ─────────────────────────────────────────────────────── */
const TBL_COLS = [
  {k:'sel',  t:'比較', cls:'c', nosort:true},
  {k:'idx',  t:'#',    cls:'c', nosort:true},
  {k:'code', t:'ETF(代號)', cls:'l'},
  {k:'close', t:'收盤'},
  {k:'chg',  t:'漲跌幅',   pct:true},
  {k:'rng',  t:'自訂區間', pct:true, cls:'rngcol'},   // 標題改顯示圖表目前的起訖日
  {k:'ytd',  t:'年初至今', pct:true},
  {k:'1m',   t:'近1月',    pct:true},
  {k:'3m',   t:'近1季',    pct:true},
  {k:'6m',   t:'近半年',   pct:true},
  {k:'1y',   t:'近1年',    pct:true},
  {k:'3y',   t:'近3年',    pct:true, more:true},
  {k:'5y',   t:'近5年',    pct:true, more:true},
  {k:'10y',  t:'近10年',   pct:true, more:true},
  {k:'all',  t:'全歷史',   pct:true},
  {k:'cagr', t:'年化',     pct:true, more:true},
  {k:'listed', t:'上市日'},
];
let tblSort = {k: 'code', dir: 1};
const CATS = {all:'全部', tw:'台股', os:'海外', atw:'主動台股', aos:'主動海外'};
const TYPES = {all:'不限類型', cap:'市值型', div:'高股息'};
let tblCat = 'all', tblType = 'all', tblQuery = '';
const inFlt = (e, cat, type) => !e.is_index && (cat === 'all' || e.cat === cat) && (type === 'all' || e.type === type);

// 市場與類型可同時選；按鈕上的檔數會扣掉另一組已選的條件
function renderFilters() {
  const draw = (id, defs, cur, cnt) => {
    document.getElementById(id).innerHTML = Object.entries(defs).map(([k, t]) =>
      `<button class="tbtn${k === cur ? ' on' : ''}" data-c="${k}">${t} ${ETF_DATA.filter(e => cnt(e, k)).length}</button>`).join('');
  };
  draw('catBtns', CATS,  tblCat,  (e, k) => inFlt(e, k, tblType));
  draw('typeFlt', TYPES, tblType, (e, k) => inFlt(e, tblCat, k));
}
let curPeriod = null;   // 與上方圖表同步的區間 {sd, ed, lbl}

// 含息報酬（與圖表同一條 series）；上市晚於區間起點則回傳 null
function retFor(etf, rng) {
  const s = etf.series;
  if (s.length < 2) return null;
  const last = s[s.length - 1][1];
  if (rng === 'all') return (last / s[0][1] - 1) * 100;
  const sd = rangeStartDate(rng, [s[0][0], s[s.length - 1][0]]);
  let base;
  if (rng === 'ytd') base = ytdBase(etf, sd);
  else if (sd >= s[0][0]) { const p = s.find(([d]) => d >= sd); base = p && p[1]; }
  return base ? (last / base - 1) * 100 : null;
}
// 圖表目前區間的含息報酬（算法同上方區間報酬列表）；上市晚於區間起點則回傳 null，避免拿不完整的期間比較
function rngRet(etf) {
  if (!curPeriod) return null;
  const {sd, ed, lbl} = curPeriod, s = etf.series;
  if (!s.length || s[0][0] > sd) return null;
  const pts = s.filter(([d]) => d >= sd && d <= ed);
  if (pts.length < 2) return null;
  const base = (lbl === '年初至今' ? ytdBase(etf, sd) : null) ?? pts[0][1];
  return (pts[pts.length - 1][1] / base - 1) * 100;
}
function cagrFor(etf) {
  const s = etf.series;
  if (s.length < 2) return null;
  const yrs = (new Date(s[s.length - 1][0]) - new Date(s[0][0])) / 864e5 / 365.25;
  return yrs >= 1 ? (Math.pow(s[s.length - 1][1] / s[0][1], 1 / yrs) - 1) * 100 : null;
}
function fmtPct(v) {
  if (v === null || v === undefined || !isFinite(v)) return '<span class="muted">—</span>';
  return `<span class="${v > 0 ? 'pos' : v < 0 ? 'neg' : 'neu'}">${v > 0 ? '+' : ''}${v.toFixed(2)}%</span>`;
}

function renderTable() {
  const rows = ETF_DATA.filter(e => inFlt(e, tblCat, tblType)
      && `${e.code} ${e.name}`.toUpperCase().includes(tblQuery)).map(e => {
    const r = {etf: e, code: e.code, close: e.close, chg: e.chg, listed: e.listed, cagr: cagrFor(e), rng: rngRet(e)};
    for (const k of ['ytd', '1m', '3m', '6m', '1y', '3y', '5y', '10y', 'all']) r[k] = retFor(e, k);
    return r;
  });
  const n = selCount(), full = n >= MAX_SEL;
  const note = document.getElementById('selNote');
  note.textContent = `已選 ${n} / ${MAX_SEL} 檔${full ? '（已達上限，取消勾選後可再選）' : ''}`;
  note.classList.toggle('full', full);
  const {k, dir} = tblSort;
  rows.sort((a, b) => {
    const x = a[k], y = b[k];
    if (x === null || x === undefined) return 1;
    if (y === null || y === undefined) return -1;
    return (x < y ? -1 : x > y ? 1 : 0) * dir;
  });
  document.getElementById('etfHead').innerHTML = TBL_COLS.map(c => {
    const on = k === c.k;
    const cls = [c.cls, c.more && 'more', c.nosort && 'nosort', on && 'sorted'].filter(Boolean).join(' ');
    const ar = c.nosort ? '' : `<span class="ar">${on ? (dir > 0 ? '▲' : '▼') : '⇅'}</span>`;
    const t = c.k === 'rng' && curPeriod ? `${fmt(curPeriod.sd).slice(2)}～${fmt(curPeriod.ed).slice(2)}` : c.t;
    return `<th class="${cls}" data-k="${c.k}" title="${c.k === 'rng' ? '與上方圖表選的區間同步' : ''}">${t}${ar}</th>`;
  }).join('');
  document.getElementById('etfBody').innerHTML = rows.map((r, i) => '<tr>' + TBL_COLS.map(c => {
    const more = c.more ? ' more' : '';
    switch (c.k) {
      case 'sel': {
        const on = activeSet.has(r.code);
        return `<td class="c"><input type="checkbox" data-code="${r.code}"${on ? ' checked' : ''}${!on && full ? ' disabled title="最多同時比較 ' + MAX_SEL + ' 檔"' : ''}></td>`;
      }
      case 'idx':  return `<td class="c muted">${i + 1}</td>`;
      case 'code': return `<td class="l">${activeSet.has(r.code) ? `<span class="sw" style="background:${r.etf.color}"></span>` : ''}<span class="code">${r.code}</span><span class="nm">${r.etf.name}</span>${r.etf.warn ? `<span class="warn" title="單日漲跌特別大，可能是溢價劇烈變動，也可能漏了分割：${r.etf.warn}">⚠</span>` : ''}</td>`;
      case 'close': return `<td>${r.close ?? '—'}</td>`;
      case 'listed': return `<td>${fmt(r.listed)}</td>`;
      default:     return `<td class="${(more + ' ' + (c.cls || '')).trim()}">${fmtPct(r[c.k])}</td>`;
    }
  }).join('') + '</tr>').join('') || `<tr><td class="c muted" colspan="${TBL_COLS.length}">沒有符合的 ETF</td></tr>`;
}

function flashSelNote() {
  const note = document.getElementById('selNote');
  note.classList.add('flash');
  setTimeout(() => note.classList.remove('flash'), 900);
}

function initTable() {
  document.getElementById('etfHead').addEventListener('click', e => {
    const th = e.target.closest('th');
    if (!th || th.classList.contains('nosort')) return;
    const key = th.dataset.k;
    tblSort = {k: key, dir: tblSort.k === key ? -tblSort.dir : (key === 'code' || key === 'listed' ? 1 : -1)};
    renderTable();
  });
  document.getElementById('etfBody').addEventListener('change', e => {
    if (e.target.type !== 'checkbox') return;
    const c = e.target.dataset.code;
    if (e.target.checked && selCount() >= MAX_SEL) {
      e.target.checked = false;
      flashSelNote();
      return;
    }
    e.target.checked ? activeSet.add(c) : activeSet.delete(c);
    onSelChange();
  });
  const onFlt = (id, set) => document.getElementById(id).addEventListener('click', e => {
    const b = e.target.closest('button');
    if (!b) return;
    set(b.dataset.c);
    renderFilters();
    renderTable();
  });
  onFlt('catBtns', v => tblCat = v);
  onFlt('typeFlt', v => tblType = v);
  renderFilters();
  document.getElementById('etfSearch').addEventListener('input', e => {
    tblQuery = e.target.value.trim().toUpperCase();
    renderTable();
  });
  document.getElementById('moreBtn').addEventListener('click', () => {
    const t = document.getElementById('etfTbl');
    const on = t.classList.toggle('show-more');
    document.getElementById('moreBtn').textContent = `更多期間（3/5/10年、年化）${on ? '▾' : '▸'}`;
  });
  renderTable();
}

/* ── 輸入代號加入比較 ───────────────────────────────────────────────── */
function initAdd() {
  const inp = document.getElementById('addCode'), msg = document.getElementById('addMsg');
  const etfs = ETF_DATA.filter(e => !e.is_index);
  document.getElementById('addList').innerHTML = etfs.map(e => `<option value="${e.code}">${e.name}</option>`).join('');
  document.getElementById('addForm').addEventListener('submit', ev => {
    ev.preventDefault();
    const fail = [];
    for (const c of inp.value.toUpperCase().split(/[\\s,，、]+/).filter(Boolean)) {   // 可一次輸入多檔
      if (!etfs.some(e => e.code === c)) fail.push(`找不到 ${c}`);
      else if (activeSet.has(c)) fail.push(`${c} 已在比較中`);
      else if (selCount() >= MAX_SEL) fail.push(`${c} 未加入，最多 ${MAX_SEL} 檔`);
      else activeSet.add(c);
    }
    msg.textContent = fail.join('；');
    inp.value = '';
    onSelChange();
  });
}

/* ── 全局更新 ─────────────────────────────────────────────────────── */
function updateAll() {
  let sd, ed;
  if (activeRange === 'custom') {
    const n = allDates.length;
    sd = allDates[Math.max(0, Math.round(navLeft  * (n - 1)))];
    ed = allDates[Math.min(n - 1, Math.round(navRight * (n - 1)))];
  } else {
    sd = rangeStartDate(activeRange, allDates);
    ed = allDates[allDates.length - 1];
    syncNavToRange();
  }
  buildChart(sd, ed);
  drawNav();
  updatePeriod(sd, ed, RANGE_LABEL[activeRange]);
  // 區間有變才重畫表格的「自訂區間」欄
  if (!curPeriod || curPeriod.sd !== sd || curPeriod.ed !== ed) {
    curPeriod = {sd, ed, lbl: RANGE_LABEL[activeRange]};
    if (document.getElementById('etfBody')) renderTable();
  }
}

/* ── 初始化 ───────────────────────────────────────────────────────── */
function init() {
  allDates = ETF_PERF.dates;
  dateIdx = new Map(allDates.map((d, i) => [d, i]));

  syncColors();
  renderChips();

  // Range buttons
  document.querySelectorAll('.rbtn').forEach(btn => {
    btn.addEventListener('click', () => {
      document.querySelectorAll('.rbtn').forEach(b => b.classList.remove('on'));
      btn.classList.add('on');
      activeRange = btn.dataset.r;
      updateAll();
    });
  });

  // Type buttons
  document.querySelectorAll('.type-btns .tbtn').forEach(btn => {
    btn.addEventListener('click', () => {
      document.querySelectorAll('.type-btns .tbtn').forEach(b => b.classList.remove('on'));
      btn.classList.add('on');
      chartType = btn.dataset.t;
      updateAll();
    });
  });

  // 自填日期：對齊到區間內的交易日，套用為自訂區間
  const pdS = document.getElementById('pdStart'), pdE = document.getElementById('pdEnd');
  pdS.min = pdE.min = allDates[0];
  pdS.max = pdE.max = allDates[allDates.length - 1];
  const onDateInput = () => {
    const si = allDates.findIndex(d => d >= pdS.value);
    const ei = allDates.findLastIndex(d => d <= pdE.value);
    if (!pdS.value || !pdE.value || si < 0 || ei <= si) return;
    navLeft  = si / (allDates.length - 1);
    navRight = ei / (allDates.length - 1);
    document.querySelectorAll('.rbtn').forEach(b => b.classList.remove('on'));
    activeRange = 'custom';
    updateAll();
  };
  for (const el of [pdS, pdE]) {
    el.addEventListener('change', onDateInput);
    el.addEventListener('blur', () => setTimeout(updateAll));  // 離開欄位：顯示對齊後的交易日（無效輸入則還原）
  }

  initNav();
  initTable();
  initAdd();
  updateAll();
}

window.addEventListener('load', init);
</script>
</body>
</html>
'''

if __name__ == "__main__":
    main()
