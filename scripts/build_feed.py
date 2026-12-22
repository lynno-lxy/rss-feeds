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
from concurrent.futures import ThreadPoolExecutor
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

    实测 19:00 首播与 21:00 重播的节目内容完全相同（仅结尾播出时间标注不同），
    故按日期只保留 21:00 场；个别日期若缺 21:00 则回退 19:00。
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
    for published, link, title, brief in sorted(
        videos, key=lambda x: (x[0], "21:00" in x[2]), reverse=True
    ):
        day = published.strftime("%Y-%m-%d")
        cur = by_day.get(day)
        if cur is None or (published.hour == 21 and cur[0].hour != 21):
            by_day[day] = (published, link, title, brief)
    out = []
    for day, (published, link, title, brief) in by_day.items():
        meta = "央视《新闻联播》 %s 整期视频" % day
        desc = "<p>%s</p><p>%s</p>" % (html_lib.escape(meta), html_lib.escape(brief))
        out.append(build_item(src, title, link, desc, published))
    return out


def _js_unescape(raw: str) -> str:
    """反转义 JS 双引号字符串里的内容（如 var contentTxt = "..."）。"""
    return (raw.replace("\\/", "/").replace('\\"', '"')
               .replace("\\n", "\n").replace("\\r", "").replace("\\\\", "\\"))


def fetch_ckxx_body(url: str) -> str:
    """抓参考消息原文页，从内联脚本的 contentTxt 变量提取正文 HTML。

    列表接口只给一句摘要，正文以 `var contentTxt = "<p>...</p>"` 内嵌在页面里。
    抓不到时返回空串，由调用方降级为列表摘要，不影响出条。
    """
    try:
        resp = SESSION.get(url, timeout=TIMEOUT)
        if resp.status_code != 200:
            return ""
        m = re.search(r'var\s+contentTxt\s*=\s*"(.*?)"\s*;', resp.text, re.S)
        if not m:
            return ""
        body = _js_unescape(m.group(1)).strip()
        # 去掉末尾残留的转义反斜杠等噪声
        return body if len(re.sub(r"<[^>]+>", "", body).strip()) >= 20 else ""
    except Exception:
        return ""


def fetch_ckxx(src: dict) -> list[dict]:
    """参考消息网栏目：列表 JSON（/json/channel/{alias}/list.json）+ 原文全文。

    页面是 hash 路由的 SPA，每个栏目有现成的静态列表接口。
    列表只给一句摘要，正文内嵌在原文页的 contentTxt 变量里，并发抓取写进 RSS，
    让阅读器内直接可读全文；失败则降级为列表摘要。
    支持 channels 列多个栏目合并成一个源；publishTime 为北京时间，显式补 +08:00。
    """
    channels = src.get("channels") or []
    apis = (
        [(alias, src["api"].format(alias=alias)) for alias in channels]
        if channels else [(None, src["api"])]
    )
    records = []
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
            summary = clean_text(d.get("description"))
            records.append((title, link, meta, summary, parse_dt(stamp)))

    # 并发抓正文（列表本身很快，正文每篇一个请求但耗时极短）
    bodies = [""] * len(records)
    with ThreadPoolExecutor(max_workers=8) as pool_ex:
        futs = {pool_ex.submit(fetch_ckxx_body, rec[1]): i for i, rec in enumerate(records)}
        for fut, i in futs.items():
            try:
                bodies[i] = fut.result()
            except Exception:
                pass

    out = []
    for (title, link, meta, summary, published), body in zip(records, bodies):
        parts = ["<p>%s</p>" % html_lib.escape(meta)]
        if body:
            parts.append(body)
        elif summary:
            parts.append("<p>%s</p>" % html_lib.escape(summary))
        out.append(build_item(src, title, link, "".join(parts), published))
    return out


