#!/usr/bin/env python3
"""抓取配置中的 RSS / 网页，增量合并后生成静态 RSS 与 OPML。"""
from __future__ import annotations

import calendar
import hashlib
import html as html_lib
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse
from xml.sax.saxutils import escape, quoteattr

import feedparser
import requests
from bs4 import BeautifulSoup
from dateutil import parser as dateparser

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config" / "sources.json"
ITEMS_FILE = ROOT / "data" / "items.json"
FEEDS_DIR = ROOT / "docs" / "feeds"
OPML_FILE = ROOT / "docs" / "subscriptions.opml"

TIMEOUT = 20
UA = "Mozilla/5.0 (compatible; PersonalRSSBot/1.0; low-frequency daily fetch)"
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": UA})


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def normalize_url(url: str) -> str:
    p = urlparse(url)
    kept = [
        (k, v)
        for k, v in parse_qsl(p.query, keep_blank_values=True)
        if not k.lower().startswith("utm_")
        and k.lower() not in {"spm", "ref", "from", "share_token"}
    ]
    return urlunparse((p.scheme, p.netloc, p.path, p.params, urlencode(kept), ""))


def make_guid(link: str) -> str:
    return hashlib.sha1(link.encode("utf-8")).hexdigest()


def parse_dt(value, fallback: datetime | None = None) -> datetime:
    fallback = fallback or now_utc()
    if not value:
        return fallback
    if hasattr(value, "tm_year"):
        try:
            return datetime.fromtimestamp(calendar.timegm(value), tz=timezone.utc)
        except (ValueError, OverflowError, TypeError):
            return fallback
    try:
        dt = dateparser.parse(str(value))
        if dt is None:
            return fallback
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        return fallback


def build_item(src: dict, title: str, link: str, desc: str, published: datetime) -> dict:
    link = normalize_url(urljoin(src["url"], link))
    return {
        "guid": make_guid(link),
        "title": title.strip() or link,
        "link": link,
        "published": iso(published),
        "first_seen": iso(now_utc()),
        "source_id": src["id"],
        "source_title": src.get("title") or src["id"],
        "description": desc or "",
    }


def match_keywords(item: dict, keywords: list[str]) -> bool:
    if not keywords:
        return True
    haystack = (item["title"] + " " + item["description"]).lower()
    return any(k.lower() in haystack for k in keywords)


def fetch_rss(src: dict) -> list[dict]:
    resp = SESSION.get(src["url"], timeout=TIMEOUT)
    resp.raise_for_status()
    parsed = feedparser.parse(resp.content)
    if parsed.bozo and not parsed.entries:
        raise RuntimeError("feed 解析失败: %s" % parsed.bozo_exception)
    out = []
    for entry in parsed.entries[:50]:
        link = entry.get("link") or ""
        if not link:
            continue
        published = parse_dt(entry.get("published_parsed") or entry.get("updated_parsed"))
        desc = entry.get("summary") or entry.get("description") or ""
        if entry.get("content"):
            desc = entry["content"][0].get("value") or desc
        out.append(build_item(src, entry.get("title") or "", link, desc, published))
    return out


def select_text(node, selector: str | None, attr: str | None = None) -> str:
    if not selector:
        return ""
    el = node.select_one(selector)
    if el is None:
        return ""
    if attr:
        return el.get(attr, "") or ""
    return el.get_text(" ", strip=True)


def fetch_scrape(src: dict) -> list[dict]:
    resp = SESSION.get(src["url"], timeout=TIMEOUT)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    sel = src.get("selectors") or {}
    out = []
    for node in soup.select(sel.get("item", ""))[:50]:
        link = select_text(node, sel.get("link"), "href")
        if not link:
            continue
        title = select_text(node, sel.get("title"))
        date_el = node.select_one(sel["date"]) if sel.get("date") else None
        date_value = ""
        if date_el is not None:
            date_value = date_el.get("datetime") or date_el.get_text(" ", strip=True)
        desc_el = node.select_one(sel["desc"]) if sel.get("desc") else None
        desc = desc_el.decode_contents() if desc_el else ""
        out.append(build_item(src, title, link, desc, parse_dt(date_value)))
    return out


