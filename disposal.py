"""
處置股：目前處置中的股票，以及再被公布注意幾次就會進處置的股票。

資料來源（全部是官方公告）：
- 注意／處置公告：證交所 announcement/notice、punish；櫃買中心 bulletin/attention、disposal
- 本益比：證交所 BWIBBU_d、櫃買 peQryDate；除權息參考價：證交所 TWT49U、櫃買 exDailyQ
- 每日行情：price_data/（new_high 已存）

規則依據（115/8/3 修正、115/8/10 施行）：
- 證交所「公布或通知注意交易資訊暨處置作業要點」第 6 條、「第四條異常標準之詳細數據及除外情形」
- 櫃買中心同名要點與異常標準（門檻不同）
觸發價只算得出第 1～4 款；第 5～8 款要看券商分點、信用交易等當日資料，無法事先估。
"""
import json
import re
import time
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

import requests

import daily_report
import new_high

CACHE_FILE = Path(__file__).parent / "disposal_cache.json"
DATA_DIR = Path(__file__).parent / "disposal_data"   # 每天一份結果，供頁面選日期
KEEP_DAYS = 60
_H = daily_report._H
_CN = {c: i for i, c in enumerate("一二三四五六七八九十", 1)} | {"十一": 11, "十二": 12, "十三": 13, "十四": 14}

# 異常標準：k1=第1款累積漲跌幅；k1b=第1款較低門檻（要加起迄價差 gap 元）；k34=第3、4款累積漲跌幅
# c2=第2款（天數, 漲跌幅, 差幅）；turn=第4款（週轉率, 差幅）；pe=本益比達此值或負值不看類股；lots/mturn=第3款最低量
# c5=第5款（券商張數, 占比, 占比上限）；c6=第6款（本益比, 淨值比, 成交張數, 產業淨值比倍數）；c7=第7款（券資比, 融資使用率, 融券使用率）
RULE = {
    "上市": {"k1": 32, "k1b": 25, "gap": 50, "k34": 25, "c2": ((30, 100, 85), (60, 130, 110), (90, 160, 135)),
             "c2ex": (25, 20), "turn": (10, 5), "pe": 60, "lots": 500, "mturn": 0.1, "cap": 0,
             "c5": (500, 25, 35), "c6": (60, 6, 3000, 4), "c7": (20, 25, 15)},
    "上櫃": {"k1": 30, "k1b": 23, "gap": 40, "k34": 27, "c2": ((30, 100, 80), (60, 140, 80), (90, 160, 80)),
             "c2ex": (27, 15), "turn": (5, 3), "pe": 65, "lots": 300, "mturn": 1, "cap": 8e7,
             "c5": (300, 20, 30), "c6": (65, 4, 2000, 2), "c7": (10, 20, 10)},
}


# 證交所 115/12/17 公告、12/18 起：第 1 款改為 6 日累積漲跌幅 > 35% 且差幅 ≥ 30%，刪除「25% 加 50 元價差」那一項
# （櫃買中心尚未公告同步修改，上櫃維持原標準）
K1_NEW = {"上市": ("20261218", {"k1": 35, "d1": 30, "gap": None})}


def k1_rule(mk: str, day: str) -> dict:
    """第 1 款門檻：k1 累積漲跌幅、d1 差幅、gap 起迄價差（None 表示沒有這一項）"""
    R = RULE[mk]
    base = {"k1": R["k1"], "d1": 20, "gap": R["gap"]}
    start, new = K1_NEW.get(mk, ("99999999", {}))
    return base | new if day >= start else base


def _iso(roc: str) -> str:
    """115.12.14、115/12/14、115年12月14日 → 20261214"""
    y, m, d = re.findall(r"\d+", roc)[:3]
    return f"{int(y) + 1911}{int(m):02d}{int(d):02d}"


def _num(s):
    try:
        return float(str(s).replace(",", ""))
    except ValueError:
        return None


def _get(url: str, **params) -> dict:
    time.sleep(1)
    return requests.get(url, params={"response": "json", **params}, headers=_H, timeout=40, verify=False).json()


def _is_stock(code: str) -> bool:
    return bool(re.fullmatch(r"[1-9]\d{3}", code))


