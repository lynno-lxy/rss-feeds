#!/usr/bin/env python3
"""推送前先把云端已有的 items.json 合并回本地（按 guid 取并集）。

背景：云端 GitHub Actions 会独立增量更新 items.json；本地 WorkBuddy 定时任务
若直接用旧的本地库全量推送，会覆盖掉云端新抓到的条目。此脚本在 build 之前
运行，把两边合并，避免回退丢条目。拉取失败时跳过合并，不影响后续 build/push。
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path("/Users/lynn/WorkBuddy/2026-12-18-16-54-12/rss-feed-repo")
LOCAL = ROOT / "data/items.json"
TOKEN_FILE = os.path.expanduser("~/Documents/token.md")
PAT = r"(github_pat_[A-Za-z0-9_]+|ghp_[A-Za-z0-9]+)"

token = ""
if os.path.isfile(TOKEN_FILE):
    m = re.search(PAT, Path(TOKEN_FILE).read_text(encoding="utf-8", errors="replace"))
    if m:
        token = m.group(1)
if not token:
    m = re.search(PAT, subprocess.run(["pbpaste"], capture_output=True, text=True).stdout)
    token = m.group(1) if m else ""

if len(token) < 30:
    print("未找到有效 token，跳过远端合并", file=sys.stderr)
    sys.exit(0)


def fetch_remote():
    cmd = ["curl", "-s", "--max-time", "60",
           "-H", "Authorization: Bearer " + token,
           "-H", "Accept: application/vnd.github.raw",
           "https://api.github.com/repos/lynno-lxy/rss-feeds/contents/data/items.json?ref=main"]
    out = subprocess.run(cmd, capture_output=True)
    return json.loads(out.stdout.decode("utf-8", "replace"))


try:
    remote = fetch_remote()
    if not isinstance(remote, list):
        raise ValueError("远端 items.json 格式异常")
    local = json.loads(LOCAL.read_text(encoding="utf-8")) if LOCAL.exists() else []

    merged = {}
    for it in remote + local:  # local 在后，正文以本地（更新抓取）优先
        g = it.get("guid")
        if not g:
            continue
        if g not in merged:
            merged[g] = dict(it)
        else:
            cur = merged[g]
            if len(it.get("description", "")) > len(cur.get("description", "")):
                cur["description"] = it["description"]
            if it.get("first_seen", "") < cur.get("first_seen", ""):
                cur["first_seen"] = it["first_seen"]

    items = sorted(merged.values(), key=lambda x: x.get("published", ""), reverse=True)
    LOCAL.write_text(json.dumps(items, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("已合并远端 %d 条 + 本地 %d 条 -> %d 条（build 前）" %
          (len(remote), len(local), len(items)))
except Exception as e:
    print("合并远端失败（跳过，继续 build）: %s" % e, file=sys.stderr)
