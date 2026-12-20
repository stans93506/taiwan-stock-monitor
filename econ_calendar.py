# -*- coding: utf-8 -*-
"""
行事曆分頁：月曆呈現
  - 美國重要數據：calendar_manual.json 的全年日程（BLS/BEA），每週以 ForexFactory 核對更正；
    另把 ForexFactory 當週其他美國高重要性事件一併列入；FOMC 由聯準會網站自動抓全年
  - 台指期結算日：每月第三個星期三，遇休市順延（休市日來自證交所 OpenAPI）
  - 台股法說會：公開資訊觀測站，只列 calendar_manual.json 的 tw_conf_watch（目前只有台積電）
  - 美股財報：calendar_manual.json 的追蹤清單，日期向 Nasdaq 查詢（查不到可手動補）
網路抓取都有節流（各自幾小時～一週一次），結果存 calendar_cache.json。
"""

import json, re, time, html as _html
from datetime import datetime, date, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

BASE = Path(__file__).parent
MANUAL_FILE = BASE / "calendar_manual.json"
CACHE_FILE = BASE / "calendar_cache.json"
ET, TW = ZoneInfo("America/New_York"), ZoneInfo("Asia/Taipei")
_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                     "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"}

US_NAMES = {"NFP": "非農就業報告", "CPI": "CPI 消費者物價", "PPI": "PPI 生產者物價",
            "GDP": "GDP", "PCE": "PCE 物價", "FOMC": "FOMC 利率決議"}
# ForexFactory 標題 → 對應手動日程的 key（用來核對日期）
FF_KEY = [(r"^Non-Farm Employment Change$", "NFP"), (r"^CPI m/m$", "CPI"), (r"^PPI m/m$", "PPI"),
          (r"GDP q/q$", "GDP"), (r"^Core PCE Price Index m/m$", "PCE"), (r"^Federal Funds Rate$", "FOMC")]
# ForexFactory 其他常見高重要性事件的中文名稱（沒列到的保留英文）
FF_ZH = {"Retail Sales m/m": "零售銷售", "Core Retail Sales m/m": "核心零售銷售",
         "ISM Manufacturing PMI": "ISM 製造業 PMI", "ISM Services PMI": "ISM 服務業 PMI",
         "JOLTS Job Openings": "JOLTS 職缺", "Unemployment Claims": "初領失業金",
         "Fed Chair Powell Speaks": "聯準會主席談話", "FOMC Meeting Minutes": "FOMC 會議紀要",
         "Prelim UoM Consumer Sentiment": "密大消費者信心（初值）", "ADP Non-Farm Employment Change": "ADP 就業",
         "Core CPI m/m": "核心 CPI", "Core PPI m/m": "核心 PPI", "Unemployment Rate": "失業率",
         "Average Hourly Earnings m/m": "平均時薪", "FOMC Statement": "FOMC 聲明",
         "FOMC Press Conference": "FOMC 記者會", "CB Consumer Confidence": "諮商會消費者信心"}

HOURS = 3600


