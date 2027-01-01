"""公開資訊觀測站重大訊息：一次取得某一天全部公告（含款別與說明全文），供現增與法說會共用。"""
import re
import time
import unicodedata
from html.parser import HTMLParser

MOPS_URL   = "https://mopsov.twse.com.tw/mops/web/ajax_t05st02"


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


_day_mem: dict = {}   # 同次執行共用，同一天只抓一次


def clear() -> None:
    _day_mem.clear()


def fetch_day(session, day) -> list:
    """抓某一天全部重大訊息；回應不是正常頁面就丟例外，不可當成「沒有公告」。"""
    key = f"{day:%Y%m%d}"
    if key in _day_mem:
        return _day_mem[key]
    r = session.post(MOPS_URL, timeout=30, data={
        "encodeURIComponent": 1, "step": 1, "step00": 0, "firstin": 1, "off": 1, "TYPEK": "all",
        "year": day.year - 1911, "month": f"{day.month:02d}", "day": f"{day.day:02d}"})
    r.raise_for_status()
    r.encoding = "utf-8"
    p = _FormParser()
    p.feed(r.text)
    if not p.rows and "查無" not in r.text and "無符合" not in r.text:
        raise RuntimeError("MOPS 回應異常：" + re.sub(r"<[^>]+>|\s+", " ", r.text)[:80])
    _day_mem[key] = [normalize(r) for r in p.rows]
    time.sleep(1)
    return _day_mem[key]


def normalize(row: dict) -> dict:
    n = lambda k: unicodedata.normalize("NFKC", row.get(k, "")).replace("\r", "")
    return {"code": n("1").strip(), "name": n("0").strip(), "date": n("2"), "time": n("3").zfill(6),
            "title": re.sub(r"\s+", "", n("4")), "clause": n("6").strip(), "text": n("8").strip(),
            "market": {"sii": "上市", "otc": "上櫃"}.get(row["typek"])}