# ── 抓取 ───────────────────────────────────────────────────────────────
def _fetch(cache: dict, today: datetime) -> None:
    """注意、處置每次全抓（約 70 天，一次一個請求）；基本資料、除權息、本益比一天一次"""
    a, b = (today - timedelta(days=75)), today + timedelta(days=30)   # 處置查詢是用處置期間篩選，今天公布的明天才開始
    tw = {"startDate": a.strftime("%Y%m%d"), "endDate": b.strftime("%Y%m%d")}
    tp = {"startDate": a.strftime("%Y/%m/%d"), "endDate": b.strftime("%Y/%m/%d")}
    att, last = defaultdict(dict), {}
    for mk, rows in (
        ("上市", _get("https://www.twse.com.tw/rwd/zh/announcement/notice", **tw)["data"]),
        ("上櫃", _get("https://www.tpex.org.tw/www/zh-tw/bulletin/attention", **tp)["tables"][0]["data"]),
    ):
        for r in rows:
            d = _iso(r[5])
            last[mk] = max(last.get(mk, ""), d)
            if _is_stock(r[1]):
                cl = {_CN[x] for x in re.findall(r"第\s*([一二三四五六七八九十]+)\s*款", r[4])}
                att[r[1]][d] = sorted(cl | set(att[r[1]].get(d, [])))
    pun = []
    for mk, rows, i_per, i_why in (
        ("上市", _get("https://www.twse.com.tw/rwd/zh/announcement/punish", **tw)["data"], 6, 5),
        ("上櫃", _get("https://www.tpex.org.tw/www/zh-tw/bulletin/disposal", **tp)["tables"][0]["data"], 5, 6),
    ):
        for r in rows:
            if not _is_stock(r[2]):
                continue
            s, e = re.split(r"[～~]", r[i_per])
            m = re.search(r"約每?\s*([一二三四五六七八九十\d]+)\s*分鐘", r[8])
            pun.append({"mk": mk, "code": r[2], "name": re.split(r"[(（]", r[3])[0], "ann": _iso(r[1]), "start": _iso(s),
                        "end": _iso(e), "why": r[i_why], "nth": r[7], "min": m[1] if m else ""})
    cache.update(att=att, last=last, pun=pun)

    day = new_high._day_files()[-1]
    if cache.get("base_day") == day:
        return
    f = lambda d: f"{d[:4]}/{d[4:6]}/{d[6:]}"
    info = {}
    for mk, url, k_code, k_sec, k_cap, k_sh in (
        ("上市", "https://openapi.twse.com.tw/v1/opendata/t187ap03_L", "公司代號", "產業別", "實收資本額", "已發行普通股數或TDR原股發行股數"),
        ("上櫃", "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O", "SecuritiesCompanyCode",
         "SecuritiesIndustryCode", "Paidin.Capital.NTDollars", "IssueShares"),
    ):
        for x in _get(url):
            info[str(x[k_code]).strip()] = [mk, x[k_sec], _num(x[k_cap]), _num(x[k_sh])]
    tw = _get("https://www.twse.com.tw/rwd/zh/afterTrading/BWIBBU_d", selectType="ALL", date=day).get("data", [])
    tp = _get("https://www.tpex.org.tw/www/zh-tw/afterTrading/peQryDate", date=f(day))["tables"][0]["data"]
    pe = {r[0]: _num(r[5]) for r in tw} | {r[0]: _num(r[2]) for r in tp}
    pb = {r[0]: _num(r[6]) for r in tw} | {r[0]: _num(r[6]) for r in tp}
    x0 = new_high._day_files()[-100:][0]
    ex = {}
    for r in _get("https://www.twse.com.tw/rwd/zh/exRight/TWT49U", startDate=x0, endDate=day).get("data", []):
        ex[f"{r[1]}_{_iso(r[0])}"] = _num(r[4])
    for r in _get("https://www.tpex.org.tw/www/zh-tw/bulletin/exDailyQ", startDate=f(x0), endDate=f(day))["tables"][0]["data"]:
        ex[f"{r[1]}_{_iso(r[0])}"] = _num(r[4])
    if len(info) < 1500 or len(pe) < 1500:
        raise ValueError(f"基本資料不完整（{len(info)} 檔、本益比 {len(pe)} 檔）")
    cache.update(base_day=day, info=info, pe=pe, pb=pb, ex=ex)