def fetch_xhwz(src: dict) -> list[dict]:
    """《新华文摘》纸刊电子版：纸刊汇总页 → 最近 N 期 → 目录接口 → 文章。

    官网纸刊电子版不区分大字本/小字本（那只是印刷字号，邮发代号 2-244/2-243），
    电子版目录是同一套数据，走纸刊数据库：
      纸刊汇总页 JournalList.aspx: 每期文本形如 "2026-12-05/年期号23/总期号851"，
        带真实出版日期与期刊 doi（NewJournal.aspx?doi=<期doi>）
      目录接口 /Ajax/Getcatalog.ashx?doi=<期doi> 返回栏目数组，每项含
        Title（栏目）/ Names（标题）/ Authors（作者）/ Dois（文章 doi）
      文章链接 /knReader/Default.aspx?doi=<文章doi>&type=11
    出版日期用汇总页给的真实日期（比按年期推算更准确）。网刊停更，故改用纸刊。
    """
    base = "https://www.xinhuawz.com"
    listing = get_html("%s/page/JournalList.aspx" % base)
    soup = BeautifulSoup(listing, "html.parser")
    periods: list[dict] = []
    for a in soup.find_all("a", href=True):
        m = re.search(r"NewJournal\.aspx\?doi=([0-9a-f\-]+)", a["href"], re.I)
        if not m:
            continue
        text = clean_text(a.get_text(" ", strip=True))
        dm = re.search(r"(20\d{2})-(\d{1,2})-(\d{1,2})", text)
        im = re.search(r"年期号\s*(\d+)", text)
        tm = re.search(r"总期号\s*(\d+)", text)
        if not (dm and im):
            continue
        try:
            pub = datetime(int(dm.group(1)), int(dm.group(2)), int(dm.group(3)), tzinfo=timezone.utc)
        except ValueError:
            continue
        periods.append({
            "doi": m.group(1),
            "published": pub,
            "issue": int(im.group(1)),
            "total": int(tm.group(1)) if tm else 0,
        })
    if not periods:
        raise RuntimeError("纸刊汇总页未找到任何期")

    # 期号大的在前；只取最近 N 期（默认 1）
    periods.sort(key=lambda p: p["published"], reverse=True)
    # 同一期可能被封面/查看目录等多个链接重复引用，按 doi 去重
    uniq: dict[str, dict] = {}
    for p in periods:
        uniq.setdefault(p["doi"], p)
    periods = sorted(uniq.values(), key=lambda p: p["published"], reverse=True)

    records = []
    for period in periods[: int(src.get("issues", 1))]:
        try:
            catalog = json.loads(get_html("%s/Ajax/Getcatalog.ashx?doi=%s" % (base, period["doi"])))
        except Exception:
            continue
        published = period["published"]
        issue_label = "%d年第%d期" % (published.year, period["issue"])
        if period["total"]:
            issue_label += "（总第%d期）" % period["total"]
        for cat in catalog:
            section = clean_text(cat.get("Title"))
            names = cat.get("Names") or []
            authors = cat.get("Authors") or []
            dois = cat.get("Dois") or []
            for idx, art_doi in enumerate(dois):
                if not art_doi or idx >= len(names):
                    continue
                title = clean_text(names[idx])
                if len(title) < 4:
                    continue
                link = "%s/knReader/Default.aspx?doi=%s&type=11" % (base, art_doi)
                author = clean_text(html_lib.unescape(authors[idx])) if idx < len(authors) else ""
                meta = "《新华文摘》%s" % issue_label
                if section:
                    meta += " · %s" % section
                if author:
                    meta += " · %s" % author
                records.append((title, link, meta, published))

    # 纸刊全文只在付费阅读器中提供，网页不公开正文；本源仅提供半月刊目录。
    out = []
    for title, link, meta, published in records:
        out.append(build_item(src, title, link, "<p>%s</p>" % html_lib.escape(meta), published))
    return out


