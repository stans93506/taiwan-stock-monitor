"""收集工商時報、經濟日報 RSS 標題，依發布日期累積到 news_rss/YYYY-MM-DD.jsonl（產業研究晚報、新聞催化劑、每日重點新聞共用）。

一行一筆：兩次執行同時 commit 被 git 合併時，檔案仍讀得回來。"""
import json
import sys
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests

TW = timezone(timedelta(hours=8))
OUT = Path("news_rss")
KEEP_DAYS = 14
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"}
FEEDS = {
    "工商時報": ("https://www.ctee.com.tw/rss_web/livenews/{}", {
        "ctee": "即時", "industry": "產業", "stock": "證券", "tech": "科技",
        "world": "國際", "finance": "金融", "policy": "要聞"}),
    "經濟日報": ("https://money.udn.com/rssfeed/news/1001/{}?ch=money", {
        "5591": "產業", "5590": "證券", "5588": "國際", "5589": "兩岸",
        "5592": "理財", "5597": "商情", "10846": "要聞", "12017": "金融"}),
}


def read(path):
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def write(path, rows):
    path.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in rows), encoding="utf-8")


def parse_time(s):
    try:
        t = datetime.fromisoformat(s)
    except ValueError:
        t = parsedate_to_datetime(s)
    return t.replace(tzinfo=TW) if t.tzinfo is None else t.astimezone(TW)


def fetch_site(source):
    url, sections = FEEDS[source]
    items, failed = [], []
    for code, name in sections.items():
        try:
            r = requests.get(url.format(code), headers=UA, timeout=15)
            r.raise_for_status()
            found = ET.fromstring(r.content).findall(".//item")
            if not found:
                raise ValueError("0 則")
            for it in found:
                items.append({
                    "time": parse_time(it.findtext("pubDate").strip()).strftime("%Y-%m-%d %H:%M"),
                    "source": source, "section": name,
                    "title": " ".join(it.findtext("title").split()),
                    "url": it.findtext("link").strip().split("?")[0]})
        except Exception as e:
            failed.append(f"{source}/{name}")
            print(f"  {source}/{name} 失敗: {type(e).__name__} {str(e)[:120]}")
        time.sleep(1.6)
    return items, failed


def fetch_all():
    with ThreadPoolExecutor() as ex:
        results = list(ex.map(fetch_site, FEEDS))
    return [x for items, _ in results for x in items], [f for _, fs in results for f in fs]


def store(items, new_runs):
    """併入各日期的檔案與收集紀錄，回傳新增則數。"""
    oldest = (datetime.now(TW) - timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
    OUT.mkdir(exist_ok=True)
    by_day = {}
    for x in items:
        if x["time"][:10] >= oldest:
            by_day.setdefault(x["time"][:10], []).append(x)
    added = 0
    for day, items in by_day.items():
        path = OUT / f"{day}.jsonl"
        merged = {x["url"]: x for x in read(path)}
        for x in items:
            if x["url"] not in merged:
                merged[x["url"]] = x
                added += 1
        write(path, sorted(merged.values(), key=lambda x: (x["time"], x["url"])))
    for p in OUT.glob("????-??-??.jsonl"):
        if p.stem < oldest:
            p.unlink()
    # 每次執行記一筆，讓晚報看得出白天哪段時間沒收到
    log = OUT / "runs.jsonl"
    runs = [r for r in read(log) if r["time"][:10] >= oldest]
    if len(new_runs) == 1:
        new_runs[0]["added"] = added
    write(log, sorted(runs + new_runs, key=lambda r: r["time"]))
    return added


def main():
    now = datetime.now(TW)
    items, failed = fetch_all()
    added = store(items, [{"time": now.strftime("%Y-%m-%d %H:%M"), "added": 0, "failed": failed}])
    print(f"新增 {added} 則，失敗 {len(failed)} 個分類")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