def _load(p: Path, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def _stale(cache: dict, key: str, hours: float) -> bool:
    return time.time() - cache.get("_at", {}).get(key, 0) > hours * HOURS


def _touch(cache: dict, key: str) -> None:
    cache.setdefault("_at", {})[key] = time.time()


# ── 抓取 ───────────────────────────────────────────────────────────────
def _fetch_ff(cache: dict) -> None:
    r = requests.get("https://nfs.faireconomy.media/ff_calendar_thisweek.json", headers=_UA, timeout=20)
    ff = cache.setdefault("ff", {})
    n = 0
    for e in r.json():
        if e.get("country") == "USD" and e.get("impact") == "High":
            ff[f"{e['title']}|{e['date']}"] = {"title": e["title"], "dt": e["date"],
                                               "fc": e.get("forecast") or "", "prev": e.get("previous") or ""}
            n += 1
    print(f"  [行事曆] ForexFactory 本週美國高重要性事件 {n} 筆")


# BLS 官方 API（免金鑰）：用指數算公布值。非農＝就業人數月增（千人），CPI／PPI＝季調指數月增率
BLS_SERIES = {"NFP": "CES0000000001", "CPI": "CUSR0000SA0", "PPI": "WPSFD4"}


def _fetch_txo(cache: dict) -> None:
    """期交所「選擇權每日交易行情」：取最近一個交易日的台指選擇權，算各週選的支撐／壓力
    推算價位＝買賣權平價（買權、賣權結算價最接近的履約價 K，K＋買權結算價−賣權結算價）；
    支撐＝推算價位往下 5% 內賣權未平倉最多的履約價，壓力＝往上 5% 內買權未平倉最多的履約價"""
    import csv, io
    rows = None
    d = date.today()
    for _ in range(7):   # 今天的資料可能還沒出，往前找最近一個有資料的交易日
        r = requests.post("https://www.taifex.com.tw/cht/3/optDataDown", headers=_UA, timeout=60,
                          data={"down_type": 1, "commodity_id": "TXO", "commodity_id2": "",
                                "queryStartDate": d.strftime("%Y/%m/%d"), "queryEndDate": d.strftime("%Y/%m/%d")})
        t = r.content.decode("cp950", "replace")
        if t.startswith("交易日期"):
            rows = [x for x in csv.DictReader(io.StringIO(t)) if x.get("交易時段") == "一般"]
            if rows:
                break
        d -= timedelta(days=1)
        time.sleep(1)
    if not rows:
        print("  [行事曆] ⚠ 期交所選擇權資料抓不到")
        return
    data_date = d.isoformat()

    def f(x):
        try:
            return float(x)
        except (TypeError, ValueError):
            return None

    series = {}
    for x in rows:
        sid = x["到期月份(週別)"].strip()
        if not re.fullmatch(r"\d{6}([WF]\d)?", sid):   # 週三（W）、週五（F）週選與月選
            continue
        exp = x["契約到期日"].strip()
        exp = f"{exp[:4]}-{exp[4:6]}-{exp[6:8]}"
        if exp <= data_date:   # 當天結算的不再更新，保留結算前一天的數字
            continue
        s = series.setdefault(sid, {"exp": exp, "oi": {"買權": {}, "賣權": {}}, "st": {"買權": {}, "賣權": {}}})
        k = f(x["履約價"])
        s["oi"][x["買賣權"]][k] = int(f(x["未沖銷契約數"]) or 0)
        s["st"][x["買賣權"]][k] = f(x["結算價"])
    txo = cache.setdefault("txo", {})
    for sid, s in series.items():
        C, P = s["oi"]["買權"], s["oi"]["賣權"]
        ks = [k for k, v in s["st"]["買權"].items() if v and s["st"]["賣權"].get(k)]
        if not ks or not C or not P:
            continue
        k0 = min(ks, key=lambda k: abs(s["st"]["買權"][k] - s["st"]["賣權"][k]))
        F = k0 + s["st"]["買權"][k0] - s["st"]["賣權"][k0]
        below = [k for k in P if F * 0.95 <= k <= F and P[k] > 0]
        above = [k for k in C if F <= k <= F * 1.05 and C[k] > 0]
        if not below or not above:
            continue
        b, a = max(below, key=lambda k: P[k]), max(above, key=lambda k: C[k])
        txo[sid] = {"exp": s["exp"], "kind": "週三週選" if "W" in sid else "週五週選" if "F" in sid else f"{int(sid[4:])}月月選", "data": data_date, "F": round(F),
                    "put_k": int(b), "put_oi": P[b], "call_k": int(a), "call_oi": C[a],
                    "put_tot": sum(P.values()), "call_tot": sum(C.values())}
    print(f"  [行事曆] 選擇權未平倉（{data_date}）：{', '.join(sorted(series))}")


def _fetch_bls(cache: dict) -> None:
    r = requests.post("https://api.bls.gov/publicAPI/v1/timeseries/data/", headers=_UA, timeout=30,
                      json={"seriesid": list(BLS_SERIES.values())}).json()
    if r.get("status") != "REQUEST_SUCCEEDED":
        raise RuntimeError(r.get("message"))
    bls = cache.setdefault("bls", {})
    for s in r["Results"]["series"]:
        bls[s["seriesID"]] = {f"{x['year']}-{x['period'][1:]}": float(x["value"])
                              for x in s["data"] if x["period"].startswith("M") and x["period"] != "M13"
                              and re.fullmatch(r"-?\d+(\.\d+)?", x["value"])}   # 缺值為 "-"
    print(f"  [行事曆] BLS 公布值更新（最新 {max(bls[BLS_SERIES['NFP']])}）")


def _bls_value(cache: dict, key: str, ym: str):
    """回傳 (公布值字串, 數值)；該月尚未公布則 (None, None)"""
    s = cache.get("bls", {}).get(BLS_SERIES.get(key, ""), {})
    y, m = map(int, ym.split("-"))
    prev = f"{y - (m == 1)}-{12 if m == 1 else m - 1:02d}"
    if ym not in s or prev not in s:
        return None, None
    if key == "NFP":
        v = s[ym] - s[prev]
        return f"{v:.0f}K", v
    v = round((s[ym] / s[prev] - 1) * 100, 1)
    return f"{v:.1f}%", v


def _fetch_fomc(cache: dict) -> None:
    t = requests.get("https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm", headers=_UA, timeout=20).text
    months = {m: i for i, m in enumerate(["January", "February", "March", "April", "May", "June", "July",
                                          "August", "September", "October", "November", "December"], 1)}
    out = []
    parts = re.split(r"(\d{4}) FOMC Meetings", t)
    for i in range(1, len(parts) - 1, 2):
        year = int(parts[i])
        pairs = re.findall(r'fomc-meeting__month[^>]*>\s*<strong>([^<]+)</strong>.*?fomc-meeting__date[^>]*>([^<]+)<',
                           parts[i + 1], re.S)
        for mon, days in pairs:
            mon_last = mon.strip().split("/")[-1]
            m = next((v for k, v in months.items() if k.startswith(mon_last[:3])), None)
            d = re.findall(r"\d+", days)
            if m and d:   # 決議日為會議最後一天
                out.append({"date": f"{year}-{m:02d}-{int(d[-1]):02d}", "sep": "*" in days})
    if out:
        cache["fomc"] = sorted({e["date"]: e for e in out}.values(), key=lambda e: e["date"])
        print(f"  [行事曆] FOMC 會議 {len(out)} 場")


def _fetch_holidays(cache: dict) -> None:
    rows = requests.get("https://openapi.twse.com.tw/v1/holidaySchedule/holidaySchedule", headers=_UA, timeout=20).json()
    hol = set(cache.get("holidays", []))
    for r in rows:
        if "開始交易" in r["Name"] or "最後交易" in r["Name"]:
            continue
        roc = r["Date"]
        hol.add(f"{int(roc[:-4]) + 1911}-{roc[-4:-2]}-{roc[-2:]}")
    cache["holidays"] = sorted(hol)


def _fetch_mops(cache: dict, ym: str) -> None:
    y, m = map(int, ym.split("-"))
    r = requests.post("https://mopsov.twse.com.tw/mops/web/ajax_t100sb02_1", headers=_UA, timeout=30,
                      data={"encodeURIComponent": 1, "step": 1, "firstin": 1, "off": 1, "TYPEK": "sii",
                            "year": y - 1911, "month": f"{m:02d}", "co_id": ""})
    try:
        t = r.content.decode("utf-8")
    except UnicodeDecodeError:
        t = r.content.decode("cp950", "replace")
    rows = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", t, re.S):
        tds = [_html.unescape(re.sub(r"<[^>]+>", " ", x)).strip() for x in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        tds = [re.sub(r"\s+", " ", x) for x in tds]
        if len(tds) >= 6 and re.fullmatch(r"\d{4}", tds[0]):
            dm = re.match(r"(\d{2,3})/(\d{2})/(\d{2})", tds[2])
            if dm:
                rows.append({"code": tds[0], "name": tds[1],
                             "date": f"{int(dm[1]) + 1911}-{dm[2]}-{dm[3]}", "time": tds[3][:5],
                             "place": tds[4], "desc": tds[5]})
    if rows or "查無" in t:
        cache.setdefault("mops", {})[ym] = rows
        print(f"  [行事曆] 法說會 {ym}：{len(rows)} 場（上市）")
    else:
        print(f"  [行事曆] ⚠ 法說會 {ym} 抓取失敗，沿用舊資料")


def _fetch_earnings(cache: dict, ticker: str) -> None:
    r = requests.get(f"https://api.nasdaq.com/api/analyst/{ticker}/earnings-date",
                     headers={**_UA, "Accept": "application/json"}, timeout=20)
    d = (r.json() or {}).get("data") or {}
    txt = d.get("reportText") or ""
    m = re.search(r"(\d{2})/(\d{2})/(\d{4})", txt)
    if m:
        timing = "盤後" if "after market close" in txt else "盤前" if "before market open" in txt else ""
        new = {"date": f"{m[3]}-{m[1]}-{m[2]}", "timing": timing}
        # 每家保留多筆：已過的日期留著當歷史；尚未到的日期以最新查到的為準（預估日改了就取代）
        today = date.today().isoformat()
        old = cache.setdefault("earn", {}).get(ticker, [])
        if isinstance(old, dict):   # 舊格式只存一筆
            old = [old]
        keep = [e for e in old if e["date"] < today and e["date"] != new["date"]]
        cache["earn"][ticker] = keep + [new]


def update() -> None:
    """節流抓取各資料來源；任一來源失敗不影響其他來源，沿用快取"""
    cache = _load(CACHE_FILE, {})
    manual = _load(MANUAL_FILE, {})
    today = date.today()
    nxt = (today.replace(day=1) + timedelta(days=32)).replace(day=1)
    jobs = [("ff", 6, lambda: _fetch_ff(cache)),
            ("fomc", 24, lambda: _fetch_fomc(cache)),
            ("holidays", 24 * 7, lambda: _fetch_holidays(cache))]
    for ym in (today.strftime("%Y-%m"), nxt.strftime("%Y-%m")):
        jobs.append((f"mops{ym}", 6, lambda ym=ym: _fetch_mops(cache, ym)))
    for tk in manual.get("us_earnings_watch", {}):
        jobs.append((f"earn{tk}", 24, lambda tk=tk: _fetch_earnings(cache, tk)))
    # BLS 公布值：近 3 天有非農／CPI／PPI 公布就每小時查一次（公布後盡快抓到），平常一天一次
    recent = any(s["key"] in BLS_SERIES and 0 <= (today - date.fromisoformat(s["date"])).days <= 3
                 for s in manual.get("us_data", []))
    jobs.append(("bls", 1 if recent else 24, lambda: _fetch_bls(cache)))
    jobs.append(("txo", 3, lambda: _fetch_txo(cache)))
    for key, hours, fn in jobs:
        if not _stale(cache, key, hours):
            continue
        try:
            fn()
            _touch(cache, key)
        except Exception as e:
            print(f"  [行事曆] ⚠ {key} 抓取失敗：{e}")
        if key.startswith(("mops", "earn")):
            time.sleep(1)
    # 法說會只留近 4 個月
    keep = (today - timedelta(days=100)).strftime("%Y-%m")
    cache["mops"] = {k: v for k, v in cache.get("mops", {}).items() if k >= keep}
    cache["txo"] = {k: v for k, v in cache.get("txo", {}).items() if v["exp"][:7] >= keep}
    cache["earn"] = {tk: [e for e in (v if isinstance(v, list) else [v]) if e["date"][:7] >= keep]
                     for tk, v in cache.get("earn", {}).items()}
    CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


# ── 組成事件 ───────────────────────────────────────────────────────────
def _et_to_tw(d: str, hm: str) -> datetime:
    return datetime.fromisoformat(f"{d}T{hm}").replace(tzinfo=ET).astimezone(TW)


def _settlement_days(holidays: set, start: date, end: date) -> list[date]:
    out = []
    y, m = start.year, start.month
    while date(y, m, 1) <= end:
        d = date(y, m, 1)
        d += timedelta(days=(2 - d.weekday()) % 7 + 14)   # 第三個星期三
        while d.weekday() >= 5 or d.isoformat() in holidays:
            d += timedelta(days=1)
        out.append(d)
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _trading_days(holidays: set, year: int, month: int) -> list[date]:
    """該月所有交易日。1/1、12/25 固定休市：證交所 API 年底只回傳隔年休市日，快取可能沒有當年的"""
    d, out = date(year, month, 1), []
    while d.month == month:
        if d.weekday() < 5 and (d.month, d.day) not in ((1, 1), (12, 25)) and d.isoformat() not in holidays:
            out.append(d)
        d += timedelta(days=1)
    return out


def _cny_days(holidays: set, year: int) -> list[date] | None:
    """春節封關：[封關前 3 日, 前 1 日, 封關日]；休市日尚未公布時回傳 None"""
    days = [d for m in (1, 2, 3) for d in _trading_days(holidays, year, m)]
    for i in range(3, len(days) - 1):
        if (days[i + 1] - days[i]).days >= 7:   # 一年中只有春節會連休這麼久
            return [days[i - 3], days[i - 1], days[i]]
    return None


def _num(s: str):
    """'150K'、'0.3%'、'-20K' → 數值；無法解析回傳 None"""
    m = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*[K%]?\s*", s or "")
    return float(m[1]) if m else None


def _is_invited(desc: str) -> bool:
    """公開資訊觀測站沒有獨立欄位，從摘要判斷：受券商等邀請參加的論壇 vs 公司自己舉辦"""
    return bool(re.search(r"受邀|邀請|應邀|證券.{0,8}(舉辦|主辦|合辦)|論壇|Forum|Conference|Corporate Day|Tech Tour",
                          desc, re.I))


def build_events() -> list[dict]:
    cache, manual = _load(CACHE_FILE, {}), _load(MANUAL_FILE, {})
    today = date.today()
    start, end = today - timedelta(days=62), today + timedelta(days=400)
    ev = []

    def add(d: datetime | date, t: str, cat: str, title: str, note: str = "", st: str = "", **extra):
        dd = d.date() if isinstance(d, datetime) else d
        if start <= dd <= end:
            ev.append({"d": dd.isoformat(), "t": t, "cat": cat, "title": title, "note": note, "st": st, **extra})

    # 美國數據：手動日程＋FOMC，用 ForexFactory 核對
    ff = []
    for e in cache.get("ff", {}).values():
        dt = datetime.fromisoformat(e["dt"])
        key = next((k for pat, k in FF_KEY if re.search(pat, e["title"])), None)
        ff.append({"title": e["title"], "et": dt.astimezone(ET), "key": key,
                   "fc": e.get("fc", ""), "prev": e.get("prev", "")})
    sched = [dict(s) for s in manual.get("us_data", [])]
    sched += [{"key": "FOMC", "date": f["date"], "time_et": "14:00",
               "ref": "含經濟預測" if f.get("sep") else ""} for f in cache.get("fomc", [])]
    used_slots = set()   # 已有手動日程的美東時段，ForexFactory 同時段的其他事件（如失業率）不重複列
    for s in sched:
        et_date = date.fromisoformat(s["date"])
        hit = [f for f in ff if f["key"] == s["key"] and abs((f["et"].date() - et_date).days) <= 10]
        st, f = "", None
        if hit:
            f = min(hit, key=lambda f: abs((f["et"].date() - et_date).days))
            st = "confirmed" if f["et"].date() == et_date else "corrected"
            et_date, hm = f["et"].date(), f["et"].strftime("%H:%M")
        else:
            hm = s["time_et"]
        tw = _et_to_tw(et_date.isoformat(), hm)
        used_slots.add((et_date.isoformat(), hm))
        note = f"美東 {et_date.month}/{et_date.day} {hm}" + (f"；{s['ref']}" if s.get("ref") else "")
        if st == "corrected":
            note += f"；原定 {s['date'][5:].replace('-', '/')}，已依 ForexFactory 更正"
        # 預估／前值來自 ForexFactory（只有當週抓得到）；公布值來自 BLS（非農、CPI、PPI）
        vals = {"fc": f["fc"] if f else "", "prev": f["prev"] if f else "", "act": ""}
        rm = re.match(r"(\d{1,2})月", s.get("ref", ""))
        if s["key"] in BLS_SERIES and rm:
            m = int(rm[1])
            rel = date.fromisoformat(s["date"])
            ym = f"{rel.year - (m > rel.month)}-{m:02d}"
            vals["act"], av = _bls_value(cache, s["key"], ym)
            vals["act"] = vals["act"] or ""
            if not vals["prev"]:
                pm = f"{int(ym[:4]) - (m == 1)}-{12 if m == 1 else m - 1:02d}"
                vals["prev"] = _bls_value(cache, s["key"], pm)[0] or ""
            fcn = _num(vals["fc"])
            if av is not None and fcn is not None and av != fcn:
                vals["cmp"] = "高於預期" if av > fcn else "低於預期"
        add(tw, tw.strftime("%H:%M"), "fomc" if s["key"] == "FOMC" else "us",
            US_NAMES[s["key"]], note, st, **{k: v for k, v in vals.items() if v})
    for f in ff:
        slot = (f["et"].date().isoformat(), f["et"].strftime("%H:%M"))
        if f["key"] or slot in used_slots:
            continue
        tw = f["et"].astimezone(TW)
        add(tw, tw.strftime("%H:%M"), "us", FF_ZH.get(f["title"], f["title"]),
            f"美東 {f['et'].month}/{f['et'].day} {slot[1]}；ForexFactory 本週高重要性事件", "confirmed",
            **{k: f[k] for k in ("fc", "prev") if f[k]})

    # 週選／月選結算：支撐（下方賣權最多）／壓力（上方買權最多）
    for sid, o in cache.get("txo", {}).items():
        add(date.fromisoformat(o["exp"]), "13:30", "txo", f"{o['kind']}結算",
            f"{sid}｜資料日 {o['data'][5:].replace('-', '/')}；推算價位 {o['F']:,}；"
            f"下方（推算價位往下 5% 內）賣權未平倉最多 {o['put_k']:,}（{o['put_oi']:,} 口），"
            f"上方（往上 5% 內）買權未平倉最多 {o['call_k']:,}（{o['call_oi']:,} 口）；"
            f"賣權共 {o['put_tot']:,} 口、買權共 {o['call_tot']:,} 口，"
            f"Put/Call {o['put_tot'] / o['call_tot'] * 100:.1f}%；資料來源：期交所選擇權每日交易行情",
            info=f"支撐 {o['put_k']:,}（{o['put_oi']:,}口）｜壓力 {o['call_k']:,}（{o['call_oi']:,}口）")

    # 台指期結算
    for d in _settlement_days(set(cache.get("holidays", [])), start, end):
        add(d, "13:30", "settle", "台指期結算", "台指期／台指選擇權月結算（每月第三個星期三，遇休市順延）")

    # 操作策略提醒（只寫怎麼操作）
    hol = set(cache.get("holidays", []))
    md = lambda d: f"{d.month}/{d.day}"
    for y in range(start.year - 1, end.year + 1):
        # 窗口重疊（回測 Excel「重疊處理」）：合併成一份部位、總部位不超過 1 倍，出場以較晚結束的窗口為準
        tds = lambda yy, mm: _trading_days(hol, yy + (mm - 1) // 12, (mm - 1) % 12 + 1)
        me = {m: (tds(y, m)[-2], tds(y, m + 1)[2]) for m in range(1, 13)}   # 月底進場日、次月出場日
        me_in, me_out = me[12]
        cny = _cny_days(hol, y)
        j_in, j_out = me[1]
        ov = bool(cny) and j_in <= cny[2] and cny[0] <= j_out   # 1 月底月底窗口與春節重疊
        a_first = ov and cny[0] <= j_in                          # 春節先開始（月底訊號在封關前 3 日之後）

        # 聖誕行情：12 月倒數第 6 個交易日進場，年底出場；進階版留一半到 1 月第 2 個交易日；不設停損
        dec = _trading_days(hol, y, 12)
        d_in, d_out, d_jan = dec[-6], dec[-1], _trading_days(hol, y + 1, 1)[1]
        add(d_in, "13:45", "strat", "聖誕進場（收盤）",
            f"台指聖誕行情：13:45 收盤前買進台指期近月 1 倍，不設停損，以口數控制風險。"
            f"首選 {md(d_out)} 收盤全部平倉；進階 {md(d_out)} 先平一半，剩餘抱到 {md(d_jan)} 收盤。"
            f"{md(me_in)} 若收盤站上 60MA（月底訊號），不加碼，全部改抱到 {md(me_out)}")
        add(d_out, "13:45", "strat", "聖誕出場（收盤）",
            f"台指聖誕行情（{md(d_in)} 進場）：{md(me_in)} 月底訊號成立＝今天不平倉，全部抱到 {md(me_out)} 收盤。"
            f"沒有訊號：首選＝今日收盤全部平倉；進階＝先平一半，剩餘抱到 {md(d_jan)} 收盤（不設停損）")
        add(d_jan, "13:45", "strat", "聖誕進階出場（收盤）",
            f"台指聖誕行情進階版：收盤前剩餘一半部位全部平倉（{md(d_in)} 進場、{md(d_out)} 已平一半）；"
            f"{md(me_in)} 月底訊號成立則延到 {md(me_out)}")

        # 春節封關：前 3 日、前 1 日各買一半，封關日全部平倉
        if cny:
            d3, d1, d0 = cny
            later = md(max(j_out, d0))
            add(d3, "13:45", "strat", "封關買一半（前3日）",
                f"春節封關策略：13:45 前買進總口數的一半（例：共 2 口小台，買 1 口）。"
                f"{md(d1)} 再買另一半，{md(d0)} 封關日 13:45 前全部平倉；不設緊停損，以口數控制風險"
                + (f"。{md(j_in)} 月底訊號成立會補到 1 倍並延後出場，見當天提醒" if a_first else
                   f"。{md(j_in)} 進場的月底部位還在就不加碼（總部位 1 倍），出場以較晚結束的窗口為準（{later}）" if ov else ""))
            add(d1, "13:45", "strat", "封關買另一半（前1日）",
                (f"春節封關策略＋月初效應：今天也是月底進場日。13:45 收盤前價格 > 60MA＝補到 1 倍並延後出場（見月底進場提醒）；"
                 f"沒站上就照常買剩下的一半。{md(d0)} 封關日依有無月底訊號決定是否出場" if a_first and j_in == d1 else
                 f"春節封關策略：13:45 前買進剩下的一半（{md(d3)} 已買一半）"
                 + (f"；{md(j_in)} 月底訊號成立已補到 1 倍的話，今天不再加碼" if a_first else
                    f"；月底部位還在就不加碼" if ov else "")
                 + f"。{md(d0)} 封關日 13:45 前全部平倉；不設緊停損，以口數控制風險"))
            add(d0, "13:45", "strat", "封關日全部平倉",
                (f"春節封關策略：沒有 {md(j_in)} 月底訊號＝13:45 前全部平倉，不留到夜盤、不抱過年。"
                 f"月底訊號成立＝不出場，續抱跨春節休市到 {md(j_out)} 13:45 收盤前平倉，"
                 f"開紅盤起恢復 MIT 停損 = 月底進場價 × 97.5%" if a_first else
                 f"春節封關策略：13:45 前全部平倉（{md(d3)}、{md(d1)} 各買一半），不留到夜盤、不抱過年"
                 + (f"；{md(j_in)} 月底部位還在則出場以較晚結束的窗口為準（{later}）" if ov else "")))

        # 月初效應：月底倒數第 2 個交易日收盤站上 60MA 才做多，次月第 3 個交易日收盤出場
        for m in range(1, 13):
            m_in, m_out = me[m]
            if m == 12:
                note = (f"月初效應（與聖誕重疊）：聖誕部位還在，不加碼。13:45 收盤前價格 > 季線（60MA）＝月底訊號成立："
                        f"聖誕部位（初階、進階）全部改抱到 {md(m_out)} 13:45 收盤前平倉，整段不設停損；沒站上季線，聖誕照原計畫出場")
            elif m == 1 and a_first:
                d3, d1, d0 = cny
                note = (f"月初效應（與春節重疊）：13:45 收盤前價格 > 季線（60MA）＝月底訊號成立：把 {md(d3)} 的春節半倉補到 1 倍"
                        + (f"（取代 {md(d1)} 那一半）" if m_in < d1 else "") +
                        f"，之後不再加碼；重疊期間不掛月底停損。{md(d0)} 封關日不出場，續抱跨春節休市到 {md(m_out)} 13:45 收盤前平倉，"
                        f"開紅盤起掛 MIT 停損 = 今日價格 × 97.5%。沒站上季線：照春節策略做")
            else:
                note = (f"月初效應：13:45 收盤前價格 > 季線（60MA）就買進台指期；沒站上季線，本次跳過。"
                        f"進場後掛券商雲端 MIT 停損單 = 進場價 × 97.5%，觸發後當月不再進場。沒碰到停損，抱到 {md(m_out)} 13:45 收盤前平倉"
                        + (f"。與春節窗口重疊：{md(cny[0])} 起春節不加碼（總部位 1 倍）、重疊期間停損不啟用，"
                           f"出場以較晚結束的窗口為準（{md(max(m_out, cny[2]))}）" if m == 1 and ov else ""))
            add(m_in, "13:45", "strat", "月底進場（看60MA）", note)
            add(m_out, "13:45", "strat", "月初出場（收盤）",
                f"月初效應（與春節重疊）：{md(m_in)} 進場的多單今天不平倉，抱到 {md(cny[2])} 封關日 13:45 前與春節部位一起出場"
                if m == 1 and ov and cny[2] > m_out else
                f"月初效應：{md(m_in)} 進場的多單若沒碰到停損，13:45 收盤前平倉，並取消 MIT 停損單"
                + ("（12 月合併的聖誕部位一起平倉）" if m == 12 else "（含跨春節續抱的部位）" if m == 1 and a_first else ""))

    # 換月價差：結算前第 5 個交易日買遠月空近月，前 1 個交易日平倉；除息旺季 6～8 月結算不做
    sd = _settlement_days(hol, start - timedelta(days=62), end + timedelta(days=31))
    for prev, s in zip(sd, sd[1:]):
        if s.month in (6, 7, 8):
            continue
        days = [d for y, m in ((prev.year, prev.month), (s.year, s.month))
                for d in _trading_days(hol, y, m) if prev < d < s]
        d5, d1 = days[-5], days[-1]
        add(d5, "13:45", "strat", "價差進場（D-5）",
            f"台指換月價差：13:45 收盤前買遠月、空近月。{md(d1)} 13:45 收盤前兩邊一起平倉（{md(s)} 結算）")
        add(d1, "13:45", "strat", "價差出場（D-1）",
            f"台指換月價差：{md(d5)} 進場的部位，13:45 收盤前賣遠月、買回近月，兩邊一起平倉（{md(s)} 結算）")

    # 台股法說會（只列追蹤清單）
    watch_tw = manual.get("tw_conf_watch", {})
    seen = set()
    for rows in cache.get("mops", {}).values():
        for r in rows:
            k = (r["code"], r["date"], r["time"])
            if r["code"] in watch_tw and k not in seen:
                seen.add(k)
                kind = "受邀" if _is_invited(r["desc"]) else "自辦"
                add(date.fromisoformat(r["date"]), r["time"], "tw", f"{r['name']} 法說會（{kind}）",
                    f"{r['code']}｜{r['place']}｜{r['desc']}")

    # 美股財報
    watch = manual.get("us_earnings_watch", {})
    earn = []
    for tk, lst in cache.get("earn", {}).items():
        earn += [(tk, e) for e in (lst if isinstance(lst, list) else [lst])]
    for m in manual.get("us_earnings_manual", []):
        earn = [(tk, e) for tk, e in earn if not (tk == m["ticker"] and e["date"] == m["date"])]
        earn.append((m["ticker"], {"date": m["date"], "timing": m.get("timing", ""), "manual": True}))
    for tk, e in earn:
        if tk not in watch:
            continue
        timing = e.get("timing", "")
        add(date.fromisoformat(e["date"]), timing, "earn", f"{watch[tk]} 財報",
            f"{tk}｜美東日期" + (f"，{timing}（台灣時間{'隔日清晨' if timing == '盤後' else '當晚'}）" if timing else "")
            + ("" if e.get("manual") else "｜日期來自 Nasdaq 預估"), "" if e.get("manual") else "est")

    for x in manual.get("extra", []):
        add(date.fromisoformat(x["date"]), x.get("time", ""), "extra", x["title"], x.get("note", ""))

    ev.sort(key=lambda e: (e["d"], e["t"] or "99"))
    return ev


# ── 頁面 ───────────────────────────────────────────────────────────────
def generate_html() -> str:
    data = json.dumps(build_events(), ensure_ascii=False).replace("</", "<\\/")
    return f"""
<style>
.cal-bar{{display:flex;align-items:center;gap:.6rem;flex-wrap:wrap;margin-bottom:.6rem}}
.cal-bar button{{background:var(--surface);color:var(--text);border:1px solid var(--border);border-radius:.35rem;padding:.2rem .7rem;cursor:pointer}}
.cal-bar label{{font-size:.85rem;cursor:pointer;user-select:none}}
.cal-title{{font-weight:700;font-size:1.1rem;min-width:7.5rem;text-align:center}}
.cal-grid{{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));border-left:1px solid var(--border);border-top:1px solid var(--border)}}
.cal-grid>div{{border-right:1px solid var(--border);border-bottom:1px solid var(--border);min-height:7.5rem;padding:.25rem .3rem;font-size:.78rem;overflow:hidden}}
.cal-grid .hd{{min-height:0;text-align:center;color:var(--muted);font-weight:600;padding:.3rem}}
.cal-grid .out{{opacity:.35}}
.cal-grid .today{{background:rgba(79,195,247,.08);outline:1px solid #4fc3f7;outline-offset:-1px}}
.cal-dn{{font-weight:700;margin-bottom:.15rem}}
.cal-ev{{display:block;margin:.15rem 0;padding:.1rem .35rem;border-radius:.25rem;border-left:4px solid;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;cursor:pointer}}
.cal-ev .tm{{margin-right:.3rem;font-weight:700}}
.cal-val{{display:block;font-weight:400;font-size:.72rem;color:var(--text);opacity:.85;margin-top:.05rem}}
.cal-badge{{font-size:.68rem;padding:0 .25rem;border-radius:.2rem;margin-left:.2rem}}
.cal-detail{{margin-top:.6rem;padding:.6rem .8rem;border:1px solid var(--border);border-radius:.4rem;background:var(--surface);font-size:.88rem;display:none}}
.cal-note{{font-size:.8rem;color:var(--muted)}}
@media (max-width:800px){{ .cal-grid>div{{padding:.15rem;font-size:.7rem}} .cal-ev{{white-space:normal;word-break:break-all}} .cal-ev .tm{{display:block}} }}
</style>
<div class="cal-bar">
  <button id="calPrev">◀</button><span class="cal-title" id="calTitle"></span><button id="calNext">▶</button>
  <button id="calToday">今天</button>
  <span id="calFilters"></span>
</div>
<div class="cal-grid" id="calGrid"></div>
<div class="cal-detail" id="calDetail"></div>
<div class="cal-note" style="margin-top:.5rem">
  美國數據與 FOMC 以<b>台灣時間</b>標示（FOMC 決議通常在台灣隔日凌晨）；全年日程來自 BLS／BEA／聯準會，ForexFactory 公布當週日程後自動核對：
  <span class="cal-badge" style="background:#1f6f43">已確認</span> 日期相符，<span class="cal-badge" style="background:#8a5a00">已更正</span> 已改為 ForexFactory 的日期。
  美股財報為美東日期，<span class="cal-badge" style="background:#444">預估</span> 表示 Nasdaq 預估、公司尚未正式公告。台股法說會只列追蹤清單（目前為台積電）。點事件看詳細內容。
</div>
<script>
(function(){{
  var EV = {data};
  var CAT = {{us:['美國數據','#fb8c00'], fomc:['FOMC','#ff6b6b'], settle:['期貨結算','#c792ea'], txo:['選擇權','#26c6da'],
             tw:['台股法說','#4fc3f7'], earn:['美股財報','#4caf50'], strat:['策略','#ffd54f'], extra:['其他','#9aa0aa']}};
  var ST = {{confirmed:['已確認','#1f6f43'], corrected:['已更正','#8a5a00'], est:['預估','#444']}};
  var on = {{}}; Object.keys(CAT).forEach(function(k){{ on[k] = true; }});
  var now = new Date(), cur = new Date(now.getFullYear(), now.getMonth(), 1);
  function iso(d){{ return d.getFullYear()+'-'+('0'+(d.getMonth()+1)).slice(-2)+'-'+('0'+d.getDate()).slice(-2); }}
  function esc(s){{ return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/"/g,'&quot;'); }}
  var byDay = {{}}; EV.forEach(function(e, i){{ e.i = i; (byDay[e.d] = byDay[e.d] || []).push(e); }});
  document.getElementById('calFilters').innerHTML = Object.keys(CAT).filter(function(k){{
    return EV.some(function(e){{ return e.cat === k; }});
  }}).map(function(k){{
    return '<label><input type="checkbox" data-cat="'+k+'" checked> <span style="color:'+CAT[k][1]+'">■</span> '+CAT[k][0]+'</label>';
  }}).join(' ');
  // 預估／前值／公布值；公布值高於預期紅、低於預期綠
  function vals(e, sep){{
    var p = [];
    if (e.fc) p.push('預估 ' + esc(e.fc));
    if (e.prev) p.push('前值 ' + esc(e.prev));
    if (e.info) p.push(esc(e.info));
    if (e.act) p.push('公布 <b style="color:' + (e.cmp === '高於預期' ? '#ff6b6b' : e.cmp === '低於預期' ? '#4caf50' : 'inherit') + '">' + esc(e.act) + '</b>');
    return p.length ? '<span class="cal-val">' + p.join(sep) + '</span>' : '';
  }}
  function render(){{
    document.getElementById('calTitle').textContent = cur.getFullYear() + ' 年 ' + (cur.getMonth()+1) + ' 月';
    var first = new Date(cur), start = new Date(cur); start.setDate(1 - first.getDay());
    var h = '日一二三四五六'.split('').map(function(w){{ return '<div class="hd">'+w+'</div>'; }}).join('');
    var today = iso(now);
    for (var i = 0; i < 42; i++) {{
      var d = new Date(start); d.setDate(start.getDate() + i);
      if (i >= 35 && d.getMonth() !== cur.getMonth()) break;
      var k = iso(d), cls = (d.getMonth() !== cur.getMonth() ? 'out ' : '') + (k === today ? 'today' : '');
      var evs = (byDay[k] || []).filter(function(e){{ return on[e.cat]; }});
      h += '<div class="'+cls+'"><div class="cal-dn">'+d.getDate()+'</div>' + evs.map(function(e){{
        var c = CAT[e.cat][1], b = ST[e.st] ? '<span class="cal-badge" style="background:'+ST[e.st][1]+'">'+ST[e.st][0]+'</span>' : '';
        return '<span class="cal-ev" data-i="'+e.i+'" style="border-color:'+c+';background:'+c+'2e" title="'+esc(e.title+'　'+e.note)+'">'
          + (e.t ? '<span class="tm" style="color:'+c+'">'+esc(e.t)+'</span>' : '') + esc(e.title) + b + vals(e, '｜') + '</span>';
      }}).join('') + '</div>';
    }}
    document.getElementById('calGrid').innerHTML = h;
  }}
  document.getElementById('calGrid').addEventListener('click', function(ev){{
    var x = ev.target.closest('.cal-ev'), box = document.getElementById('calDetail');
    if (!x) return;
    var e = EV[+x.dataset.i];
    box.style.display = 'block';
    box.innerHTML = '<b style="color:'+CAT[e.cat][1]+'">'+CAT[e.cat][0]+'</b>　'+e.d.replace(/-/g,'/')+' '+esc(e.t)
      + '　<b>'+esc(e.title)+'</b>' + (ST[e.st] ? '<span class="cal-badge" style="background:'+ST[e.st][1]+'">'+ST[e.st][0]+'</span>' : '')
      + (e.fc || e.prev || e.act || e.info ? '<div style="margin-top:.3rem">' + vals(e, '　') + (e.cmp ? '　（' + e.cmp + '）' : '') + '</div>' : '')
      + '<div class="cal-note" style="margin-top:.3rem">'+esc(e.note)+'</div>';
  }});
  document.getElementById('calFilters').addEventListener('change', function(ev){{ on[ev.target.dataset.cat] = ev.target.checked; render(); }});
  document.getElementById('calPrev').onclick = function(){{ cur.setMonth(cur.getMonth()-1); render(); }};
  document.getElementById('calNext').onclick = function(){{ cur.setMonth(cur.getMonth()+1); render(); }};
  document.getElementById('calToday').onclick = function(){{ cur = new Date(now.getFullYear(), now.getMonth(), 1); render(); }};
  render();
}})();
</script>"""
