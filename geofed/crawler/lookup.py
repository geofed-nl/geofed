"""Finding the articles about a crawl node's region on a general website, without crawling it.

A general website (nos.nl, bd.nl, Omroep Brabant) writes about the whole country or
region. Its own search is usually closed to robots (robots.txt disallows /zoeken), so
the candidates come from what the site publishes for machines:

* its news sitemap (listed in robots.txt): every recent article with title and keywords
* its RSS/Atom feeds (advertised on the home page): recent articles with titles
* optionally a section page for this region (omroepbrabant.nl/lokaal/vught): every
  article it links to on the same site

An article from the sitemap or a feed is a candidate when a strong place name is in its
title, keywords or URL; articles on the section page always are. The crawler then fetches
only the candidates and checks each page against the place list (places.py).
"""
from __future__ import annotations

import datetime as dt
import gzip
import logging
import re
import xml.etree.ElementTree as ET
from typing import TYPE_CHECKING
from urllib.parse import urljoin, urlsplit

import httpx

from .extract import extract, normalize_url
from .feeds import parse_feed

if TYPE_CHECKING:
    from ..places import Matcher

log = logging.getLogger("geofed.lookup")
MAX_SITEMAPS = 3
MAX_CANDIDATES = 60
RECENT_DAYS = 14
MAX_BYTES = 8_000_000


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


async def _get(client: httpx.AsyncClient, url: str) -> str | None:
    try:
        r = await client.get(url, follow_redirects=True)
    except httpx.HTTPError as exc:
        log.info("%s: %s", url, exc)
        return None
    if r.status_code != 200 or len(r.content) > MAX_BYTES:
        return None
    body = r.content
    if url.endswith(".gz") or body[:2] == b"\x1f\x8b":
        try:
            body = gzip.decompress(body)
        except OSError:
            return None
    return body.decode(r.encoding or "utf-8", errors="replace")


def parse_sitemap(xml: str) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """(child sitemaps, urls), each a dict with loc, and for urls title/keywords/date."""
    try:
        root = ET.fromstring(xml.lstrip("﻿ \n\r\t"))
    except ET.ParseError:
        return [], []
    children: list[dict[str, str]] = []
    urls: list[dict[str, str]] = []
    for el in root:
        tag = _local(el.tag)
        if tag not in ("sitemap", "url"):
            continue
        d: dict[str, str] = {}
        for sub in el.iter():
            t = _local(sub.tag)
            text = (sub.text or "").strip()
            if t == "loc" and "loc" not in d:
                d["loc"] = text
            elif t == "title":
                d["title"] = text
            elif t == "keywords":
                d["keywords"] = text
            elif t in ("publication_date", "lastmod") and text:
                d.setdefault("date", text)
        if d.get("loc"):
            (children if tag == "sitemap" else urls).append(d)
    return children, urls


def _recent(d: dict[str, str], today: dt.date) -> bool:
    try:
        return (today - dt.date.fromisoformat(d["date"][:10])).days <= RECENT_DAYS
    except (KeyError, ValueError):
        return True  # no date: can't tell, keep it


async def candidates(client: httpx.AsyncClient, site_url: str, section: str | None, matcher: Matcher,
                     today: dt.date | None = None) -> tuple[list[str], dict[str, int]]:
    """The article URLs worth fetching, and where they came from (for the site's stats)."""
    today = today or dt.date.today()
    parts = urlsplit(site_url)
    base = f"{parts.scheme}://{parts.netloc}"
    host = parts.netloc.lower()
    found: dict[str, str] = {}  # url -> source
    info = {"sitemaps": 0, "feeds": 0, "section": 0, "seen": 0}

    def add(url: str | None, source: str) -> None:
        url = normalize_url(url or "", base)
        if url and urlsplit(url).netloc.lower() == host and url.rstrip("/") != base and url not in found:
            found[url] = source

    # 1. news sitemaps from robots.txt (a sitemap index: its news sitemaps, else the newest few)
    robots = await _get(client, f"{base}/robots.txt") or ""
    listed = [m.strip() for m in re.findall(r"(?im)^\s*sitemap:\s*(\S+)", robots)]
    queue = sorted(listed, key=lambda u: "news" not in u.lower())[:MAX_SITEMAPS]
    done = 0
    while queue and done < MAX_SITEMAPS * 2:
        sm = queue.pop(0)
        xml = await _get(client, sm)
        done += 1
        if not xml:
            continue
        children, urls = parse_sitemap(xml)
        if children:
            news = [c for c in children if "news" in c["loc"].lower()]
            newest = sorted(children, key=lambda c: c.get("date", ""), reverse=True)
            queue = [c["loc"] for c in (news or newest)[:MAX_SITEMAPS - info["sitemaps"]]] + queue
            continue
        info["sitemaps"] += 1
        for u in urls:
            info["seen"] += 1
            if _recent(u, today) and matcher.candidate(f"{u.get('title', '')}\n{u.get('keywords', '')}", u["loc"]):
                add(u["loc"], "sitemap")

    # 2. the feeds the home page advertises
    home = await _get(client, base + "/")
    feeds = extract(home, base + "/").feeds[:3] if home else []
    for f in feeds:
        xml = await _get(client, urljoin(base + "/", f))
        if not xml:
            continue
        info["feeds"] += 1
        for it in parse_feed(xml, f):
            info["seen"] += 1
            if matcher.candidate(it.title, it.url):
                add(it.url, "feed")

    # 3. the section page for this region: all its articles
    if section:
        page_url = section if section.startswith("http") else base + "/" + section.lstrip("/")
        html = await _get(client, page_url)
        if html:
            page = extract(html, page_url)
            path = urlsplit(page_url).path.rstrip("/")
            for link in page.links:
                p = urlsplit(link).path
                if urlsplit(link).netloc.lower() == host and p.rstrip("/") != path and p.count("/") >= 2:
                    add(link, "section")
                    info["section"] += 1

    urls = sorted(found, key=lambda u: {"section": 0, "sitemap": 1, "feed": 2}[found[u]])[:MAX_CANDIDATES]
    info["candidates"] = len(urls)
    return urls, info
