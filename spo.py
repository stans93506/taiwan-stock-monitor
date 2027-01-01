"""現增頁：用公開資訊觀測站重大訊息的「符合條款」與固定欄位找出現金增資。

判斷依據（不靠標題寫法）：
  決議   第 11 款，且「增資資金來源」填現金增資
  基準日 第 11 款，且「現金增資認股基準日」有日期
  定價   海外存託憑證公告發行條件
  收足   收足股款公告（內文有預定上市日）
  撤銷   向金管會撤銷／廢止本次現增
  延長   申請延長募集期間（不改變進度，只加註）
  暫緩   暫緩或延後原定日程，原基準日先不算數，直到公告新的基準日
spo_anns.json 只存公告；案件進度每次由公告重新推算。
"""
import html
import json
import os
import re
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser

CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "spo_anns.json")
MOPS_URL   = "https://mopsov.twse.com.tw/mops/web/ajax_t05st02"
KEEP_DAYS  = 400   # 公告保留天數（決議到上市可能超過半年）
NEW_DAYS   = 30    # 「新決議」列出最近幾天
DONE_DAYS  = 30    # 上市或撤銷後再保留幾天
QUIET_DAYS = 180   # 超過幾天沒有新公告就先不列；之後有新公告會自動回來
OVERLAP    = 3     # 每次重抓最近幾天，補上前幾輪漏掉的

FIX_RE   = re.compile("更正|補充|補正|修正|修訂|調整|變更")
# 代子公司公告、對子公司增資、認購別家現增，都不是本公司現增
OTHER_RE = re.compile(r"[子孫]公司|代(?![收理表])[^,。]{1,60}?(公告|董事會|決議)|參與(?!發行)|私募")


# ── 抓取 ─────────────────────────────────────────────────────────────
class _FormParser(HTMLParser):
    """每則公告是一個 form，h?0~h?8 依序為名稱、代號、日期、時間、主旨、序號、款別、事實日、說明。"""
    def __init__(self):
        super().__init__()
        self.rows, self._cur = [], None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self._cur = {}
        elif tag == "input" and self._cur is not None:
            if re.fullmatch(r"h\d+", a.get("name") or ""):
                self._cur[a["name"][-1]] = a.get("value") or ""
            m = re.search(r'TYPEK\.value="(\w+)"', a.get("onclick") or "")
            if m and self._cur:
                self._cur["typek"] = m[1]
                self.rows.append(self._cur)
                self._cur = None


def fetch_day(session, day) -> list:
    """抓某一天全部重大訊息；回應不是正常頁面就丟例外，不可當成「沒有公告」。"""
    r = session.post(MOPS_URL, timeout=30, data={
        "encodeURIComponent": 1, "step": 1, "step00": 0, "firstin": 1, "off": 1, "TYPEK": "all",
        "year": day.year - 1911, "month": f"{day.month:02d}", "day": f"{day.day:02d}"})
    r.raise_for_status()
    r.encoding = "utf-8"
    p = _FormParser()
    p.feed(r.text)
    if not p.rows and "查無" not in r.text and "無符合" not in r.text:
        raise RuntimeError("MOPS 回應異常：" + re.sub(r"<[^>]+>|\s+", " ", r.text)[:80])
    return p.rows


# ── 判斷 ─────────────────────────────────────────────────────────────
def _items(text: str) -> dict:
    """{項次: 內容}；折行併回同一行。"""
    found = re.findall(r"(?ms)^\s*(\d{1,2})\s*[.、](?!\d)(.*?)(?=^\s*\d{1,2}\s*[.、](?!\d)|\Z)", text)
    return {k: re.sub(r"\s+", "", v).split(":", 1)[-1] for k, v in found}


def classify(ann: dict):
    """回傳 決議／基準日／定價／收足／撤銷／延長／暫緩，或 None（不是本公司現增）。"""
    title, text = ann["title"], ann["text"]
    if OTHER_RE.search(title):
        return None
    if ann["clause"] == "11":
        m = re.search(r"增資資金來源[^:\n]*:\s*([^\n]*)", text)
        if m and "私募" not in m[1] \
                and not re.search("公司債|盈餘|公積|認股權|限制員工|股份交換|合併", m[1] + title) \
                and re.search("現金|現增", m[1] + title):
            return "決議"
        if re.search(r"現金增資認股基準日\s*:\s*\d", text):
            return "基準日"
    if not re.search("現金增資|現增", title):
        return None
    if "存託憑證" in title and "發行條件" in title:
        return "定價"
    if "收足" in title or re.search("催繳.*屆滿", title):   # 有些公司只公告催繳期滿
        return "收足"
    if re.search("撤銷|撤回|廢止|終止", title) and "轉換價格" not in title:
        return "撤銷"
    if re.search("(延長|展延).*募集", title):
        return "延長"
    if re.search("暫緩|延後原定", title):
        return "暫緩"
    return None