def update() -> None:
    cache = new_high._load_json(CACHE_FILE, {})
    _fetch(cache, daily_report._tw_now())
    text = json.dumps(cache, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    if not CACHE_FILE.exists() or CACHE_FILE.read_text(encoding="utf-8") != text:   # 沒變就不寫，避免 repo 變肥
        CACHE_FILE.write_text(text, encoding="utf-8")


# ── 計次 ───────────────────────────────────────────────────────────────
PATHS = (("連3日第1款", 3, 3, True), ("連5日", 5, 5, False), ("10日內6次", 10, 6, False), ("30日內12次", 30, 12, False))


def count_hits(seq: list[list[int]]) -> list[tuple]:
    """seq：上次處置公布後，每個交易日被公布注意的款次（舊→新）。回傳每條路徑 (名稱, 已累計, 需要, 是否限第1款)"""
    out = []
    for name, win, need, only1 in PATHS:
        ok = [(1 in s) if only1 else any(x <= 8 for x in s) for s in seq[-win:]]
        if win == need:   # 連續：從最近一天往回數
            n = next((i for i, v in enumerate(reversed(ok)) if not v), len(ok))
        else:
            n = sum(ok)
        out.append((name, n, need, only1))
    return out


def triggered(seq: list[list[int]]) -> list[str]:
    """最後一天有第 1～8 款且達標才會公布處置"""
    if not seq or not any(x <= 8 for x in seq[-1]):
        return []
    return [name for name, n, need, _ in count_hits(seq) if n >= need]


# ── 異常標準（第 1～4 款的價格條件）────────────────────────────────────
class Market:
    """以某交易日收盤為基準，算全體與類股平均；price=None 時用當日收盤（驗證用），否則代入隔日假設價"""

    def __init__(self, cache: dict, days: list[str], px: dict, ahead: bool):
        # ahead=True：days 最後一天是已收盤的今天，要試算明天，所以各期間少取一天（明天大盤假設不漲不跌）
        self.info, self.pe, self.ahead, self.days, self.px = cache["info"], cache["pe"], ahead, days, px
        self.target = _next_days(days[-1], 1)[0] if ahead else days[-1]   # 被判斷的那一天（規則依日期）
        ex, self.ret = cache.get("ex", {}), {}
        codes = [c for c in px[days[-1]] if c in self.info]
        for c in codes:
            r, pc = [], None
            for i, d in enumerate(days[-90:]):
                q = px[d].get(c)
                if not q:   # 停牌或行情檔缺漏（上櫃除息日）：用下一筆的昨收推回當天收盤
                    nx = next((px[e][c] for e in days[-90:][i + 1:] if c in px[e]), None)
                    close, ref = (nx[1], ex.get(f"{c}_{d}") or pc) if nx else (None, None)
                else:
                    close, ref = q[0], q[1]
                    if ref == close and pc and pc != close:   # 不比價日（除權息等），行情檔的昨收等於收盤
                        ref = ex.get(f"{c}_{d}") or pc
                r.append(close / ref - 1 if close and ref else 0.0)
                pc = close or pc
            self.ret[c] = r
        self.n6 = 5 if ahead else 6
        self.cum = {c: sum(r[-self.n6:]) * 100 for c, r in self.ret.items()}
        self.avg6 = self._mean(self.cum)
        self.per = {}
        for n, _, _ in RULE["上市"]["c2"]:
            k = n - 2 if ahead else n - 1   # n 日起迄 = n-1 段漲跌
            v = {}
            for c, r in self.ret.items():
                if len(r) >= k and px[days[-k - 1]].get(c):
                    p = 1.0
                    for x in r[-k:]:
                        p *= 1 + x
                    v[c] = (p - 1) * 100
            self.per[n] = (v, self._mean(v))

    def _mean(self, v: dict) -> dict:
        g = defaultdict(list)
        for c, x in v.items():
            mk, sec = self.info[c][:2]
            g[mk].append(x)
            g[mk, sec].append(x)
        return {k: (sum(x) / len(x), len(x)) for k, x in g.items()}

    def _diff_ok(self, c: str, val: float, mean: dict, need: float) -> bool:
        mk, sec, cap, _ = self.info[c]
        R = RULE[mk]
        if cap and cap < R["cap"]:
            return True
        if abs(val - mean[mk][0]) < need:
            return False
        pe, (m, n) = self.pe.get(c), mean[mk, sec]
        if n < 5 or pe is None or pe < 0 or pe >= R["pe"]:
            return True
        return abs(val - m) >= need

    def check(self, c: str, price: float, had1: bool = False) -> dict:
        """{款: 方向}；34 表示第 3、4 款的價格條件成立（還要量）。had1=30 日內曾依第 1 款公布"""
        R, close = RULE[self.info[c][0]], self.px[self.days[-1]][c][0]
        x = (price / close - 1) if self.ahead else 0.0
        chg = x if self.ahead else self.ret[c][-1]
        cum, out = self.cum[c] + x * 100, {}
        if price < 5:
            return out
        sgn = 1 if cum > 0 else -1
        first = self.px[self.days[-self.n6]].get(c)
        K = k1_rule(self.info[c][0], self.target)
        if abs(cum) > K["k1"] and self._diff_ok(c, cum, self.avg6, K["d1"]):
            out[1] = sgn
        elif K["gap"] and first and abs(price - first[0]) >= K["gap"] and self._diff_ok(c, cum, self.avg6, 20):
            if abs(cum) >= R["k1b"] if R["cap"] else abs(cum) > R["k1b"]:
                out[1] = sgn
        if abs(cum) > R["k34"] and self._diff_ok(c, cum, self.avg6, 20):
            out[34] = sgn
        for n, lim, need in R["c2"]:
            v, mean = self.per[n]
            if c not in v:
                continue
            p = ((1 + v[c] / 100) * (1 + x) - 1) * 100
            if abs(p) <= lim or p * chg <= 0 or not self._diff_ok(c, p, mean, need):
                continue
            e, e_diff = R["c2ex"]
            if had1 and (cum * p < 0 or abs(cum) <= e or not self._diff_ok(c, cum, self.avg6, e_diff)):
                continue
            out[2] = 1 if p > 0 else -1
        return out


# ── 組清單 ─────────────────────────────────────────────────────────────
def _ticks(close: float) -> list[float]:
    """隔日跌停到漲停之間的所有檔位"""
    out, p, hi = [], close * 0.9, close * 1.1
    while True:
        t = next(s for lim, s in ((10, .01), (50, .05), (100, .1), (500, .5), (1000, 1), (float("inf"), 5)) if p < lim)
        p = round(-(-round(p / t, 6) // 1) * t, 2)   # 進位到檔位
        if p > hi + 1e-6:
            return out
        out.append(p)
        p = round(p + t / 1000, 6)


def _next_days(base: str, n: int) -> list[str]:
    import econ_calendar
    hol = set(new_high._load_json(econ_calendar.CACHE_FILE, {}).get("holidays", []))
    y, m, out = int(base[:4]), int(base[4:6]), []
    while len(out) < n:
        out += [d.strftime("%Y%m%d") for d in econ_calendar._trading_days(hol, y, m) if d.strftime("%Y%m%d") > base]
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out[:n]


def _vol_stats(cache: dict, days: list[str], px: dict, codes) -> tuple[dict, dict]:
    """最後一天各市場：每檔量放大倍數（當日量 ÷ 60 日均量）、週轉率 %"""
    mult, turn = defaultdict(dict), defaultdict(dict)
    for c in codes:
        mk, _, _, sh = cache["info"][c]
        v = px[days[-1]][c][5]
        avg = sum(px[d][c][5] for d in days[-60:] if c in px[d]) / 60
        if avg:
            mult[mk][c] = v / avg
        if sh:
            turn[mk][c] = v * 1e5 / sh
    return ({k: list(v.values()) for k, v in mult.items()} | {"_": mult},
            {k: list(v.values()) for k, v in turn.items()} | {"_": turn})


def selfcheck(cache: dict, days: list[str], px: dict, after: str) -> list[dict]:
    """days 最後一天「再 1 次就處置」的股票，用 after（下一個交易日）的實際收盤自己判斷有沒有達到"""
    cand = [r for r in forecast(cache, days, px) if r["k"] == 1]
    if not cand:
        return []
    d2 = days + [after]
    M = Market(cache, d2, px, False)
    mult, turn = _vol_stats(cache, d2, px, M.ret)
    out = []
    for r in cand:
        c = r["code"]
        if c not in M.ret:
            continue
        mk = r["mk"]
        R, q = RULE[mk], px[after][c]
        had1 = any(1 in cache["att"][c].get(d, []) for d in d2[-30:-1])
        h = M.check(c, q[0], had1)
        met = {k for k in (1, 2) if k in h}
        if 34 in h:
            m, t = mult["_"][mk].get(c, 0), turn["_"][mk].get(c, 0)
            if m >= 5 and m - sum(mult[mk]) / len(mult[mk]) >= 4 and q[5] >= R["lots"] and t >= R["mturn"]:
                met.add(3)
            if t >= R["turn"][0] and t - sum(turn[mk]) / len(turn[mk]) >= R["turn"][1]:
                met.add(4)
        if r["only1"]:
            met &= {1}
        maybe = not met and not r["only1"] and 34 in h
        if met or maybe:
            out.append(r | {"q": q, "met": sorted(met), "maybe": maybe})
    return out


def forecast(cache: dict, days: list[str], px: dict) -> list[dict]:
    """days 最後一天＝注意公告已出來的最近交易日；回傳再 1 次或 2 次注意就處置的股票與隔日觸發價"""
    base = days[-1]
    ann = defaultdict(list)
    for p in cache["pun"]:
        if p["ann"] <= base:
            ann[p["code"]].append(p["ann"])
    cand = []
    for code, rec in cache["att"].items():
        last = max(ann[code], default="")
        seq = [rec.get(d, []) for d in days[-30:] if d > last]
        if code not in cache["info"] or not any(seq) or triggered(seq):   # 已達標、處置公告還沒出來的先不列
            continue
        for k in (1, 2):
            if why := triggered(seq + [[1]] * k):
                cand.append((code, k, why, seq, not triggered(seq + [[2]] * k)))
                break
    if not cand:
        return []
    M = Market(cache, days, px, True)
    today = [(c, px[base][c][5]) for c in M.ret]
    mult, turn = _vol_stats(cache, days, px, M.ret)
    # 第 6 款：全體、產業依發行股數加權的本益比、淨值比（＝總市值 ÷ 總盈餘、總淨值）
    pb_all, w = cache.get("pb", {}), defaultdict(lambda: [0.0, 0.0, 0.0])
    for c, _ in today:
        mk, sec, _, sh = cache["info"][c]
        cap = px[base][c][0] * (sh or 0)
        if (b := pb_all.get(c)) and b > 0:
            for g in (mk, (mk, sec)):
                w[g][0] += cap
                w[g][1] += cap / b
        if (e := cache["pe"].get(c)) and e > 0:
            w[mk, "pe"][0] += cap
            w[mk, "pe"][2] += cap / e
    avg = lambda g, i: w[g][0] / w[g][i] if w[g][i] else 0
    rows = []
    for code, k, why, seq, only1 in cand:
        mk, _, _, sh = cache["info"][code]
        R = RULE[mk]
        r = {"code": code, "mk": mk, "k": k, "why": why, "only1": only1, "close": None, "cond": {}, "hits": count_hits(seq),
             "rec": [(d, cache["att"][code][d]) for d in days[-30:] if d in cache["att"][code]],
             "nth": 1 + sum(1 for a in ann[code] if a in days[-29:]),
             # 連 3 日／連 5 日的計算期間內出現過第 13 款（當沖過高）→ 處置 7 天
             "len": 7 if any(13 in s for n, win in (("連3日第1款", 3), ("連5日", 5)) if n in why for s in seq[k - win:]) else 5}
        rows.append(r)
        if code not in M.ret:
            continue
        r["close"] = close = px[base][code][0]
        r["cum"] = M.cum[code]
        had1 = any(1 in cache["att"][code].get(d, []) for d in days[-29:])
        tick = _ticks(close)
        hit = [(p, M.check(code, p, had1)) for p in tick]
        for key in (1, 2, 34):
            up = [p for p, h in hit if h.get(key) == 1]
            dn = [p for p, h in hit if h.get(key) == -1]
            if len(up) == len(tick) or len(dn) == len(tick):
                r["cond"][key] = ("all", None)
            elif up:
                r["cond"][key] = ("up", min(up))
            elif dn:
                r["cond"][key] = ("dn", max(dn))
        if 34 in r["cond"] and sh:
            s59 = sum(px[d][code][5] for d in days[-59:] if code in px[d])
            m = max(5, sum(mult[mk]) / len(mult[mk]) + 4)
            v3 = max(m * s59 / (60 - m), R["lots"], R["mturn"] / 100 * sh / 1000)
            v4 = max(R["turn"][0], sum(turn[mk]) / len(turn[mk]) + R["turn"][1]) / 100 * sh / 1000
            r["vol"] = (round(v3), round(v4))
        pe, b = cache["pe"].get(code), pb_all.get(code)
        e6, pb6, lots6, ind6 = R["c6"]
        if b and sh:
            ok_pe = lambda p: pe is None or pe < 0 or (pe * p / close >= e6 and pe * p / close >= 2 * avg((mk, "pe"), 2))
            ok_pb = lambda p: b * p / close >= pb6 and b * p / close >= 2 * avg(mk, 1)
            p6 = next((p for p in tick if ok_pe(p) and ok_pb(p)), None)
            p_ind = next((p for p in tick if b * p / close >= ind6 * avg((mk, cache["info"][code][1]), 1)), None)
            r["c6"] = {"p": p6, "ind": p_ind, "vol": round(max(lots6, 0.05 * sh / 1000)), "pe": pe, "pb": b,
                       "bad": "、".join(x for x, f in (("本益比", ok_pe), ("淨值比", ok_pb)) if not f(tick[-1]))}
    far = lambda r: min([abs(p / r["close"] - 1) if p else 0 for k, (_, p) in r["cond"].items() if k == 1 or not r["only1"]], default=9)
    return sorted(rows, key=lambda r: (r["k"], far(r), r["code"]))


def current(cache: dict, base: str) -> list[dict]:
    """base（最近交易日）仍在處置，或已公布、尚未開始的股票；同一檔只留最後一次"""
    best = {}
    for p in cache["pun"]:
        if p["ann"] <= base and p["end"] >= base and p["end"] > best.get(p["code"], {}).get("end", ""):
            best[p["code"]] = p
    return sorted(best.values(), key=lambda p: (p["end"], p["code"]))


# ── 頁面 ───────────────────────────────────────────────────────────────
_MIN = {"二": 2, "五": 5, "十": 10, "二十": 20, "二十五": 25, "四十五": 45, "六十": 60}
_MARK = {1: "①", 2: "②", 34: "③④"}
_md = lambda d: f"{int(d[4:6])}/{int(d[6:])}"


def _cond_html(r: dict) -> str:
    if r["close"] is None:
        return "<span class='dp-n'>最近交易日沒有成交資料，無法試算</span>"
    R, close, nx = RULE[r["mk"]], r["close"], _md(r["next"])

    def price(key):
        c = r["cond"].get(key)
        if not c:
            return None
        kind, p = c
        if kind == "all":
            return "<b class='dp-hot'>漲跌停都符合</b>"
        return (f"<b class='{'dp-up' if kind == 'up' else 'dp-dn'}'>收盤 {'≥' if kind == 'up' else '≤'} {p:g}</b>"
                f"<span class='dp-n'>（{(p / close - 1) * 100:+.1f}%）</span>")

    no = lambda m, why="漲跌停內達不到": f"<div class='dp-c dp-off'>{m} 不符合（{nx} {why}）</div>"
    line = lambda m, t: f"<div class='dp-c'>{m} {t}</div>"
    out = []
    p1 = price(1)
    K = k1_rule(r["mk"], r["next"])
    k1t = f"6 日累積漲跌幅 &gt; {K['k1']}%、與全體及同類股平均差 {K['d1']}% 以上" + (
        f"（或 &gt; {R['k1b']}% 且 6 日起迄價差 ≥ {K['gap']} 元、差 20% 以上）" if K["gap"] else "")
    out.append(line("①", p1 + f"<span class='dp-n'>；{k1t}，假設大盤平盤試算</span>") if p1 else no("①"))
    if r["only1"] and r["k"] == 1:   # 明天只有第 1 款會進處置，其他款踩中只是多記一次注意，不列
        return "".join(out)
    if r["only1"]:
        out.append("<div class='dp-n' style='margin:.15rem 0'>這檔要第 1 款才會最快處置；以下各款也會被公布注意，計入連 5 日、10 日內 6 次等</div>")
    if p2 := price(2):
        out.append(line("②", p2 + "<span class='dp-n'>；30／60／90 日起迄漲跌幅過大</span>"))
    p34, (v3, v4) = price(34), r.get("vol", (0, 0))
    if p34:
        t3, t4 = R["turn"]
        lot5, pct5, cap5 = R["c5"]
        cr, fr, sr = R["c7"]
        out += [
            line("③", f"{p34}；量 ≥ {v3:,} 張<span class='dp-n'>（60 日均量 5 倍以上，且放大倍數比全市場平均高 4 倍）</span>"),
            line("④", f"{p34}；量 ≥ {v4:,} 張<span class='dp-n'>（週轉率 ≥ {t3}%，且比全市場平均高 {t4} 個百分點）</span>"),
            line("⑤", f"{p34}<span class='dp-n'>；單一券商當日買進或賣出 &gt; {lot5} 張，且占總量 &gt; {pct5}%（每多一家分點加 1%，上限 {cap5}%）</span>"),
            line("⑦", f"{p34}<span class='dp-n'>；前一交易日券資比 ≥ {cr}% 且是近 6 日最低的 4 倍以上，融資使用率 ≥ {fr}%、融券使用率 ≥ {sr}%，"
                      "券資比不低於前二交易日</span>"),
        ]
    else:
        out.append(no("③④⑤⑦"))
    c6 = r.get("c6")
    if not c6:
        out.append(no("⑥", "缺本益比或淨值比資料"))
    elif c6["p"] is None:
        out.append(no("⑥", f"{c6['bad']}達不到"))
    else:
        e6, pb6, lots6, ind6 = R["c6"]
        p = "<b class='dp-hot'>漲跌停都符合</b>" if c6["p"] <= close * .9 + 1e-6 else f"<b class='dp-up'>收盤 ≥ {c6['p']:g}</b>"
        ind = f"收盤 ≥ {c6['ind']:g} 時淨值比達產業平均 {ind6} 倍" if c6["ind"] else f"淨值比達產業平均 {ind6} 倍（{nx} 達不到）"
        out.append(line("⑥", f"{p}；量 ≥ {c6['vol']:,} 張<span class='dp-n'>（本益比為負或 ≥ {e6} 倍、淨值比 ≥ {pb6} 倍，都要是全體加權平均 2 倍以上；"
                              f"週轉率 ≥ 5%、成交 ≥ {lots6:,} 張）。另須符合其一：{ind}；或單一券商、單一投資人買賣金額 ≥ 1 億元且占 10% 以上</span>"))
    return "".join(out)


def _amt5(px: dict, ds: list[str], code: str) -> float:
    """ds 這幾天的平均成交額（億）：行情檔沒有成交金額，用 (開+高+低+收)/4 × 成交張數估算"""
    amt = [sum(x[:1] + x[2:5]) / 4 * x[5] * 1000 for d in ds if (x := px.get(d, {}).get(code))]
    return sum(amt) / len(amt) / 1e8 if amt else 0


def section(cache: dict, days: list[str], px: dict) -> str:
    """以 days 最後一天為基準的三張表（每天存一份到 DATA_DIR，供選日期看舊的）"""
    names = new_high._load_json(new_high.NAMES_FILE, {}) | {p["code"]: p["name"] for p in cache["pun"]}
    base = days[-1]
    nx = _next_days(base, 12)
    rows, cur = forecast(cache, days, px), current(cache, base)
    in_pun = {p["code"] for p in cur if p["end"] > base}
    badge = lambda mk: f"<span class='badge {'badge-sii' if mk == '上市' else 'badge-otc'}'>{mk}</span>"

    def table(k):
        body = ""
        for r in (x for x in rows if x["k"] == k):
            r["next"] = nx[0]
            prog = "".join(f"<td class='c' title='{n}/{need}' data-v='{need - n}'><span class='dp-box{' dp-near' if need - n == k and name in r['why'] else ''}'>"
                           + "<i class='on'></i>" * min(n, need) + "<i></i>" * max(need - n, 0) + "</span></td>"
                           for name, n, need, _ in r["hits"])
            rec = "　".join(f"{_md(d)}：第 {'、'.join(map(str, c))} 款" for d, c in reversed(r["rec"]))
            close = "—" if r["close"] is None else f"{r['close']:g}"
            far = min([abs(p / r["close"] - 1) * 100 if p else 0 for key, (_, p) in r["cond"].items()
                       if key == 1 or not r["only1"]], default=99) if r["close"] else 99
            cum = "" if r["close"] is None else f"，最近 5 日累積 {r['cum']:+.1f}%"
            body += (f"<tr class='dp-row' onclick=\"var n=this.nextElementSibling;n.hidden=!n.hidden\"><td>{badge(r['mk'])}</td>"
                     f"<td><b style='color:#4fc3f7'>{r['code']}</b></td><td>{names.get(r['code'], '')}"
                     f"{' <span class=dp-in>處置中</span>' if r['code'] in in_pun else ''}</td><td class='r'>{close}</td>"
                     f"<td class='dp-cond' data-v='{far:.2f}'>{_cond_html(r)}</td><td data-v='{nx[k]}{r['nth']}'>{_md(nx[k])}<br><span class='dp-n'>{'第1次' if r['nth'] == 1 else '第2次以上'}・{'7天' if r['len'] == 7 else '5天起'}</span></td>{prog}</tr>"
                     f"<tr hidden><td colspan='10' class='dp-rec'>會以「{'、'.join(r['why'])}」處置{cum}<br>近 30 個交易日注意紀錄：{rec}</td></tr>")
        if not body:
            return "<div class='dp-n' style='padding:.5rem 0'>目前沒有</div>"
        return (f"<div style='overflow-x:auto'><table class='dp-tbl'><thead><tr><th>市場</th><th>代碼</th><th>名稱</th><th class='r'>收盤</th>"
                f"<th title='依離收盤價最近的觸發價排序'>{_md(nx[0])} 再被公布注意的條件（估算）</th><th>最快處置日</th>"
                "<th class='c' title='連續 3 個交易日依第 1 款公布注意'>連3日①</th><th class='c' title='連續 5 個交易日依第 1～8 款公布注意'>連5日</th>"
                "<th class='c' title='最近 10 個交易日有 6 日依第 1～8 款公布注意'>10日內</th>"
                f"<th class='c' title='最近 30 個交易日有 12 日依第 1～8 款公布注意'>30日內</th></tr></thead><tbody>{body}</tbody></table></div>")

    body = ""
    for p in cur:
        left = sum(1 for d in nx if p["start"] <= d <= p["end"])
        out = _next_days(p["end"], 1)[0]
        st = (f"<b class='dp-dn'>{_md(nx[0])} 出關</b>" if not left else
              f"<b class='dp-hot'>{_md(p['start'])} 開始</b>" if p["start"] > base else f"剩 {left} 天")
        mn = _MIN.get(p["min"], p["min"])
        amt = _amt5(px, [d for d in days if d <= p["ann"]][-5:], p["code"])
        red = " style='color:#ff6b6b'" if amt < 5 else ""
        nth = p["nth"]
        if nth in ("第二次處置", "再次處置"):   # 官方只分第一次／第二次：自己數公布日含當天 30 個營業日內被處置幾次
            w = [d for d in days if d < p["ann"]][-29:]
            n = 1 + len({q["ann"] for q in cache["pun"] if q["code"] == p["code"] and w and w[0] <= q["ann"] < p["ann"]
                         and q["nth"] != "人工管制撮合"})
            nth = f"第{'一二三四五六七八九十'[min(max(n, 2), 10) - 1]}次處置"
        body += (f"<tr><td>{badge(p['mk'])}</td><td><b style='color:#4fc3f7'>{p['code']}</b></td><td>{p['name']}</td>"
                 f"<td class='r' data-v='{amt:.2f}'{red}>{amt:,.2f} 億</td>"
                 f"<td class='r'>{mn} 分</td><td data-v='{p['start']}'>{_md(p['start'])}</td><td data-v='{p['end']}'>{_md(p['end'])}</td>"
                 f"<td data-v='{out}'>{_md(out)}</td><td data-v='{left}'>{st}</td>"
                 f"<td>{p['why']}｜{nth}</td></tr>")
    n1, n2 = (sum(1 for r in rows if r["k"] == k) for k in (1, 2))
    return f"""<div class="dp-n">注意公告截至 {_md(base)}，預測適用 {_md(nx[0])} 交易日</div>
<div class="dp-s dp-s1"><div class="dp-h">再 1 次注意就處置（{n1} 檔）</div>{table(1)}</div>
<div class="dp-s dp-s2"><div class="dp-h">再 2 次注意就處置（{n2} 檔）</div>{table(2)}</div>
<div class="dp-s dp-s3"><div class="dp-h">目前處置中（{len(cur)} 檔）</div>
<div style="overflow-x:auto"><table class="dp-tbl dp-cur"><thead><tr><th>市場</th><th>代碼</th><th>名稱</th><th class="r" title="公布處置當天往前 5 個交易日的平均成交金額（依均價 × 張數估算）；未滿 5 億紅字">近5日均成交額</th><th class="r">撮合</th><th>開始</th><th>結束</th><th>出關日</th><th>狀態</th><th style="width:100%">處置原因</th></tr></thead><tbody>{body}</tbody></table></div></div>
"""


def self_block(cache: dict, days: list[str], px: dict, after: str) -> str:
    """days 最後一天的頁面最上面：after 收盤後自己算的「可能進入處置」，官方公告出來後標結果"""
    rows = selfcheck(cache, days, px, after)
    names = new_high._load_json(new_high.NAMES_FILE, {}) | {p["code"]: p["name"] for p in cache["pun"]}
    off = {p["code"] for p in cache["pun"] if p["ann"] == after}
    out_ok = min(cache["last"].values()) >= after   # after 當天的注意公告已出來
    start = _next_days(after, 1)[0]
    badge = lambda mk: f"<span class='badge {'badge-sii' if mk == '上市' else 'badge-otc'}'>{mk}</span>"
    body = ""
    for r in rows:
        q = r["q"]
        chg = (q[0] / q[1] - 1) * 100 if q[1] else 0
        amt = _amt5(px, (days + [after])[-5:], r["code"])
        red = " style='color:#ff6b6b'" if amt < 5 else ""
        met = "、".join("①②③④"[k - 1] for k in r["met"]) or "③～⑦ 價格達標（⑤⑦ 看分點、信用資料）"
        res = ("<b class='dp-hot'>已公布處置</b>" if r["code"] in off else "<span class='dp-n'>未處置</span>" if out_ok
               else "<span class='dp-n'>等待公告</span>")
        body += (f"<tr><td>{badge(r['mk'])}</td><td><b style='color:#4fc3f7'>{r['code']}</b></td><td>{names.get(r['code'], '')}</td>"
                 f"<td class='r'>{q[0]:g}</td><td class='r {'dp-up' if chg > 0 else 'dp-dn' if chg < 0 else ''}' data-v='{chg:.2f}'>{chg:+.2f}%</td>"
                 f"<td class='r' data-v='{amt:.2f}'{red}>{amt:,.2f} 億</td>"
                 f"<td>{'' if r['maybe'] else '<b>'}{met}{'' if r['maybe'] else '</b>'}</td><td>{'、'.join(r['why'])}</td>"
                 f"<td data-v='{start}'>{_md(start)} 起 {r['len']} 天</td><td>{res}</td></tr>")
    body = body or f"<tr><td colspan='10' class='dp-n'>{_md(after)} 收盤後，沒有股票達到處置條件</td></tr>"
    return (f"<!--SELF--><div class='dp-s dp-s0'><div class='dp-h'>{_md(after)} 收盤後自算：可能進入處置（{len(rows)} 檔）"
            f" <span class='dp-n'>本站依收盤價自行計算，不是官方公告；以 {_md(after)} 晚間證交所、櫃買中心公告為準</span></div>"
            "<div style='overflow-x:auto'><table class='dp-tbl'><thead><tr><th>市場</th><th>代碼</th><th>名稱</th><th class='r'>收盤</th>"
            f"<th class='r'>漲跌</th><th class='r' title='近 5 個交易日平均成交金額（依均價 × 張數估算）；未滿 5 億紅字'>近5日均成交額</th><th>符合</th><th>會以此處置</th><th>預計處置</th><th>官方公告</th></tr></thead><tbody>{body}</tbody></table></div></div><!--/SELF-->")


def _with_self(html: str, block: str) -> str:
    if "<!--SELF-->" in html:
        html = html[:html.index("<!--SELF-->")] + html[html.index("<!--/SELF-->") + len("<!--/SELF-->"):]
    i = html.index("</div>") + len("</div>")   # 放在「注意公告截至…」那行下面
    return html[:i] + block + html[i:]


def generate_html() -> str:
    cache = new_high._load_json(CACHE_FILE, {})
    if not cache.get("pun"):
        return "<div class='no-data'>處置股資料尚未取得</div>"
    last = min(cache["last"].values())
    allday = new_high._day_files()
    days = [d for d in allday if d <= last][-100:]
    after = next((d for d in allday if d > last), None)   # 已收盤、注意公告還沒出來的交易日
    px = {d: new_high._load_json(new_high.PRICE_DIR / f"{d}.json", {}) for d in days + [after] if d}
    html = section(cache, days, px)
    if after:
        html = _with_self(html, self_block(cache, days, px, after))
    DATA_DIR.mkdir(exist_ok=True)
    # 前一日的頁面補上「今天收盤自算＋官方結果」（只換最上面那塊，其餘保留當時的預測）
    pages = [(days[-1], html)]
    prev = DATA_DIR / f"{days[-2]}.html"
    if prev.exists():
        pages.append((days[-2], _with_self(prev.read_text(encoding="utf-8"), self_block(cache, days[:-1], px, days[-1]))))
    for d, h in pages:
        f = DATA_DIR / f"{d}.html"
        if not f.exists() or f.read_text(encoding="utf-8") != h:
            f.write_text(h, encoding="utf-8")
    saved = sorted((p.stem for p in DATA_DIR.glob("*.html")), reverse=True)
    for d in saved[KEEP_DAYS:]:
        (DATA_DIR / f"{d}.html").unlink()
    opts = "".join(f"<option value='{d}'>{d[:4]}/{d[4:6]}/{d[6:]}</option>" for d in saved[:KEEP_DAYS])
    return f"""<style>
.dp-n{{font-size:.8rem;color:var(--muted);font-weight:400}}
.dp-h{{font-weight:700;margin:1.1rem 0 .3rem}}
.dp-tbl{{width:100%;border-collapse:collapse;font-size:.88rem;font-variant-numeric:tabular-nums}}
.dp-tbl th,.dp-tbl td{{padding:.4rem .5rem;border-bottom:1px solid var(--border);text-align:left;white-space:nowrap;vertical-align:top}}
.dp-cur th,.dp-cur td{{padding-left:1.4rem}} .dp-cur th:first-child,.dp-cur td:first-child{{padding-left:.5rem}}
.dp-tbl th{{color:var(--muted);font-weight:500;cursor:pointer;user-select:none}}
.dp-tbl th[data-d="1"]::after{{content:" ▲"}} .dp-tbl th[data-d="-1"]::after{{content:" ▼"}}
.dp-s{{border-radius:.5rem;padding:.2rem .8rem .6rem;margin-top:.9rem;border:1px solid var(--border)}}
.dp-s0{{background:rgba(171,71,188,.10);border-color:rgba(171,71,188,.45)}}
.dp-s1{{background:rgba(255,107,107,.08);border-color:rgba(255,107,107,.35)}}
.dp-s2{{background:rgba(255,213,79,.07);border-color:rgba(255,213,79,.3)}}
.dp-s3{{background:rgba(79,195,247,.06);border-color:rgba(79,195,247,.28)}}
.dp-tbl .r{{text-align:right}} .dp-tbl .c{{text-align:center}}
.dp-row{{cursor:pointer}} .dp-row:hover td{{background:rgba(255,255,255,.04)}}
.dp-tbl td.dp-rec{{white-space:normal;color:var(--muted);line-height:1.7}}
.dp-tbl td.dp-cond{{white-space:normal;min-width:30rem;max-width:44rem;line-height:1.55}}
.dp-c{{margin:.1rem 0 .3rem}} .dp-off{{color:var(--muted);opacity:.7}}
.dp-box{{display:inline-flex;gap:2px}} .dp-box i{{width:9px;height:9px;border:1px solid #5c6b80;border-radius:2px}}
.dp-box i.on{{background:#4fc3f7;border-color:#4fc3f7}} .dp-box.dp-near i.on{{background:#ffd54f;border-color:#ffd54f}}
.dp-up,.dp-hot{{color:#ff6b6b}} .dp-dn{{color:#4caf50}} .dp-near{{color:#ffd54f;font-weight:700}}
.dp-in{{font-size:.75rem;color:#ffd54f;border:1px solid #ffd54f;border-radius:.25rem;padding:0 .25rem}}
</style>
<div class="nh-bar" style="display:flex;align-items:center;gap:.8rem;margin-bottom:.3rem"><b>處置股</b>
  <select id="dpDate" style="background:var(--surface);color:var(--text);border:1px solid var(--border);border-radius:.35rem;padding:.2rem .5rem">{opts}</select>
  <span class="dp-n">日期＝注意公告日，預測的是下一個交易日</span></div>
<div id="dpBody">{html}</div>
<div class="dp-n" style="margin-top:1rem;line-height:1.8">
<b>12/18 起上市新制：</b>第 1 款改為 6 日累積漲跌幅超過 35%、且與全體及同類股平均差 30% 以上，刪除「25% 加 50 元價差」那一項（上櫃尚未公告，維持原標準）。<br><b>怎麼會被處置：</b>連續 3 個交易日依第 1 款公布注意；或依第 1～8 款，連續 5 日、10 日內 6 日、30 日內 12 日。處置公布後重新計次。處置 5 個交易日、約每 2 分鐘撮合一次；計算期間曾因當沖過高（第 13 款）被公布注意，則為 7 日。近 30 個交易日內第 2 次以上處置，每筆委託都要先收足款券；第 1 次只限單筆 10 張或累計 30 張以上。<br>
<b>條件代號：</b>① 6 日累積漲跌幅過大；② 30／60／90 日漲跌幅過大；③～⑤、⑦ 6 日累積漲跌幅偏大，且爆量、週轉率高、券商集中或券資比放大；⑥ 本益比、淨值比過高且週轉率高。方塊是已累計／需要的天數，黃色是最快會處置的那一條。點個股可看近 30 個交易日的注意紀錄。<br>
<b>限制：</b>觸發價是依現行條文自行估算，假設大盤與類股當天平盤，不是交易所預告；大盤當天大漲或大跌，門檻會跟著移動。上櫃的全體平均算法未公開，誤差比上市大。⑤⑦ 與 ⑥ 的券商、投資人條件要看當天分點與信用交易資料，只列門檻、無法判斷會不會達到。以證交所、櫃買中心公告為準。
</div>
<script>
(function(){{
  // 點表頭排序；明細列（hidden）跟著上一列走
  document.addEventListener('click', function(e){{
    var th = e.target.closest('.dp-tbl th');
    if (!th) return;
    var tb = th.closest('table').tBodies[0], i = Array.prototype.indexOf.call(th.parentNode.children, th);
    var d = th.dataset.d === '1' ? -1 : 1;
    th.parentNode.querySelectorAll('th').forEach(function(x){{ delete x.dataset.d; }});
    th.dataset.d = d;
    var g = [];
    Array.prototype.forEach.call(tb.rows, function(tr){{ if (tr.hidden && g.length) g[g.length-1].push(tr); else g.push([tr]); }});
    var key = function(tr){{ var c = tr.cells[i]; if (!c) return ''; var v = c.dataset.v !== undefined ? c.dataset.v : c.textContent.trim();
      var t = String(v).replace(/[,+%]/g, ''); return t !== '' && isFinite(t) ? +t : v; }};
    g.sort(function(a, b){{ var x = key(a[0]), y = key(b[0]);
      return (typeof x === 'number' && typeof y === 'number' ? x - y : String(x).localeCompare(String(y), 'zh-Hant')) * d; }});
    g.forEach(function(rs){{ rs.forEach(function(tr){{ tb.appendChild(tr); }}); }});
  }});
  var box = document.getElementById('dpBody'), now = box.innerHTML;
  document.getElementById('dpDate').addEventListener('change', function(){{
    if (this.selectedIndex === 0) {{ box.innerHTML = now; return; }}
    box.innerHTML = '<div class="dp-n">載入中…</div>';
    fetch('disposal_data/' + this.value + '.html').then(function(r){{ if (!r.ok) throw 0; return r.text(); }})
      .then(function(t){{ box.innerHTML = t; }})
      .catch(function(){{ box.innerHTML = '<div class="dp-n">載入失敗，此日期沒有資料</div>'; }});
  }});
}})();
</script>"""