def _ld246_acw_cookie(html: str) -> str:
    """从加速乐(acw_sc__v2)挑战页计算验证 cookie。抓不到返回空串。"""
    m = re.search(r"var arg1='([0-9A-Fa-f]+)'", html)
    if not m:
        return ""
    arg1 = m.group(1)
    box = [0xf, 0x23, 0x1d, 0x18, 0x21, 0x10, 0x1, 0x26, 0xa, 0x9,
           0x13, 0x1f, 0x28, 0x1b, 0x16, 0x17, 0x19, 0xd, 0x6, 0xb,
           0x27, 0x12, 0x14, 0x8, 0xe, 0x15, 0x20, 0x1a, 0x2, 0x1e,
           0x7, 0x4, 0x11, 0x5, 0x3, 0x1c, 0x22, 0x25, 0xc, 0x24]
    shuffled = [""] * 40
    for i, ch in enumerate(arg1):
        for j, mv in enumerate(box):
            if mv == i + 1:
                shuffled[j] = ch
    key = "3000176000856006061501533003690027800375"
    s = "".join(shuffled)
    out = []
    for i in range(0, min(len(s), len(key)), 2):
        out.append("%02x" % (int(s[i:i + 2], 16) ^ int(key[i:i + 2], 16)))
    return "".join(out)


def fetch_ld246_body(url: str) -> str:
    """抓链滴文章正文。文章页有 acw_sc__v2 反爬，先解挑战再取 .vditor-reset。失败返回空串。"""
    ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
    try:
        sess = requests.Session()
        sess.headers.update({"User-Agent": ua})
        first = sess.get(url, timeout=TIMEOUT)
        cookie = _ld246_acw_cookie(first.text)
        if cookie:
            sess.cookies.set("acw_sc__v2", cookie, domain="ld246.com", path="/")
            resp = sess.get(url, timeout=TIMEOUT)
        else:
            resp = first
        if resp.status_code != 200:
            return ""
        soup = BeautifulSoup(resp.text, "html.parser")
        node = soup.select_one(".vditor-reset") or soup.select_one(".article__content")
        if not node:
            return ""
        # 去掉脚注/版权脚本残留，保留正文 HTML
        body = str(node).strip()
        return body if len(node.get_text(" ", strip=True)) >= 10 else ""
    except Exception:
        return ""


def fetch_ld246(src: dict) -> list[dict]:
    """链滴社区（ld246.com）：抓 /recent 最新页的多页服务端渲染 HTML。

    卡片 li.article-list__item：标题 h2 a、链接、摘要 a.article-list__abstract、
    作者头像 div[aria-name]、精确发布时间在 a.article-list__date 的 aria-label（北京时间）。
    分页为 /recent?p=N（每页 32 条）。日期补 +08:00 后转 UTC。
    """
    base = "https://ld246.com"
    pages = int(src.get("pages", 2))
    records: list[tuple] = []
    seen: set[str] = set()
    for p in range(1, pages + 1):
        url = "%s/recent?p=%d" % (base, p)
        soup = BeautifulSoup(get_html(url), "html.parser")
        cards = soup.select("li.article-list__item")
        if not cards:
            continue
        for li in cards:
            a = li.select_one("h2 a[href*='/article/']")
            if not a:
                continue
            link = a.get("href", "")
            if link in seen:
                continue
            title = clean_text(a.get_text(" ", strip=True))
            if len(title) < 2:
                continue
            seen.add(link)
            abstract = li.select_one("a.article-list__abstract")
            desc_text = clean_text(abstract.get_text(" ", strip=True)) if abstract else ""
            author_el = li.select_one("div[aria-name]")
            author = clean_text(author_el.get("aria-name", "")) if author_el else ""
            date_el = li.select_one("a.article-list__date[aria-label]")
            stamp = date_el.get("aria-label", "").strip() if date_el else ""
            if stamp and "+" not in stamp and stamp[-1] != "Z":
                stamp += "+08:00"  # 链滴时间为北京时间
            published = parse_dt(stamp)
            meta = " · ".join(x for x in [author, "链滴社区"] if x)
            records.append((title, link, meta, desc_text, published))

    # 并发抓正文（文章页有反爬，逐篇过 acw 挑战；失败降级为列表摘要）
    bodies = [""] * len(records)
    with ThreadPoolExecutor(max_workers=6) as pool_ex:
        futs = {pool_ex.submit(fetch_ld246_body, rec[1]): i for i, rec in enumerate(records)}
        for fut, i in futs.items():
            try:
                bodies[i] = fut.result()
            except Exception:
                pass

    out: list[dict] = []
    for (title, link, meta, desc_text, published), body in zip(records, bodies):
        parts = ["<p>%s</p>" % html_lib.escape(meta)]
        if body:
            parts.append(body)
        elif desc_text:
            parts.append("<p>%s</p>" % html_lib.escape(desc_text))
        out.append(build_item(src, title, link, "".join(parts), published))
    return out