def _normalize(row: dict) -> dict:
    n = lambda k: unicodedata.normalize("NFKC", row.get(k, "")).replace("\r", "")
    return {"code": n("1").strip(), "name": n("0").strip(), "date": n("2"), "time": n("3").zfill(6),
            "title": re.sub(r"\s+", "", n("4")), "clause": n("6").strip(), "text": n("8").strip(),
            "market": {"sii": "上市", "otc": "上櫃"}.get(row["typek"])}


def pick(rows: list) -> list:
    """從一天的重大訊息挑出上市櫃公司的現增公告。"""
    out = []
    for row in rows:
        ann = _normalize(row)
        stage = classify(ann) if ann["market"] else None
        if stage:
            out.append({**ann, "stage": stage})
    return out


# ── 欄位解析 ─────────────────────────────────────────────────────────
def parse_shares(s: str):
    """回傳 (股數, 是否為上限或區間)；讀不出來回 (None, False)。"""
    vals = []
    for num, unit in re.findall(r"(\d[\d,]*(?:\.\d+)?)([億萬仟千]*)股", s):
        v = float(num.replace(",", ""))
        for u in unit:
            v *= {"億": 10**8, "萬": 10**4}.get(u, 1000)
        vals.append(int(v))
    vals = [v for v in vals if v >= 10000]   # 去掉「每股」「一股」之類
    if not vals:
        return None, False
    return max(vals), bool(re.search("上限|不超過|限額|額度|暫定|暫訂|至|~", s))


def parse_price(s: str) -> str:
    """取「每股…N元」的價格；沒寫就回空字串。"""
    s = re.sub(r"面額[^,。;]*?元", "", s)
    rng = re.search(r"(\d+(?:\.\d+)?)元?(?:~|至|-)(?:新[台臺]幣)?(\d+(?:\.\d+)?)元", s)
    one = re.search(r"(?<![\d,.])(\d{1,4}(?:\.\d+)?)元", s)
    val = f"{rng[1]}~{rng[2]}" if rng else one[1] if one else ""
    return ("暫定 " if val and re.search("暫[定訂]", s) else "") + val


def _roc(y, m, d) -> str:
    return f"{int(y)}/{int(m):02d}/{int(d):02d}"


def _find_date(pattern: str, text: str) -> str:
    m = re.search(pattern + r"[^\d。]{0,22}(\d{3})[年/](\d{1,2})[月/](\d{1,2})", re.sub(r"\s+", "", text))
    return _roc(*m.groups()[-3:]) if m else ""


def _ann_date(a: dict) -> str:
    return _roc(int(a["date"][:4]) - 1911, a["date"][4:6], a["date"][6:8])


# ── 公告 → 案件 ──────────────────────────────────────────────────────
def build_cases(anns: list, payout: dict = None) -> list:
    cases = []
    for a in sorted(anns, key=lambda x: (x["date"], x["time"])):
        adr = "存託憑證" in a["title"]
        mine = [c for c in cases if c["code"] == a["code"]]
        active = [c for c in mine if not c["收足日"] and not c["撤銷日"]]
        it, stage, day = _items(a["text"]), a["stage"], _ann_date(a)

        if stage == "決議":
            decided = _find_date("董事會決議日期", a["text"][:60]) or day
            same = [c for c in active if c["adr"] == adr]
            # 更正、補充或同一個決議日，視為同一案
            case = next((c for c in reversed(same) if FIX_RE.search(a["title"]) or decided == c["決議日"]), None)
            if case is None:
                for c in same:               # 還沒進行就重新決議 → 舊案不再追蹤
                    if not c["基準日"]:
                        c["取代"] = True
                case = _new_case(a, adr, decided)
                cases.append(case)
            case["用途"] = it.get("14", "") or case["用途"]
            shares, cap = parse_shares(it.get("4", ""))
            price = parse_price(it.get("8", ""))
        elif stage == "基準日":
            m = re.search(r"董事會決議\(追補\)發行日期\s*:([^\n]*)", a["text"])
            decided = [_roc(*d) for d in re.findall(r"(\d{3})/(\d{1,2})/(\d{1,2})", m[1])] if m else []
            dom = [c for c in active if not c["adr"]]
            case = next((c for c in reversed(dom) if c["決議日"] in decided), None) or (dom[-1] if dom else None)
            if case is None:                 # 決議早於資料起點，用公告裡寫的決議日建案
                case = _new_case(a, adr, decided[0] if decided else "")
                case["首次"] = None
                cases.append(case)
            case["基準日"] = _find_date("現金增資認股基準日:", a["text"]) or case["基準日"]
            case["過戶日"] = _find_date("最後過戶日:", a["text"]) or case["過戶日"]
            case["暫緩"] = False
            case["用途"] = case["用途"] or it.get("15", "")
            shares, cap = parse_shares(it.get("5", ""))[0], False
            price = parse_price(it.get("9", ""))
        else:
            pool = [c for c in active if c["adr"] == adr]
            if not pool:
                continue
            case, shares, cap = pool[-1], None, False
            price = parse_price(re.sub(r"\s+", "", a["text"])) if stage == "定價" else ""
            if stage == "撤銷":
                case["撤銷日"] = day
            elif stage == "暫緩":
                case["暫緩"] = True
            elif stage != "延長":
                case["收足日"] = day
                case["上市日"] = _find_date("(?:上市|上櫃|掛牌)(?:買賣)?(?:開始)?(?:買賣)?日?", a["text"]) \
                    if stage == "收足" else ""
        if shares:
            case["股數"], case["上限"] = shares, cap
        case["價格"] = price or case["價格"]
        case["公告"][stage] = a              # 每階段留最新一則
        case["最新"] = a["date"]

    for c in cases:
        p = (payout or {}).get(c["code"], "")
        if p and not c["上市日"] and c["基準日"] and p > c["基準日"]:
            c["上市日"] = p
    return cases