def clean_text(text) -> str:
    return re.sub(r"<[^>]+>", " ", str(text or "")).replace("\u3000", " ").strip()


def fetch_gov_policy(src: dict) -> list[dict]:
    """国务院政策文件库：读取搜索接口返回的 JSON，展开 4 个分类的条目。"""
    resp = SESSION.get(src["api"], params=dict(src.get("params") or {}), timeout=TIMEOUT)
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 200:
        raise RuntimeError("接口返回 code=%s" % data.get("code"))
    cat_map = (data.get("searchVO") or {}).get("catMap") or {}
    labels = src.get("category_labels") or {}
    wanted = src.get("categories") or list(cat_map.keys())
    out = []
    for key in wanted:
        for it in ((cat_map.get(key) or {}).get("listVO") or []):
            link = it.get("url") or ""
            if not link:
                continue
            ms = it.get("pubtime")
            published = (
                datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
                if isinstance(ms, (int, float)) and ms > 0
                else parse_dt(it.get("pubtimeStr"))
            )
            meta = " · ".join(
                x for x in [
                    labels.get(key, key),
                    clean_text(it.get("puborg")),
                    clean_text(it.get("pcode")),
                    clean_text(it.get("pubtimeStr")),
                ] if x
            )
            desc = "<p>%s</p><p>%s</p>" % (
                html_lib.escape(meta),
                html_lib.escape(clean_text(it.get("summary"))),
            )
            out.append(build_item(src, clean_text(it.get("title")), link, desc, published))
    return out


def fetch_qstheory(src: dict) -> list[dict]:
    """求是网：扫描首页与各栏目页，按 /YYYYMMDD/32位hash/c.html 提取文章。

    标题取同一 URL 下最短的锚文本（避开列表里的摘要长句），日期直接来自 URL，
    因此不依赖列表页 DOM 结构，也不额外请求文章详情页。
    """
    pat = re.compile(r"/(\d{8})/[0-9a-f]{32}/c\.html")
    found: dict[str, list[tuple[str, str]]] = {}
    pages = src.get("pages") or [src["url"]]
    for page in pages:
        url = page if isinstance(page, str) else page["url"]
        label = "" if isinstance(page, str) else (page.get("label") or "")
        try:
            resp = SESSION.get(url, timeout=TIMEOUT)
            resp.raise_for_status()
        except Exception as exc:
            print("  跳过栏目 %s: %s" % (url, exc), file=sys.stderr)
            continue
        soup = BeautifulSoup(resp.content.decode("utf-8", errors="replace"), "html.parser")
        for a in soup.find_all("a", href=True):
            full = urljoin(url, a["href"])
            m = pat.search(full)
            if not m:
                continue
            title = clean_text(a.get_text(" ", strip=True))
            if len(title) < 6:
                continue
            found.setdefault(full, []).append((title, label))
    out = []
    for link, cands in found.items():
        m = pat.search(link)
        if not m:
            continue
        datestr = m.group(1)
        # 同一链接常出现「完整标题 + 摘要长句 + 短碎片」（如"李强出席会议并讲话"），
        # 先排除过短碎片，再在剩余候选里取最短的，通常就是完整标题。
        long = [c for c in cands if len(c[0]) >= 12]
        title, label = min(long or cands, key=lambda c: len(c[0]))
        try:
            published = datetime.strptime(datestr, "%Y%m%d").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        meta = " · ".join(x for x in [label or "求是网", "%s-%s-%s" % (datestr[:4], datestr[4:6], datestr[6:])] if x)
        desc = "<p>%s</p>" % html_lib.escape(meta)
        out.append(build_item(src, title, link, desc, published))
    return out


FETCHERS = {
    "rss": fetch_rss,
    "scrape": fetch_scrape,
    "gov_policy": fetch_gov_policy,
    "qstheory": fetch_qstheory,
}


def cdata(text: str) -> str:
    return "<![CDATA[" + (text or "").replace("]]>", "]]]]><![CDATA[>") + "]]>"