def fetch_thepaper_body(cont_id: str) -> str:
    """抓澎湃文章页，从 __NEXT_DATA__ 取正文 HTML；失败返回空串。"""
    try:
        # m 域名对各类 UA 均放行；www 域名对非浏览器 UA 会返回 403 WAF 拦截页
        resp = SESSION.get(
            "https://m.thepaper.cn/newsDetail_forward_%s" % cont_id,
            headers={"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                                   "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
                                   "Mobile/15E148 Safari/604.1"},
            timeout=TIMEOUT,
        )
        if resp.status_code != 200:
            return ""
        m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', resp.text, re.S)
        if not m:
            return ""
        detail = json.loads(m.group(1))["props"]["pageProps"]["detailData"]["contentDetail"]
        return (detail.get("content") or "").strip()
    except Exception:
        return ""


def fetch_external_body(url: str) -> str:
    """抓外链新闻（澎湃转载/引用的新华社、央视、央广等）的正文纯文本。

    这些站点大多服务端渲染或把正文放在 JS 变量里，逐个适配；失败返回空串。
    返回纯文本（不含 HTML 标签），由调用方转义后放入 description。
    """
    try:
        resp = SESSION.get(
            url,
            headers={"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
                                   "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
                                   "Mobile/15E148 Safari/604.1"},
            timeout=TIMEOUT,
        )
        if resp.status_code != 200:
            return ""
        if not resp.encoding or resp.encoding.lower() == "iso-8859-1":
            resp.encoding = resp.apparent_encoding or "utf-8"
        html = resp.text
        soup = BeautifulSoup(html, "html.parser")

        # 央视网 news.cctv.com / news.cntv.cn：正文在 JS 变量 var contentdate='<p>...'
        m = re.search(r"var\s+contentdate\s*=\s*'(.*?)'\s*[;,]", html, re.S)
        if m and len(m.group(1)) > 100:
            text = BeautifulSoup(m.group(1), "html.parser").get_text(" ", strip=True)
            text = re.sub(r"\[!--.*?--\]", "", text)  # 去掉视频占位标记
            text = re.sub(r"\s+", " ", text).strip()
            if len(text) > 80:
                return text

        # 通用正文容器选择器（新华网 #detail、央广网 .article 等）
        for sel in ["#detail", "#p-detail", ".detail_content", ".article",
                    "#text_area", ".text_area", ".content_area", ".cnt_bd",
                    ".TRS_Editor", ".v_news_content", ".text_con", ".left_zw",
                    ".article-content", ".article-body", ".rich_media_content",
                    "#ozoom", ".post_body"]:
            el = soup.select_one(sel)
            if not el:
                continue
            text = re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()
            if len(text) > 150:
                return text
        return ""
    except Exception:
        return ""


