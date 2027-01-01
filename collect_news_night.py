"""凌晨 02:00～04:00 每 5 分鐘收集一次工商、經濟標題（由 .github/workflows/news_night.yml 執行）。

工商時報約 03:00 一次發出大量早報，RSS 每個分類只留最新 15 則，半小時收一次可能漏掉。
先存在記憶體，第 26、56 分才併入最新的 news_rss/ 推送：那時半小時一次的 daily.yml 通常已推送完、
下一輪還沒開始，不會被它的 merge -X ours 蓋掉。每次都併入整晚看過的全部標題，被蓋掉也會補回。"""
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta

from collect_news_rss import TW, fetch_all, store

EVERY = 300


def git(*args):
    subprocess.run(["git", *args], check=True)


def push(items, runs):
    """在另一個暫存的工作目錄併入遠端最新內容，不動目前的目錄。"""
    home = os.getcwd()
    for _ in range(3):
        try:
            git("fetch", "origin", "main")
            tree = os.path.join(tempfile.mkdtemp(), "t")
            git("worktree", "add", "--detach", tree, "FETCH_HEAD")
            os.chdir(tree)
            print(f"併入清單，新增 {store(items, [dict(r) for r in runs])} 則", flush=True)
            git("add", "-f", "news_rss/")
            git("commit", "-m", f"凌晨收集新聞標題：{runs[-1]['time']}")
            git("push", "origin", "HEAD:main")
            return True
        except subprocess.CalledProcessError as e:
            print(f"推送失敗，重試：{e}", flush=True)
        finally:
            os.chdir(home)
        time.sleep(5)
    return False


def main(start, end, push_every=1800, offset=1560):
    time.sleep(max(0, (start - datetime.now(TW)).total_seconds()))
    seen, runs, saved = {}, [], 0
    first = int(start.timestamp())
    while (now := datetime.now(TW)) < end:
        items, failed = fetch_all()
        new = [x for x in items if x["url"] not in seen]
        seen.update((x["url"], x) for x in new)
        runs.append({"time": now.strftime("%Y-%m-%d %H:%M"), "added": len(new), "failed": failed, "night": True})
        print(f"{now:%H:%M} 這輪新看到 {len(new)} 則，失敗 {failed}", flush=True)
        nxt = now + timedelta(seconds=EVERY)
        slot = (int(nxt.timestamp()) - first - offset) // push_every + 1  # 下一輪之前會跨過第幾個推送時間
        if slot > saved:
            due = datetime.fromtimestamp(first + offset + (slot - 1) * push_every, TW)
            time.sleep(max(0, (due - datetime.now(TW)).total_seconds()))
            if push(list(seen.values()), runs):
                saved, runs = slot, []
        time.sleep(max(0, (nxt - datetime.now(TW)).total_seconds()))
    if runs and not push(list(seen.values()), runs):
        sys.exit("最後一次推送失敗")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    day = datetime.now(TW).replace(minute=0, second=0, microsecond=0)
    if day.hour >= 4:
        sys.exit(print("已過凌晨 4 點，這次不收集"))
    main(day.replace(hour=2), day.replace(hour=3, minute=57))