def build_xml(title: str, self_url: str, items: list[dict]) -> str:
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">',
        "<channel>",
        "<title>%s</title>" % escape(title),
        "<link>%s</link>" % escape(self_url),
        "<description>由 GitHub Actions 每日自动更新的聚合订阅源</description>",
        "<language>zh-CN</language>",
        "<lastBuildDate>%s</lastBuildDate>" % format_datetime(now_utc()),
        "<atom:link href=%s rel=\"self\" type=\"application/rss+xml\" />" % quoteattr(self_url),
    ]
    for it in items:
        dt = parse_dt(it["published"])
        lines += [
            "<item>",
            "<title>%s</title>" % escape(it["title"]),
            "<link>%s</link>" % escape(it["link"]),
            "<guid isPermaLink=\"false\">%s</guid>" % it["guid"],
            "<pubDate>%s</pubDate>" % format_datetime(dt),
            "<source url=%s>%s</source>" % (quoteattr(it["link"]), escape(it["source_title"])),
            "<description>%s</description>" % cdata(it["description"]),
            "</item>",
        ]
    lines += ["</channel>", "</rss>", ""]
    return "\n".join(lines)


def build_opml(title: str, feeds: list[tuple[str, str]]) -> str:
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<opml version="2.0">',
        "<head><title>%s</title></head>" % escape(title),
        "<body>",
    ]
    for name, url in feeds:
        lines.append(
            "<outline type=\"rss\" text=%s title=%s xmlUrl=%s />"
            % (quoteattr(name), quoteattr(name), quoteattr(url))
        )
    lines += ["</body>", "</opml>", ""]
    return "\n".join(lines)


def main() -> int:
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    base = cfg["base_url"].rstrip("/")
    if "YOUR_GITHUB_USERNAME" in base:
        print("警告: config/sources.json 的 base_url 还是占位符，请先改成你的 Pages 地址", file=sys.stderr)
    FEEDS_DIR.mkdir(parents=True, exist_ok=True)
    OPML_FILE.parent.mkdir(parents=True, exist_ok=True)

    old_items = json.loads(ITEMS_FILE.read_text(encoding="utf-8")) if ITEMS_FILE.exists() else []
    pool = {it["guid"]: it for it in old_items}
    added = 0
    cutoff = now_utc() - timedelta(days=cfg.get("max_age_days", 30))

    for src in cfg["sources"]:
        fetcher = FETCHERS.get(src["type"])
        if fetcher is None:
            print("跳过源 %s: 未知类型 %s" % (src["id"], src["type"]), file=sys.stderr)
            continue
        try:
            fetched = fetcher(src)
        except Exception as exc:
            print("跳过源 %s: %s" % (src["id"], exc), file=sys.stderr)
            continue
        fresh = [it for it in fetched if match_keywords(it, src.get("keywords") or [])]
        before = added
        for it in fresh:
            if parse_dt(it["published"]) < cutoff or it["guid"] in pool:
                continue
            pool[it["guid"]] = it
            added += 1
        print("%s: 抓取 %d 条，命中关键词 %d 条，新增 %d 条" %
              (src["id"], len(fetched), len(fresh), added - before))

    items = sorted(pool.values(), key=lambda x: x["published"], reverse=True)
    items = [it for it in items if parse_dt(it["published"]) >= cutoff][: cfg.get("max_items", 120)]
    ITEMS_FILE.write_text(json.dumps(items, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    all_url = "%s/feeds/all.xml" % base
    (FEEDS_DIR / "all.xml").write_text(build_xml(cfg["feed_title"], all_url, items), encoding="utf-8")
    feeds = [(cfg["feed_title"], all_url)]
    for src in cfg["sources"]:
        url = "%s/feeds/%s.xml" % (base, src["id"])
        subset = [it for it in items if it["source_id"] == src["id"]]
        (FEEDS_DIR / ("%s.xml" % src["id"])).write_text(
            build_xml(src.get("title") or src["id"], url, subset), encoding="utf-8"
        )
        feeds.append((src.get("title") or src["id"], url))
    OPML_FILE.write_text(build_opml(cfg["feed_title"], feeds), encoding="utf-8")

    print("完成: 本次新入库 %d 条，按时间裁剪后保留 %d 条，生成 %d 个 feed" %
          (added, len(items), len(feeds)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