def _new_case(a: dict, adr: bool, decided: str) -> dict:
    return {"code": a["code"], "name": a["name"], "market": a["market"], "adr": adr, "決議日": decided,
            "首次": a["date"] + a["time"], "股數": None, "上限": False, "價格": "", "用途": "",
            "過戶日": "", "基準日": "", "收足日": "", "上市日": "", "撤銷日": "", "取代": False, "暫緩": False, "公告": {}}


def status(c: dict, today: str) -> str:
    if c["撤銷日"]:
        return f"已撤銷 {c['撤銷日']}"
    if c["上市日"] and c["上市日"] <= today:
        return f"已上市 {c['上市日']}"
    if c["收足日"]:
        return f"{'已定價' if c['adr'] else '已收足股款'} {c['收足日']}"
    if c["暫緩"]:
        return "作業暫緩<br><small>待公告新日程</small>"
    ext = "<br><small>已申請延長募集</small>" if "延長" in c["公告"] else ""
    return ("已訂基準日" if c["基準日"] else "董事會決議") + ext


# ── 更新 ─────────────────────────────────────────────────────────────
def load() -> dict:
    with open(CACHE_FILE, encoding="utf-8") as f:
        return json.load(f)


def save(data: dict) -> None:
    with open(CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)


def now_tw() -> datetime:
    return datetime.now(timezone(timedelta(hours=8))).replace(tzinfo=None)


def merge(data: dict, new: list) -> int:
    key = lambda a: (a["code"], a["date"], a["time"], a["title"])
    have = {key(a) for a in data["anns"]}
    added = [a for a in {key(a): a for a in new}.values() if key(a) not in have]
    data["anns"] = sorted(data["anns"] + added, key=lambda a: (a["date"], a["time"], a["code"]))
    return len(added)


def update(session, payout: dict) -> dict:
    """從上次抓到的日期往後補到今天。某天失敗就停在那天，下一輪再補，不會留缺口。"""
    data, now = load(), now_tw()
    last = datetime.strptime(data["through"][:10], "%Y-%m-%d")
    day, today = last - timedelta(days=OVERLAP - 1), now.replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        while day <= today:
            for a_try in range(3):
                try:
                    rows = fetch_day(session, day)
                    break
                except Exception:
                    if a_try == 2:
                        raise
                    time.sleep(5)
            n = merge(data, pick(rows))
            if n:
                print(f"  [現增] {day:%Y-%m-%d} 新增 {n} 則公告")
            if day >= last:
                data["through"] = f"{day:%Y-%m-%d} " + (f"{now:%H:%M}" if day == today else "23:59")
            day += timedelta(days=1)
            time.sleep(1)
    except Exception as e:
        print(f"  ⚠️ 現增：{day:%Y-%m-%d} 抓取失敗，沿用舊資料，下一輪再補：{e}")
    cutoff = f"{now - timedelta(days=KEEP_DAYS):%Y%m%d}"
    data["anns"] = [a for a in data["anns"] if a["date"] >= cutoff]
    data["payout"].update(payout)
    save(data)
    return data


