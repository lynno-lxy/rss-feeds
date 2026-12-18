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


def fetch_rmrb(src: dict) -> list[dict]:
    """《人民日报》电子版：按日期构造版面页 → node_01 取全部版面导航 → 各版面文章。

    版面页形如 /rmrb/pc/layout/202612/18/node_01.html，其内含当天全部版面（node_NN.html）。
    文章 URL 形如 /rmrb/pc/content/202612/18/content_XXXXXXX.html，出版日期取自 URL。
    按"最近 N 天"回看（北京时间），当天版面未上线时自动落到前一天，不让整个源失败。
    跳过"广告"等配置中的版面。
    """
    if not re.search(r"/rmrb/pc/layout/\d{6}/\d{2}/node_\d+\.html", src["url"]):
        raise RuntimeError("url 需为人民日报电子版版面页地址")
    layout_base = "https://paper.people.com.cn/rmrb/pc/layout"
    today = (now_utc() + timedelta(hours=8)).date()  # 报纸按北京时间出版
    art_pat = re.compile(r"/rmrb/pc/content/\d{6}/\d{2}/content_\d+\.html$")
    skip = src.get("skip_sections") or ["广告"]

    out = []
    for offset in range(int(src.get("days", 2))):
        day = today - timedelta(days=offset)
        ymd, dd = day.strftime("%Y%m"), day.strftime("%d")
        day_url = "%s/%s/%s/node_01.html" % (layout_base, ymd, dd)
        try:
            soup = BeautifulSoup(get_html(day_url), "html.parser")
        except RuntimeError:
            continue
        sections: list[tuple[str, str]] = []
        for a in soup.find_all("a", href=True):
            if re.fullmatch(r"node_\d+\.html", a["href"].strip()):
                label = clean_text(a.get_text(" ", strip=True))
                if label and not any(k in label for k in skip):
                    sections.append((label, urljoin(day_url, a["href"])))
        found: dict[str, tuple[str, str]] = {}
        for label, node_url in sections:
            for a in BeautifulSoup(get_html(node_url), "html.parser").find_all("a", href=True):
                full = urljoin(node_url, a["href"])
                if not art_pat.search(full):
                    continue
                title = clean_text(a.get_text(" ", strip=True))
                if len(title) >= 4 and full not in found:
                    found[full] = (title, label)
        datestr = "%s-%s-%s" % (ymd[:4], ymd[4:6], dd)
        published = datetime.strptime(datestr, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        for link, (title, label) in found.items():
            meta = "人民日报 %s · %s" % (datestr, label)
            out.append(build_item(src, title, link, "<p>%s</p>" % html_lib.escape(meta), published))
    return out


def fetch_xwlb(src: dict) -> list[dict]:
    """央视《新闻联播》：CNTV 公开接口按栏目 ID 拉整期视频列表。

    每天常有 19:00 与 21:00 两条记录（首播与重播），按日期去重只留最新一期。
    time 为北京时间，解析时补 +08:00。
    """
    resp = SESSION.get(src["api"], timeout=TIMEOUT)
    resp.raise_for_status()
    data = resp.json().get("data") or {}
    videos = []
    for v in data.get("list") or []:
        link = v.get("url") or ""
        title = clean_text(v.get("title"))
        stamp = (v.get("time") or "").strip()
        if not link or "新闻联播" not in title or not stamp:
            continue
        if "+" not in stamp and stamp[-1] != "Z":
            stamp += "+08:00"
        videos.append((parse_dt(stamp), link, title, clean_text(v.get("brief"))))
    by_day: dict[str, tuple] = {}
    for published, link, title, brief in sorted(videos, key=lambda x: x[0], reverse=True):
        by_day.setdefault(published.strftime("%Y-%m-%d"), (published, link, title, brief))
    out = []
    for day, (published, link, title, brief) in by_day.items():
        meta = "央视《新闻联播》 %s 整期视频" % day
        desc = "<p>%s</p><p>%s</p>" % (html_lib.escape(meta), html_lib.escape(brief))
        out.append(build_item(src, title, link, desc, published))
    return out


def fetch_ckxx(src: dict) -> list[dict]:
    """参考消息网栏目：直接读取栏目列表 JSON（/json/channel/{alias}/list.json）。

    页面是 hash 路由的 SPA，但每个栏目有现成的静态列表接口，无需模拟前端。
    支持 channels 列多个栏目合并成一个源；单栏目时沿用 api 字段。
    列表 50 条约覆盖两周；publishTime 为北京时间，解析时显式补 +08:00。
    """
    channels = src.get("channels") or []
    apis = (
        [(alias, src["api"].format(alias=alias)) for alias in channels]
        if channels else [(None, src["api"])]
    )
    out = []
    for _alias, api in apis:
        resp = SESSION.get(api, timeout=TIMEOUT)
        resp.raise_for_status()
        entries = (resp.json().get("list")) or []
        for entry in entries[: int(src.get("limit", 50))]:
            d = entry.get("data") or {}
            link = d.get("url") or ""
            title = clean_text(d.get("title"))
            if not link or len(title) < 4:
                continue
            stamp = (d.get("publishTime") or d.get("createtime") or "").strip()
            if stamp and "+" not in stamp and stamp[-1] != "Z":
                stamp += "+08:00"
            meta = " · ".join(x for x in [
                clean_text(d.get("channelName")) or "参考消息",
                clean_text(d.get("reporter")) or clean_text(d.get("author")),
                stamp[:16],
            ] if x)
            desc = "<p>%s</p><p>%s</p>" % (
                html_lib.escape(meta),
                html_lib.escape(clean_text(d.get("description"))),
            )
            out.append(build_item(src, title, link, desc, parse_dt(stamp)))
    return out


def fetch_xhwz(src: dict) -> list[dict]:
    """《新华文摘》网刊（网络版）：网刊汇总页 → 最近 N 期详情页 → 文章。

    只取「网刊/网络版」数据库，不碰纸刊（大字本）。两条线在官网完全独立：
      网刊：netBookList.aspx → netJournalDetail.aspx?doi=<期doi> → 文章链接
            /knReader/Default.aspx?type=2&issue=N&year=YYYY&page=P
      纸刊：NewJournal.aspx → Getcatalog.ashx（本函数不使用）
    netBookList 的每期条目自带年月（如"2025年12月"）；详情页按栏目分组，
    文章 <a> 的 title 属性是完整标题，其后紧跟作者与页码。
    网刊是稳定存量内容（更新较慢），日期用真实年月月中，避免挤占每日新闻排序。
    """
    base = "https://www.xinhuawz.com"
    listing = get_html("%s/page/netBookList.aspx" % base)
    soup = BeautifulSoup(listing, "html.parser")
    periods: list[dict] = []
    for a in soup.find_all("a", href=True):
        href = a["href"]
        m = re.search(r"netJournalDetail\.aspx\?doi=([0-9a-f\-]+)", href, re.I)
        if not m:
            continue
        text = clean_text(a.get_text(" ", strip=True))
        im = re.search(r"(\d{4})年(\d{1,2})期", text)
        # 年月通常在条目的兄弟/父级文本里，稍后统一从该 <a> 周围文本提取
        year = int(im.group(1)) if im else 0
        issue = int(im.group(2)) if im else 0
        periods.append({"doi": m.group(1), "year": year, "issue": issue, "node": a})
    if not periods:
        raise RuntimeError("网刊汇总页未找到任何期")

    # 期号大的在前；只取最近 N 期（默认 1）
    periods.sort(key=lambda p: (p["year"], p["issue"]), reverse=True)
    out = []
    for period in periods[: int(src.get("issues", 1))]:
        journal_doi = period["doi"]
        year, issue = period["year"], period["issue"]
        # 从汇总页该条目附近文本提取年月（如 2025年12月）
        parent_text = ""
        parent = period["node"].parent
        if parent is not None:
            parent_text = clean_text(parent.get_text(" ", strip=True))
        ym = re.search(r"(20\d{2})年(\d{1,2})月", parent_text)
        if ym:
            pub_year, pub_month = int(ym.group(1)), int(ym.group(2))
        elif year:
            pub_year, pub_month = year, 1
        else:
            pub_year, pub_month = now_utc().year, 1
        try:
            published = datetime(pub_year, pub_month, 15, tzinfo=timezone.utc)
        except ValueError:
            published = now_utc()

        detail_url = "%s/page/netJournalDetail.aspx?doi=%s" % (base, journal_doi)
        html = get_html(detail_url)
        dsoup = BeautifulSoup(html, "html.parser")
        issue_label = "%d年第%d期" % (year, issue) if year else "网络版"
        section = ""
        seen: set[str] = set()
        # 按文档顺序遍历：栏目标题（如"政治"）与其下的文章链接交替出现
        for el in dsoup.find_all(["a", "p", "div", "h1", "h2", "h3", "h4", "span", "td"]):
            if el.name == "a":
                href = el.get("href", "")
                qm = re.search(r"knReader/Default\.aspx\?[^\"']*type=2[^\"']*", href)
                if not qm:
                    continue
                title = clean_text(el.get("title") or el.get_text(" ", strip=True))
                if len(title) < 4 or title.startswith("——"):
                    # 破折号开头的是副标题，并入上一条
                    if title.startswith("——") and out:
                        out[-1]["title"] = (out[-1]["title"] + " " + title).strip()
                    continue
                link = urljoin(detail_url, href)
                if link in seen:
                    continue
                seen.add(link)
                # 作者/页码通常在链接所在行的文本里；剔除本行所有文章标题（含副标题）
                row = el.parent.get_text(" ", strip=True) if el.parent else ""
                row = clean_text(html_lib.unescape(row))
                row = re.sub(r"\*\d+\*", " ", row)
                for sib in el.parent.find_all("a", href=True) if el.parent else []:
                    t = clean_text(sib.get("title") or sib.get_text(" ", strip=True))
                    if t:
                        row = row.replace(t, " ")
                author = clean_text(row)[:80]
                meta = "《新华文摘》网络版 %s · %d年%d月" % (issue_label, pub_year, pub_month)
                if section:
                    meta += " · %s" % section
                if author:
                    meta += " · %s" % author
                out.append(build_item(src, title, link, "<p>%s</p>" % html_lib.escape(meta), published))
            else:
                txt = clean_text(el.get_text(" ", strip=True))
                # 栏目标题：短、无标点、且不含日期/页码
                if 2 <= len(txt) <= 10 and re.fullmatch(r"[\u4e00-\u9fff]+", txt):
                    section = txt
    return out


FETCHERS = {
    "rss": fetch_rss,
    "scrape": fetch_scrape,
    "gov_policy": fetch_gov_policy,
    "qiushi": fetch_qiushi,
    "rmrb": fetch_rmrb,
    "xwlb": fetch_xwlb,
    "ckxx": fetch_ckxx,
    "xhwz": fetch_xhwz,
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
    keep_ids = {s["id"] for s in cfg["sources"] if s.get("keep_forever")}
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
        # replace 源：抓取成功后用本次结果整体替换该源旧条目（存量快照型源）
        if src.get("replace"):
            for gid in [g for g, it in pool.items() if it.get("source_id") == src["id"]]:
                del pool[gid]
        fresh = [it for it in fetched if match_keywords(it, src.get("keywords") or [])]
        exempt = src["id"] in keep_ids
        before = added
        for it in fresh:
            if it["guid"] in pool:
                continue
            if not exempt and parse_dt(it["published"]) < cutoff:
                continue
            pool[it["guid"]] = it
            added += 1
        print("%s: 抓取 %d 条，命中关键词 %d 条，新增 %d 条" %
              (src["id"], len(fetched), len(fresh), added - before))

    items = sorted(pool.values(), key=lambda x: x["published"], reverse=True)
    items = [
        it for it in items
        if it.get("source_id") in keep_ids or parse_dt(it["published"]) >= cutoff
    ][: cfg.get("max_items", 120)]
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
