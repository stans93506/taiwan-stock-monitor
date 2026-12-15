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
RULE = {
    "上市": {"k1": 32, "k1b": 25, "gap": 50, "k34": 25, "c2": ((30, 100, 85), (60, 130, 110), (90, 160, 135)),
             "c2ex": (25, 20), "turn": (10, 5), "pe": 60, "lots": 500, "mturn": 0.1, "cap": 0},
    "上櫃": {"k1": 30, "k1b": 23, "gap": 40, "k34": 27, "c2": ((30, 100, 80), (60, 140, 80), (90, 160, 80)),
             "c2ex": (27, 15), "turn": (5, 3), "pe": 65, "lots": 300, "mturn": 1, "cap": 8e7},
}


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
    a, b = (today - timedelta(days=75)), today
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
    pe = {r[0]: _num(r[5]) for r in _get("https://www.twse.com.tw/rwd/zh/afterTrading/BWIBBU_d", selectType="ALL", date=day).get("data", [])}
    pe |= {r[0]: _num(r[2]) for r in _get("https://www.tpex.org.tw/www/zh-tw/afterTrading/peQryDate", date=f(day))["tables"][0]["data"]}
    x0 = new_high._day_files()[-100:][0]
    ex = {}
    for r in _get("https://www.twse.com.tw/rwd/zh/exRight/TWT49U", startDate=x0, endDate=day).get("data", []):
        ex[f"{r[1]}_{_iso(r[0])}"] = _num(r[4])
    for r in _get("https://www.tpex.org.tw/www/zh-tw/bulletin/exDailyQ", startDate=f(x0), endDate=f(day))["tables"][0]["data"]:
        ex[f"{r[1]}_{_iso(r[0])}"] = _num(r[4])
    if len(info) < 1500 or len(pe) < 1500:
        raise ValueError(f"基本資料不完整（{len(info)} 檔、本益比 {len(pe)} 檔）")
    cache.update(base_day=day, info=info, pe=pe, ex=ex)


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
        if self._diff_ok(c, cum, self.avg6, 20):
            over_b = abs(cum) >= R["k1b"] if R["cap"] else abs(cum) > R["k1b"]
            if abs(cum) > R["k1"] or (over_b and first and abs(price - first[0]) >= R["gap"]):
                out[1] = sgn
            if abs(cum) > R["k34"]:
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
    mult, turn = defaultdict(list), defaultdict(list)
    for c, v in today:
        mk, _, _, sh = cache["info"][c]
        avg = sum(px[d][c][5] for d in days[-60:] if c in px[d]) / 60
        if avg:
            mult[mk].append(v / avg)
        if sh:
            turn[mk].append(v * 1e5 / sh)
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
    out = []
    for key in ((1,) if r["only1"] else (1, 2, 34)):
        c = r["cond"].get(key)
        if not c:
            if key == 1:
                out.append(f"① <span class='dp-n'>{_md(r['next'])} 漲跌停內達不到</span>")
            continue
        kind, p = c
        if kind == "all":
            t = "<b class='dp-hot'>任何收盤價都符合</b>"
        else:
            pct = (p / r["close"] - 1) * 100
            t = (f"<b class='{'dp-up' if kind == 'up' else 'dp-dn'}'>收盤 {'≥' if kind == 'up' else '≤'} {p:g}</b>"
                 f" <span class='dp-n'>（{pct:+.1f}%）</span>")
        if key == 34:
            t += f" <span class='dp-n'>且量 ≥ {min(r['vol']):,} 張</span>" if r.get("vol") else ""
        out.append(f"{_MARK[key]} {t}")
    return "<br>".join(out)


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
            prog = "".join(f"<td class='c{' dp-near' if need - n == k and name in r['why'] else ''}'>{n}/{need}</td>"
                           for name, n, need, _ in r["hits"])
            rec = "　".join(f"{_md(d)}：第 {'、'.join(map(str, c))} 款" for d, c in reversed(r["rec"]))
            close = "—" if r["close"] is None else f"{r['close']:g}"
            cum = "" if r["close"] is None else f"，最近 5 日累積 {r['cum']:+.1f}%"
            body += (f"<tr class='dp-row' onclick=\"var n=this.nextElementSibling;n.hidden=!n.hidden\"><td>{badge(r['mk'])}</td>"
                     f"<td><b style='color:#4fc3f7'>{r['code']}</b></td><td>{names.get(r['code'], '')}"
                     f"{' <span class=dp-in>處置中</span>' if r['code'] in in_pun else ''}</td><td class='r'>{close}</td>"
                     f"<td>{_cond_html(r)}</td><td>{_md(nx[k])}<br><span class='dp-n'>{'第1次' if r['nth'] == 1 else '第2次以上'}・{'7天' if r['len'] == 7 else '5天起'}</span></td>{prog}</tr>"
                     f"<tr hidden><td colspan='10' class='dp-rec'>會以「{'、'.join(r['why'])}」處置{cum}<br>近 30 個交易日注意紀錄：{rec}</td></tr>")
        if not body:
            return "<div class='dp-n' style='padding:.5rem 0'>目前沒有</div>"
        return (f"<div style='overflow-x:auto'><table class='dp-tbl'><thead><tr><th>市場</th><th>代碼</th><th>名稱</th><th class='r'>收盤</th>"
                f"<th>{_md(nx[0])} 再被公布注意的條件（估算）</th><th>最快處置日</th>"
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
        body += (f"<tr><td>{badge(p['mk'])}</td><td><b style='color:#4fc3f7'>{p['code']}</b></td><td>{p['name']}</td>"
                 f"<td class='r'>{mn} 分</td><td>{_md(p['start'])}</td><td>{_md(p['end'])}</td><td>{_md(out)}</td><td>{st}</td>"
                 f"<td>{p['why']}｜{p['nth']}</td></tr>")
    n1, n2 = (sum(1 for r in rows if r["k"] == k) for k in (1, 2))
    return f"""<div class="dp-n">注意公告截至 {_md(base)}，預測適用 {_md(nx[0])} 交易日</div>
<div class="dp-h">再 1 次注意就處置（{n1} 檔）</div>{table(1)}
<div class="dp-h">再 2 次注意就處置（{n2} 檔）</div>{table(2)}
<div class="dp-h">目前處置中（{len(cur)} 檔）</div>
<div style="overflow-x:auto"><table class="dp-tbl"><thead><tr><th>市場</th><th>代碼</th><th>名稱</th><th class="r">撮合</th><th>開始</th><th>結束</th><th>出關日</th><th>狀態</th><th>處置原因</th></tr></thead><tbody>{body}</tbody></table></div>
"""


def generate_html() -> str:
    cache = new_high._load_json(CACHE_FILE, {})
    if not cache.get("pun"):
        return "<div class='no-data'>處置股資料尚未取得</div>"
    last = min(cache["last"].values())
    days = [d for d in new_high._day_files() if d <= last][-100:]
    px = {d: new_high._load_json(new_high.PRICE_DIR / f"{d}.json", {}) for d in days}
    html = section(cache, days, px)
    DATA_DIR.mkdir(exist_ok=True)
    f = DATA_DIR / f"{days[-1]}.html"
    if not f.exists() or f.read_text(encoding="utf-8") != html:
        f.write_text(html, encoding="utf-8")
    saved = sorted((p.stem for p in DATA_DIR.glob("*.html")), reverse=True)
    for d in saved[KEEP_DAYS:]:
        (DATA_DIR / f"{d}.html").unlink()
    opts = "".join(f"<option value='{d}'>{d[:4]}/{d[4:6]}/{d[6:]}</option>" for d in saved[:KEEP_DAYS])
    return f"""<style>
.dp-n{{font-size:.8rem;color:var(--muted);font-weight:400}}
.dp-h{{font-weight:700;margin:1.1rem 0 .3rem}}
.dp-tbl{{width:100%;border-collapse:collapse;font-size:.88rem;font-variant-numeric:tabular-nums}}
.dp-tbl th,.dp-tbl td{{padding:.4rem .5rem;border-bottom:1px solid var(--border);text-align:left;white-space:nowrap;vertical-align:top}}
.dp-tbl th{{color:var(--muted);font-weight:500}}
.dp-tbl .r{{text-align:right}} .dp-tbl .c{{text-align:center}}
.dp-row{{cursor:pointer}} .dp-row:hover td{{background:rgba(255,255,255,.04)}}
.dp-tbl td.dp-rec{{white-space:normal;color:var(--muted);line-height:1.7}}
.dp-up,.dp-hot{{color:#ff6b6b}} .dp-dn{{color:#4caf50}} .dp-near{{color:#ffd54f;font-weight:700}}
.dp-in{{font-size:.75rem;color:#ffd54f;border:1px solid #ffd54f;border-radius:.25rem;padding:0 .25rem}}
</style>
<div class="nh-bar" style="display:flex;align-items:center;gap:.8rem;margin-bottom:.3rem"><b>處置股</b>
  <select id="dpDate" style="background:var(--surface);color:var(--text);border:1px solid var(--border);border-radius:.35rem;padding:.2rem .5rem">{opts}</select>
  <span class="dp-n">日期＝注意公告日，預測的是下一個交易日</span></div>
<div id="dpBody">{html}</div>
<div class="dp-n" style="margin-top:1rem;line-height:1.8">
<b>怎麼會被處置：</b>連續 3 個交易日依第 1 款公布注意；或依第 1～8 款，連續 5 日、10 日內 6 日、30 日內 12 日。處置公布後重新計次。處置 5 個交易日、約每 2 分鐘撮合一次；計算期間曾因當沖過高（第 13 款）被公布注意，則為 7 日。近 30 個交易日內第 2 次以上處置，每筆委託都要先收足款券；第 1 次只限單筆 10 張或累計 30 張以上。<br>
<b>條件代號：</b>① 6 日累積漲跌幅過大；② 30／60／90 日漲跌幅過大；③④ 6 日累積漲跌幅偏大且爆量或週轉率過高。只列①的股票，要第 1 款才算數。點個股可看近 30 個交易日的注意紀錄。<br>
<b>限制：</b>觸發價是依現行條文自行估算，假設大盤與類股當天平盤，不是交易所預告；大盤當天大漲或大跌，門檻會跟著移動。上櫃的全體平均算法未公開，誤差比上市大。第 5～8 款（券商集中度、本益比、券資比等）無法事先估算。以證交所、櫃買中心公告為準。
</div>
<script>
(function(){{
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
