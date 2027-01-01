"""事件頁的法說會：用重大訊息「第 12 款」與固定欄位「召開法人說明會之日期」判斷，不靠標題關鍵字。

座談會、投資論壇、海外投資人會議也屬第 12 款，一併收錄；代子公司公告的不收。
"""
import re
from datetime import datetime, timedelta

from mops import fetch_day

DAYS = 7   # 每次重抓最近幾天，補上前幾輪漏掉的


def _roc(y, m, d) -> str:
    return f"{int(y)}/{int(m):02d}/{int(d):02d}"


def parse(ann: dict):
    """公告 → 法說會；不是本公司法說會或沒有日期就回 None。"""
    title = ann["title"]
    if ann["clause"] != "12" or not ann["market"] or re.search(r"代(重要)?[子孫]公司", title):
        return None
    m = re.search(r"召開法人說明會之日期[^:\n]*:\s*([^\n]*)", ann["text"])
    days = [_roc(*d) for d in re.findall(r"(\d{3})[/年.](\d{1,2})[/月.](\d{1,2})", m[1])] if m else []
    if not days:
        return None
    d, t = ann["date"], ann["time"]
    return {"類型": "法說", "代號": ann["code"], "名稱": ann["name"],
            "預定日": days[0], "結束日": days[-1] if days[-1] > days[0] else "", "主旨": title,
            "申請日": _roc(int(d[:4]) - 1911, d[4:6], d[6:]),
            "公告時間": f"{d[4:6]}/{d[6:]} {t[:2]}:{t[2:4]}", "_ann_yyyymmdd": d}


def apply(events: list, anns: list) -> list:
    """把公告依時間套進清單：同公司同日期只留最早公告；取消或改期就拿掉原場次。"""
    out = {(e["代號"], e["預定日"]): e for e in events}
    for ann in sorted(anns, key=lambda a: a["date"] + a["time"]):
        ev = parse(ann)
        if not ev:
            continue
        key, title = (ev["代號"], ev["預定日"]), ev["主旨"]
        if re.search("取消|停辦", title):
            out.pop(key, None)
            continue
        if re.search("延期至|改期|(更正|變更|更改)(召開|舉辦)?日期", title):
            year = ev["預定日"][:3]
            for mo, dy in re.findall(r"(\d{1,2})[/月](\d{1,2})日?", title + ann["text"]):
                if (old := (ev["代號"], _roc(year, mo, dy))) != key:
                    out.pop(old, None)
        if key in out:      # 保留最早的宣布日，補上主旨與結束日
            out[key].update({k: ev[k] for k in ("主旨", "結束日") if not out[key].get(k)})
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
            print(f"  ⚠️ 法說會：{day:%Y-%m-%d} 抓取失敗，下一輪再補：{e}")
    return apply(events, anns)
