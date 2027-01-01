"""事件頁的法說會與除權息：用重大訊息款別加固定欄位判斷，不靠標題關鍵字。

法說會＝第 12 款「召開法人說明會之日期」，座談會、投資論壇、海外投資人會議也屬這款，一併收錄。
除權息＝第 14 款「除權(息)交易日」；還沒訂交易日的股利公告不收。代子公司公告的都不收。
"""
import re
from datetime import datetime, timedelta

from mops import fetch_day

DAYS = 7   # 每次重抓最近幾天，補上前幾輪漏掉的


def _roc(y, m, d) -> str:
    return f"{int(y)}/{int(m):02d}/{int(d):02d}"


def parse(ann: dict):
    """公告 → 事件；不是本公司法說會、除權息，或沒有日期就回 None。"""
    title = ann["title"]
    if ann["clause"] not in ("12", "14") or not ann["market"] or re.search(r"代(重要)?[子孫]公司", title):
        return None
    if ann["clause"] == "12":
        kind, field = "法說", r"召開法人說明會之日期"
    else:
        m = re.search(r"除權、息類別[^:\n]*:[\s「]*(除權息|除權|除息)([、,]除[權息])?", ann["text"])
        kind, field = ("除權息" if m and m[2] else m[1] if m else "除息"), r"除權\(息\)交易日"
    m = re.search(field + r"[^:\n]*:\s*([^\n]*)", ann["text"])
    days = [_roc(*d) for d in re.findall(r"(\d{3})[/年.](\d{1,2})[/月.](\d{1,2})", m[1])] if m else []
    if not days:
        return None
    d, t = ann["date"], ann["time"]
    when = f"{d[4:6]}/{d[6:]} {t[:2]}:{t[2:4]}"
    return {"類型": kind, "代號": ann["code"], "名稱": ann["name"],
            "預定日": days[0], "結束日": days[-1] if days[-1] > days[0] else "", "主旨": title,
            "申請日": _roc(int(d[:4]) - 1911, d[4:6], d[6:]),
            "公告時間": when, "_ann_yyyymmdd": d,
            "原文": f"【{when} 公告】{title}\n\n{ann['text']}"}


def _key(e: dict) -> tuple:
    return e["代號"], e["類型"] == "法說", e["預定日"]


def _drop_postponed(out: dict, ann: dict, keep) -> None:
    """除權息延後、取消或更正日期：拿掉該公司還沒到的原交易日；有兩個以上就無法判斷，不動。"""
    d = ann["date"]
    today = _roc(int(d[:4]) - 1911, d[4:6], d[6:])
    old = [k for k in out if k[0] == ann["code"] and not k[1] and k[2] >= today]
    if keep not in old and len(old) == 1:
        del out[old[0]]


def apply(events: list, anns: list) -> list:
    """把公告依時間套進清單：同公司同日期只留最早公告；取消或改期就拿掉原場次。"""
    out = {_key(e): e for e in events}
    for ann in sorted(anns, key=lambda a: a["date"] + a["time"]):
        ev, title = parse(ann), ann["title"]
        if (ann["clause"] == "14" and re.search("延後|延期|取消|變更|更正", title)
                and not re.search(r"代(重要)?[子孫]公司", title)):
            _drop_postponed(out, ann, ev and _key(ev))
        if not ev:
            continue
        key = _key(ev)
        if re.search("取消|停辦", title):
            out.pop(key, None)
            continue
        if key[1] and re.search("延期至|改期|(更正|變更|更改)(召開|舉辦)?日期", title):
            year = ev["預定日"][:3]
            for mo, dy in re.findall(r"(\d{1,2})[/月](\d{1,2})日?", title + ann["text"]):
                if (old := (ev["代號"], True, _roc(year, mo, dy))) != key:
                    out.pop(old, None)
        if key in out:      # 保留最早的宣布日，補上主旨與結束日
            old = out[key]
            old.update({k: ev[k] for k in ("主旨", "結束日") if not old.get(k)})
            if ev["原文"] not in old.get("原文", ""):      # 更正或同日另一則，接在後面
                old["原文"] = "\n\n\n".join(filter(None, [old.get("原文"), ev["原文"]]))
        else:
            out[key] = ev
    return list(out.values())


def update(session, events: list, now: datetime) -> list:
    anns = []
    for i in range(DAYS):
        day = now - timedelta(days=i)
        try:
            anns += fetch_day(session, day)
        except Exception as e:
            print(f"  ⚠️ 事件：{day:%Y-%m-%d} 抓取失敗，下一輪再補：{e}")
    return apply(events, anns)
