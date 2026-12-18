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
# 本地有间歇性失效的代理时，与上面的 SESSION 交替使用
NO_PROXY_SESSION = requests.Session()
NO_PROXY_SESSION.trust_env = False
NO_PROXY_SESSION.headers.update({"User-Agent": UA})


def get_html(url: str) -> str:
    """GET 页面并按 UTF-8 解码；代理与直连交替重试，单次网络抖动不会让整个源失败。"""
    last: Exception | None = None
    for attempt in range(4):
        session = SESSION if attempt % 2 else NO_PROXY_SESSION
        try:
            resp = session.get(url, timeout=TIMEOUT)
            resp.raise_for_status()
            return resp.content.decode("utf-8", errors="replace")
        except Exception as exc:
            last = exc
    raise RuntimeError("请求 %s 失败: %s" % (url, last))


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


def fetch_qiushi(src: dict) -> list[dict]:
    """《求是》杂志：目录页（按年）→ 年份页（按期）→ 期目录页 → 文章。

    目录页本身不含文章，只列年份；年份页列出全年各期；每期目录页列出该期全部文章。
    文章 URL 自带出版日期（/YYYYMMDD/），无需请求文章详情页。
    只抓最近若干期，跨年时自动回看上一年，请求数量极少。
    """
    year_pat = re.compile(r"(\d{4})年")
    issue_pat = re.compile(r"(\d{4})年第(\d+)期")
    art_pat = re.compile(r"/(\d{8})/[0-9a-f]{32}/c\.html")

    def get(url: str) -> BeautifulSoup:
        return BeautifulSoup(get_html(url), "html.parser")

    def canon(url: str) -> str:
        # 年份页里既有相对路径也有 http:// 绝对地址，统一成 https
        return re.sub(r"^http://", "https://", url)

    # 1) 目录页 → 年份入口
    years: dict[int, str] = {}
    for a in get(src["url"]).find_all("a", href=True):
        m = year_pat.fullmatch(clean_text(a.get_text()))
        if m:
            years[int(m.group(1))] = urljoin(src["url"], a["href"])
    if not years:
        raise RuntimeError("目录页未找到年份入口")

    # 2) 最近 N 个年份页 → 全部期号
    issues: dict[tuple[int, int], str] = {}
    for year in sorted(years, reverse=True)[: int(src.get("years", 2))]:
        year_url = years[year]
        for a in get(year_url).find_all("a", href=True):
            m = issue_pat.search(clean_text(a.get_text()))
            if m and int(m.group(1)) == year:
                issues[(year, int(m.group(2)))] = canon(urljoin(year_url, a["href"]))
    if not issues:
        raise RuntimeError("年份页未找到任何期号")

    # 3) 最近 N 期 → 文章
    out = []
    for key in sorted(issues, reverse=True)[: int(src.get("issues", 3))]:
        issue_label = "%d年第%d期" % key
        issue_url = issues[key]
        found: dict[str, str] = {}
        for a in get(issue_url).find_all("a", href=True):
            full = canon(urljoin(issue_url, a["href"]))
            if not art_pat.search(full):
                continue
            title = clean_text(a.get_text(" ", strip=True))
            if len(title) >= 4 and full not in found:
                found[full] = title
        datestr = art_pat.search(issue_url).group(1)
        published = datetime.strptime(datestr, "%Y%m%d").replace(tzinfo=timezone.utc)
        meta = "《求是》%s · %s-%s-%s" % (issue_label, datestr[:4], datestr[4:6], datestr[6:])
        for link, title in found.items():
            desc = "<p>%s</p>" % html_lib.escape(meta)
            out.append(build_item(src, title, link, desc, published))
    return out


def fetch_rmlt(src: dict) -> list[dict]:
    """《人民论坛》杂志：年份页（每期一项，含期号与电子版上线日期）→ 期页 → 文章。

    年份页形如 /magazine/A/2026/，一页列全该年各期，无需分页。
    年份按当前时间推导（今年与去年各看一次），跨年时自动衔接，配置里的年份只是前缀。
    """
    issue_pat = re.compile(r"(\d{4})年第(\d+)期")
    date_pat = re.compile(r"(\d{4})年(\d{1,2})月(\d{1,2})日")
    # 文章网址形如 /2026/1214/759567.shtml（年份和月日分两段）
    art_pat = re.compile(r"/\d{4}/\d{4}/\d+\.shtml$")
    m = re.search(r"(.*/magazine/[A-Za-z]+/)(\d{4})/?$", src["url"])
    if not m:
        raise RuntimeError("url 需形如 https://www.rmlt.com.cn/magazine/A/2026/")
    prefix = m.group(1)
    this_year = now_utc().year

    issues: list[tuple[datetime, str, str]] = []
    for year in [this_year, this_year - 1][: int(src.get("years", 2))]:
        for li in BeautifulSoup(get_html("%s%d/" % (prefix, year)), "html.parser").select("li.magazine-page-item"):
            text = clean_text(li.get_text(" ", strip=True))
            mi, md = issue_pat.search(text), date_pat.search(text)
            a = li.select_one("a.title")
            if not (mi and md and a and a.get("href")):
                continue
            published = datetime(int(md.group(1)), int(md.group(2)), int(md.group(3)), tzinfo=timezone.utc)
            label = "%s年第%d期" % (mi.group(1), int(mi.group(2)))
            issues.append((published, label, re.sub(r"^http://", "https://", a["href"])))
    if not issues:
        raise RuntimeError("年份页未找到任何期")
    issues.sort(key=lambda x: x[0], reverse=True)

    out = []
    for published, label, issue_url in issues[: int(src.get("issues", 3))]:
        found: dict[str, str] = {}
        for a in BeautifulSoup(get_html(issue_url), "html.parser").find_all("a", href=True):
            full = re.sub(r"^http://", "https://", urljoin(issue_url, a["href"]))
            if not art_pat.search(full):
                continue
            title = clean_text(a.get_text(" ", strip=True))
            if len(title) >= 4 and full not in found:
                found[full] = title
        meta = "《人民论坛》%s · %s" % (label, published.strftime("%Y-%m-%d"))
        for link, title in found.items():
            out.append(build_item(src, title, link, "<p>%s</p>" % html_lib.escape(meta), published))
    return out


FETCHERS = {
    "rss": fetch_rss,
    "scrape": fetch_scrape,
    "gov_policy": fetch_gov_policy,
    "qiushi": fetch_qiushi,
    "rmlt": fetch_rmlt,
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
    active_ids = {s["id"] for s in cfg["sources"]}
    pool = {it["guid"]: it for it in old_items if it.get("source_id") in active_ids}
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