# ── 頁面 ─────────────────────────────────────────────────────────────
def split_cases(data: dict, now: datetime):
    """回傳 (最近 NEW_DAYS 天的新決議, 其餘進行中案件)。"""
    roc = lambda d: _roc(d.year - 1911, d.month, d.day)
    done_cut, new_cut = roc(now - timedelta(days=DONE_DAYS)), f"{now - timedelta(days=NEW_DAYS):%Y%m%d}"
    quiet_cut = f"{now - timedelta(days=QUIET_DAYS):%Y%m%d}"
    new, rest = [], []
    for c in build_cases(data["anns"], data["payout"]):
        end = c["撤銷日"] or c["上市日"] or c["收足日"]
        if c["取代"] or c["最新"] < quiet_cut or (end and end < done_cut):
            continue
        (new if c["首次"] and c["首次"][:8] >= new_cut else rest).append(c)
    new.sort(key=lambda c: c["首次"], reverse=True)
    rest.sort(key=lambda c: c["決議日"], reverse=True)
    return new, rest


def _row(c: dict, key: str, now: datetime) -> str:
    e = html.escape
    today = _roc(now.year - 1911, now.month, now.day)
    badge = "badge-sii" if c["market"] == "上市" else "badge-otc"
    tag = ' <span class="spo-tag">存託憑證</span>' if c["adr"] else ""
    when = c["決議日"] or "-"
    if c["首次"]:
        d = c["首次"]
        when = f"{_roc(int(d[:4]) - 1911, d[4:6], d[6:8])} <small>{d[8:10]}:{d[10:12]}</small>"
        if d[:8] == f"{now:%Y%m%d}":
            when += ' <span class="spo-tag spo-today">今天</span>'
    lots = f"{c['股數'] // 1000:,}" + ("<small>（上限）</small>" if c["上限"] else "") if c["股數"] else "-"
    use = c["用途"]
    use_s = use[:28] + ("…" if len(use) > 28 else "")
    return (f'<tr style="cursor:pointer" data-key="{key}" data-name="{e(c["code"] + " " + c["name"])}">'
            f'<td><span class="badge {badge}">{c["market"]}</span></td>'
            f"<td><b style='color:#4fc3f7'>{e(c['code'])}</b></td><td>{e(c['name'])}{tag}</td>"
            f'<td data-order="{c["首次"] or when}">{when}</td>'
            f'<td data-order="{c["股數"] or 0}">{lots}</td><td>{e(c["價格"]) or "-"}</td>'
            f"<td>{status(c, today)}</td><td>{'-' if c['暫緩'] else c['過戶日'] or '-'}</td>"
            f"<td>{'-' if c['暫緩'] else c['基準日'] or '-'}</td><td>{c['上市日'] or '-'}</td>"
            f'<td title="{e(use)}">{e(use_s) or "-"}</td></tr>')


def render(data: dict, now: datetime = None):
    """回傳 (新決議筆數, 進行中筆數, 分頁 HTML)。"""
    now = now or now_tw()
    new, rest = split_cases(data, now)
    texts, out = {}, []
    for tid, title, rows in (("spoNewTable", f"最近 {NEW_DAYS} 天新決議", new),
                             ("spoTable", "進度追蹤（較早決議、尚未完成）", rest)):
        body = []
        for i, c in enumerate(rows):
            key = f"{tid}{i}"
            texts[key] = [[f"{s} {_ann_date(a)}", a["title"] + "\n\n" + a["text"]] for s, a in c["公告"].items()]
            body.append(_row(c, key, now))
        when = "公告時間" if tid == "spoNewTable" else "決議公告"
        out.append(f'<h6 class="spo-h">{title}（{len(rows)} 筆）</h6><div class="table-responsive">'
                   f'<table id="{tid}" class="table table-hover mb-0 w-100"><thead><tr>'
                   f"<th>市場</th><th>代號</th><th>名稱</th><th>{when}</th><th>張數</th><th>價格(元)</th>"
                   f"<th>目前進度</th><th>最後過戶日</th><th>認股基準日</th><th>新股上市日</th><th>資金用途</th></tr></thead>"
                   f"<tbody>{''.join(body)}</tbody></table></div>")
    js = json.dumps(texts, ensure_ascii=False).replace("</", "<\\/")
    note = (f'<div class="spo-note">資料抓到 {data["through"]}（台灣時間）。來源：公開資訊觀測站重大訊息；'
            "部分上市日取自證交所公開申購公告。只列本公司辦理的現增，不含私募與子公司。點任一列看公告原文。</div>")
    return len(new), len(rest), note + "".join(out) + f"<script>var _spoTexts = {js};</script>"