def fetch_thepaper(src: dict) -> list[dict]:
    """澎湃新闻：遍历多个顶层频道，只取最近 hours 小时内新内容 + 文章页正文。

    顶层频道列表接口返回的文章已带 nodeInfo（子栏目），故抓顶层即覆盖其所有子栏目。
    - 25950 时事 / 25951 财经 / 25952 思想 / 25953 生活（父频道 25948）。
    - 接口 cache.thepaper.cn/contentapi/nodeCont/getByChannelId 只接受 POST。
    - 翻页靠上一页返回的游标 startTime；列表按时间倒序，遇到早于时间窗的条目即停止该频道。
    - publishTime 为北京时间字符串（YYYY-MM-DD HH:MM:SS），按北京时间比较时间窗。
    - 转发外站（带 link）用外链；自有内容用 m 域名（避免 www 的 WAF 403），正文在 __NEXT_DATA__。
    """
    api = src.get("api") or "https://cache.thepaper.cn/contentapi/nodeCont/getByChannelId"
    headers = {"Referer": "https://www.thepaper.cn/", "Origin": "https://www.thepaper.cn"}
    channels = src.get("channels") or [{"id": src.get("channel_id", 25950), "name": "要闻"}]
    hours = int(src.get("hours", 6))
    # 北京时间时间窗
    tz_cn = timezone(timedelta(hours=8))
    cutoff = datetime.now(tz_cn) - timedelta(hours=hours)

    records = []
    seen: set[str] = set()
    for ch in channels:
        cid = ch["id"] if isinstance(ch, dict) else ch
        ch_name = ch.get("name", "") if isinstance(ch, dict) else ""
        channel_records = []
        cursor: int | None = None
        stop_channel = False
        for _page in range(int(src.get("pages", 5))):
            payload = {"channelId": cid, "pageSize": 20, "pageNum": 1}
            if cursor:
                payload["startTime"] = cursor
            resp = SESSION.post(api, json=payload, headers=headers, timeout=TIMEOUT)
            resp.raise_for_status()
            data = resp.json()
            if data.get("code") != 200:
                break  # 该频道接口异常，跳过不影响其他频道
            d = data.get("data") or {}
            rows = d.get("list") or []
            cursor = d.get("startTime")
            if not rows:
                break
            for row in rows:
                stamp_raw = (row.get("publishTime") or "").strip()
                # 时间窗过滤：列表按时间倒序，遇到第一条超时条目即可停止本频道
                try:
                    pub = datetime.strptime(stamp_raw[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz_cn)
                except (ValueError, TypeError):
                    pub = None
                if pub and pub < cutoff:
                    stop_channel = True
                    break
                cont_id = str(row.get("contId") or "")
                title = clean_text(row.get("name"))
                if not cont_id or cont_id in seen or len(title) < 4:
                    continue
                seen.add(cont_id)
                if row.get("link"):
                    link, internal = row["link"], False
                else:
                    link, internal = "https://m.thepaper.cn/newsDetail_forward_%s" % cont_id, True
                stamp = stamp_raw
                if stamp and "+" not in stamp and stamp[-1] != "Z":
                    stamp += "+08:00"
                ni = row.get("nodeInfo") if isinstance(row.get("nodeInfo"), dict) else {}
                sub = clean_text(ni.get("name"))
                source = sub or ch_name or "澎湃新闻"
                author = clean_text(row.get("trackAuthor"))
                meta = " · ".join(x for x in [source, author, stamp_raw[:16]] if x)
                channel_records.append((title, link, meta, clean_text(row.get("summary")), stamp, internal))
            if stop_channel or not d.get("hasNext"):
                break
        records.extend(channel_records)

    bodies = [""] * len(records)
    with ThreadPoolExecutor(max_workers=8) as pool_ex:
        futs = {}
        for i, rec in enumerate(records):
            if rec[5]:  # 澎湃自有文章：用 contId 抓 __NEXT_DATA__
                futs[pool_ex.submit(fetch_thepaper_body, rec[1].rsplit("_", 1)[-1])] = i
            else:  # 外链新闻：抓原站正文（新华社/央视/央广等）
                futs[pool_ex.submit(fetch_external_body, rec[1])] = i
        for fut, i in futs.items():
            try:
                bodies[i] = fut.result()
            except Exception:
                pass

    out = []
    for (title, link, meta, summary, stamp, internal), body in zip(records, bodies):
        parts = ["<p>%s</p>" % html_lib.escape(meta)]
        if body:
            if internal:
                parts.append(body)  # 澎湃自有正文本身是 HTML
            else:
                # 外链抓到的是纯文本，按句切成段落再转义
                for para in re.split(r"\n+|(?<=[。！？])\s{2,}", body):
                    para = para.strip()
                    if para:
                        parts.append("<p>%s</p>" % html_lib.escape(para))
        elif summary:
            parts.append("<p>%s</p>" % html_lib.escape(summary))
        else:
            # 外链且正文/摘要都抓不到：给出明确提示，避免清阅里只有一行元信息
            parts.append("<p>（原文为外部链接，正文请点“在浏览器中打开”查看）</p>")
        out.append(build_item(src, title, link, "".join(parts), parse_dt(stamp)))
    if not out:
        # 所有频道都没抓到：抛错让 main 跳过本源，打印警告而非静默返回空
        raise RuntimeError("澎湃所有频道均未抓到内容，本次跳过以保护已有条目")
    return out


def fetch_thepaper_core(src: dict) -> list[dict]:
    """澎湃新闻：首页「要闻」时间线 +「精选」核心栏目白名单，按最近 hours 小时抓取。

    - 要闻时间线：POST contentapi/node/timeline/contList，游标 startTime 取自移动首页
      __NEXT_DATA__.props.pageProps.data.startTime；条目自带 content 正文 HTML。
    - 精选核心栏目：POST contentapi/nodeCont/getByChannelId（channelId=143064），
      按 nodeInfo.name 命中 src["nodes"] 白名单才保留。
    - 两条流按 contId 去重，正文沿用 fetch_thepaper_body / fetch_external_body。
    """
    api = src.get("api") or "https://cache.thepaper.cn/contentapi/nodeCont/getByChannelId"
    tl_api = src.get("timeline_api") or "https://cache.thepaper.cn/contentapi/node/timeline/contList"
    headers = {"Referer": "https://www.thepaper.cn/", "Origin": "https://www.thepaper.cn"}
    tz_cn = timezone(timedelta(hours=8))
    cutoff = datetime.now(tz_cn) - timedelta(hours=int(src.get("hours", 6)))
    allowed = set(src.get("nodes") or [])
    records: list[tuple] = []
    seen: set[str] = set()

    # 1) 要闻时间线
    if src.get("include_yaowen"):
        cursor = None
        try:
            home = SESSION.get("https://m.thepaper.cn/", timeout=TIMEOUT)
            m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', home.text, re.S)
            if m:
                cursor = json.loads(m.group(1))["props"]["pageProps"]["data"]["startTime"]
        except Exception:
            cursor = None
        for _ in range(int(src.get("timeline_pages", 5))):
            payload = {"pageSize": 20}
            if cursor:
                payload["startTime"] = cursor
            resp = SESSION.post(tl_api, json=payload, headers=headers, timeout=TIMEOUT)
            resp.raise_for_status()
            d = resp.json().get("data") or {}
            stop = False
            for g in d.get("dateList") or []:
                day = g.get("pubDate") or ""
                for it in g.get("contList") or []:
                    cid = str(it.get("contId") or "")
                    hm = (it.get("pubTime") or "").strip()[:5]
                    if not cid or cid in seen:
                        continue
                    try:
                        pub = datetime.strptime(day + " " + hm, "%Y-%m-%d %H:%M").replace(tzinfo=tz_cn)
                    except (ValueError, TypeError):
                        continue
                    if pub < cutoff:
                        stop = True
                        break
                    seen.add(cid)
                    link = "https://m.thepaper.cn/newsDetail_forward_%s" % cid
                    meta = "要闻 · %s %s" % (day, hm)
                    body = it.get("content") or ""
                    records.append((cid, clean_text(it.get("name")), link, meta,
                                    clean_text(body), pub.strftime("%Y-%m-%d %H:%M:%S") + "+08:00",
                                    True, body))
                if stop:
                    break
            if stop or not d.get("hasNext") or not d.get("startTime") or d["startTime"] == cursor:
                break
            cursor = d["startTime"]

    # 2) 精选核心栏目
    cursor = None
    for _ in range(int(src.get("pages", 10))):
        payload = {"channelId": int(src.get("channel_id", 143064)), "pageSize": 20, "pageNum": 1}
        if cursor:
            payload["startTime"] = cursor
        resp = SESSION.post(api, json=payload, headers=headers, timeout=TIMEOUT)
        resp.raise_for_status()
        d = resp.json().get("data") or {}
        rows = d.get("list") or []
        cursor = d.get("startTime")
        if not rows:
            break
        stop = False
        for row in rows:
            stamp_raw = (row.get("publishTime") or "").strip()
            try:
                pub = datetime.strptime(stamp_raw[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz_cn)
            except (ValueError, TypeError):
                pub = None
            if pub and pub < cutoff:
                stop = True
                break
            cid = str(row.get("contId") or "")
            ni = row.get("nodeInfo") if isinstance(row.get("nodeInfo"), dict) else {}
            sub = clean_text(ni.get("name"))
            if allowed and sub not in allowed:
                continue
            if not cid or cid in seen:
                continue
            title = clean_text(row.get("name"))
            if len(title) < 4:
                continue
            seen.add(cid)
            if row.get("link"):
                link, internal = row["link"], False
            else:
                link, internal = "https://m.thepaper.cn/newsDetail_forward_%s" % cid, True
            author = clean_text(row.get("trackAuthor"))
            meta = " · ".join(x for x in [sub or "精选", author, stamp_raw[:16]] if x)
            stamp = stamp_raw
            if stamp and "+" not in stamp and stamp[-1] != "Z":
                stamp += "+08:00"
            records.append((cid, title, link, meta, clean_text(row.get("summary")),
                            stamp, internal, ""))
        if stop or not d.get("hasNext"):
            break

    bodies = [r[7] for r in records]
    with ThreadPoolExecutor(max_workers=8) as pool_ex:
        futs = {}
        for i, rec in enumerate(records):
            if bodies[i]:
                continue
            if rec[6]:
                futs[pool_ex.submit(fetch_thepaper_body, rec[0])] = i
            else:
                futs[pool_ex.submit(fetch_external_body, rec[2])] = i
        for fut, i in futs.items():
            try:
                bodies[i] = fut.result()
            except Exception:
                pass

    out = []
    for rec, body in zip(records, bodies):
        _cid, title, link, meta, summary, stamp, internal, _raw = rec
        parts = ["<p>%s</p>" % html_lib.escape(meta)]
        if body:
            if internal:
                parts.append(body)
            else:
                for para in re.split(r"\n+|(?<=[。！？])\s{2,}", body):
                    para = para.strip()
                    if para:
                        parts.append("<p>%s</p>" % html_lib.escape(para))
        elif summary:
            parts.append("<p>%s</p>" % html_lib.escape(summary))
        else:
            parts.append("<p>（原文为外部链接，正文请点“在浏览器中打开”查看）</p>")
        out.append(build_item(src, title, link, "".join(parts), parse_dt(stamp)))
    if not out:
        raise RuntimeError("澎湃要闻+精选核心栏目均未抓到内容，本次跳过以保护已有条目")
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
    "ld246": fetch_ld246,
    "thepaper": fetch_thepaper,
    "thepaper_core": fetch_thepaper_core,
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
                # 正文型源：抓到更丰富的正文时回填旧条目，让全文改造能生效
                if src.get("refresh_desc") and len(it.get("description", "")) > len(pool[it["guid"]].get("description", "")):
                    pool[it["guid"]]["description"] = it["description"]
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
    opml_text = build_opml(cfg["feed_title"], feeds)
    OPML_FILE.write_text(opml_text, encoding="utf-8")
    # 同时输出 .xml 版本：GitHub Pages 对 .opml 返回 text/x-opml，部分 iOS 阅读器
    # （如清阅）据此导入会得到空列表；.xml 返回 application/xml 可正常导入。
    OPML_FILE.with_suffix(".xml").write_text(opml_text, encoding="utf-8")

    print("完成: 本次新入库 %d 条，按时间裁剪后保留 %d 条，生成 %d 个 feed" %
          (added, len(items), len(feeds)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
