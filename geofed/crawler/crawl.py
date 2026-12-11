"""A polite, geographically focused crawler.

A crawl never leaves the website it was given. A local website (located in the region)
is crawled fully, up to the page limit. A general website (nos.nl) is not crawled at
all: only the articles that lookup.py finds for the node's region are fetched, and kept if
they are about it (places.py). Links to other websites are remembered as suggestions
(`Crawler.suggested`), never followed.

What a page becomes in the index:
* its main content, not menus and sidebars; link-heavy overview pages keep only their intro
* news articles carry their publication date
* every event on a page is a document of its own, placed and filtered by its own venue
* lines that repeat across a site are dropped, near-duplicate pages are indexed once

With a CrawlState, recrawls are incremental (see state.py), and RSS/Atom feeds are
read to find new articles quickly (`news_only` reads just the feeds).
"""
from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import heapq
import importlib
import json
import logging
import os
import re
import socket
import ssl
import time
import urllib.robotparser
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

import httpx

from .dedup import Boilerplate, NearDuplicates, simhash
from .discover import SiteSeed
from .extract import Event, Page, extract, host_of, normalize_url
from .feeds import parse_feed
from .lookup import parse_sitemap
from .geoparse import Placement, Placer
from .state import EXTRACTOR_VERSION, HOUR, ROBOTS_TTL_H, CrawlState

log = logging.getLogger("geofed.crawler")
# pages where a website gives its own address
CONTACT_PAGE = re.compile(r"(?i)contact|over-?ons|about|adres|route|bezoek|locatie|vind-ons|colofon")
Sink = Callable[[list[dict[str, Any]]], Awaitable[None]]
Deleter = Callable[[list[str]], Awaitable[None]]
WARM_PAGES = 8  # pages a site needs before its boilerplate is known and its documents are released
FEED_ACCEPT = "application/rss+xml, application/atom+xml, application/xml;q=0.9, text/xml;q=0.9, */*;q=0.5"
MAX_EVENT_LOOKUPS = 40  # event venues looked up per page (a calendar page lists many)


@dataclass
class Site:
    host: str
    seed: SiteSeed
    local: bool
    max_pages: int
    scope: str | None = None
    fetched: int = 0
    indexed: int = 0
    robots: urllib.robotparser.RobotFileParser | None = None
    delay: float = 1.0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_fetch: float = 0.0
    boiler: Boilerplate = field(default_factory=Boilerplate)
    pending: list[tuple[str, list[dict[str, Any]], list[str]]] = field(
        default_factory=list[tuple[str, list[dict[str, Any]], list[str]]])  # (url, docs, old_ids) awaiting release
    warm: bool = False
    address: str | None = None    # the site's own postal address, if found and located
    contact: dict[str, str] = field(default_factory=dict[str, str])  # its phone, email, address, opening_hours
    sitemaps: list[str] = field(default_factory=list[str])  # from robots.txt
    sitemaps_read: bool = False
    other_name: bool = False      # the start page was tried with or without www. (see _other_name)


@dataclass
class CrawlStats:
    fetched: int = 0
    indexed: int = 0
    skipped_irrelevant: int = 0
    errors: int = 0
    robots_blocked: int = 0
    refused: int = 0            # hosts that answered robots.txt with 401/403: a firewall, not a rule
    sites: int = 0
    promoted: int = 0
    events: int = 0
    events_elsewhere: int = 0   # events whose venue is outside the region
    news: int = 0
    duplicates: int = 0
    addresses: int = 0          # sites and event venues located from a postal address
    not_modified: int = 0       # 304 answers
    unchanged: int = 0          # fetched, but the content was the same
    not_due: int = 0            # known page, not revisited yet (revisit policy)
    sitemap_unchanged: int = 0  # known page, unchanged according to the website's sitemap: not asked
    robots_cached: int = 0      # robots.txt from the crawl state (fresh, or answered 304)
    sitemap_urls: int = 0       # URLs taken from sitemaps
    removed: int = 0            # documents deleted: page gone, or no longer on the page
    feeds: int = 0
    # why pages could not be had (failure_of, or "http 403", "cloudflare", "not html"): the
    # site list says so when nothing was fetched
    failures: Counter[str] = field(default_factory=Counter[str])
    # start pages tried under the other name (with or without www.): {url: the other url}
    other_name: dict[str, str] = field(default_factory=dict[str, str])

    def __str__(self) -> str:
        return " ".join(f"{k}={v}" for k, v in self.__dict__.items())


@dataclass
class Fetched:
    status: int
    url: str
    body: str | None = None
    etag: str | None = None
    last_modified: str | None = None
    cloudflare: bool = False   # an error page from Cloudflare (its bot protection)


def failure_of(exc: BaseException) -> str:
    """Why a request failed: "dns" (the name does not exist), "tls-name" (the certificate is
    for other names), "tls" (another certificate problem), "timeout", "dropped" (the server
    broke off without an answer) or "connect"."""
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    if isinstance(exc, httpx.RemoteProtocolError):
        return "dropped"  # connected, but the server hung up or broke off without an answer
    e: BaseException | None = exc
    for _ in range(8):  # httpx → httpcore → the socket or ssl error
        if e is None:
            break
        if isinstance(e, ssl.SSLCertVerificationError):
            return "tls-name" if e.verify_code == 62 or "hostname mismatch" in str(e).lower() else "tls"
        if isinstance(e, ssl.SSLError):
            return "tls"
        if isinstance(e, socket.gaierror):
            return "dns"
        e = e.__cause__ or e.__context__
    text = str(exc).lower()
    if "name or service not known" in text or "nodename nor servname" in text or "getaddrinfo" in text:
        return "dns"
    if "hostname mismatch" in text:
        return "tls-name"
    if "certificate" in text or "ssl" in text:
        return "tls"
    return "connect"


def other_name(url: str) -> str:
    """The same address with or without www."""
    u = urlsplit(url)
    host = u.hostname or ""
    other = host[4:] if host.startswith("www.") else "www." + host
    netloc = other + (f":{u.port}" if u.port else "")
    return u._replace(netloc=netloc).geturl()


class Frontier:
    """The URLs still to fetch, per website, and the websites in the order they may next be
    fetched (Mercator-style). A worker takes a website that is due and one URL of it, and gives
    the website back when done: it is then due again after its delay. So a website is never
    fetched by two workers at once, and no worker waits for one website while another is due.

    Keyed by the Site object: a host and its aliases (vught.nl, www.vught.nl) share one."""

    def __init__(self) -> None:
        self.urls: dict[int, list[tuple[int, int, str, int]]] = {}  # per site: heap of (priority, n, url, depth)
        self.sites: dict[int, Site] = {}
        self.ready: list[tuple[float, int, int]] = []  # heap of (due, n, site key): sites with URLs, not in use
        self.busy: set[int] = set()
        self.unfinished = 0                     # URLs put in and not yet done
        self.idle = asyncio.Event()
        self.idle.set()
        self._wake = asyncio.Event()
        self._n = 0

    def _schedule(self, k: int) -> None:
        site = self.sites[k]
        self._n += 1
        heapq.heappush(self.ready, (site.last_fetch + site.delay, self._n, k))

    def put(self, priority: int, url: str, depth: int, site: Site) -> None:
        k = id(site)
        self.sites[k] = site
        h = self.urls.setdefault(k, [])
        if not h and k not in self.busy:
            self._schedule(k)
        self._n += 1
        heapq.heappush(h, (priority, self._n, url, depth))
        self.unfinished += 1
        self.idle.clear()
        self._wake.set()

    async def get(self) -> tuple[str, int, Site]:
        """The best URL of the website that is due first; waits until one is."""
        while True:
            self._wake.clear()
            wait: float | None = None
            if self.ready:
                due, _, k = self.ready[0]
                wait = due - time.monotonic()
                if wait <= 0:
                    heapq.heappop(self.ready)
                    self.busy.add(k)
                    _, _, url, depth = heapq.heappop(self.urls[k])
                    return url, depth, self.sites[k]
            try:
                await asyncio.wait_for(self._wake.wait(), wait)
            except TimeoutError:
                pass

    def done(self, site: Site) -> None:
        """The URL taken with get() is processed: the website is due again after its delay."""
        k = id(site)
        self.busy.discard(k)
        if self.urls.get(k):
            self._schedule(k)
        self.unfinished -= 1
        if not self.unfinished:
            self.idle.set()
        self._wake.set()

    def qsize(self) -> int:
        return sum(len(h) for h in self.urls.values())


def _has_h2() -> bool:
    try:
        importlib.import_module("h2")  # httpx[http2]
        return True
    except ImportError:
        return False


def crawl_client(c: dict[str, Any]) -> httpx.AsyncClient:
    """The crawler's HTTP client: HTTP/2 where the server offers it (crawl.http2, on by default;
    requests to one host share a connection) and connections limited to what the workers use."""
    n = max(1, int(c.get("concurrency", 4)))
    return httpx.AsyncClient(
        follow_redirects=True, timeout=c["timeout_s"], http2=bool(c.get("http2", True)) and _has_h2(),
        limits=httpx.Limits(max_connections=4 * n, max_keepalive_connections=2 * n, keepalive_expiry=30),
        headers={"User-Agent": c["user_agent"], "Accept": "text/html,application/xhtml+xml",
                 "Accept-Language": "nl,en;q=0.5"})


MAX_SITEMAP_FILES = 10  # sitemaps read per website (an index and its parts)


def _lastmod(value: str | None) -> float | None:
    """A sitemap's <lastmod> as epoch seconds. A date without a time counts as the end of that
    day, so a page changed later on the day it was fetched is not taken as unchanged."""
    if not value:
        return None
    try:
        if len(value) <= 10:
            day = dt.date.fromisoformat(value)
            return dt.datetime(day.year, day.month, day.day, tzinfo=dt.timezone.utc).timestamp() + 86400
        when = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return (when if when.tzinfo else when.replace(tzinfo=dt.timezone.utc)).timestamp()
    except ValueError:
        return None


def _decimal_crawl_delay(robots: str, ua: str) -> float | None:
    """Crawl-delay with a fraction ("Crawl-delay: 0.5"), which urllib.robotparser ignores: from
    the group for this crawler, else from the group for every crawler ("*")."""
    token = ua.split("/")[0].lower()
    found: dict[str, float] = {}
    agents: list[str] = []
    in_rules = False
    for line in robots.splitlines():
        line = line.split("#", 1)[0].strip()
        if ":" not in line:
            continue
        key, value = (x.strip() for x in line.split(":", 1))
        key = key.lower()
        if key == "user-agent":
            if in_rules:  # a new group starts
                agents, in_rules = [], False
            agents.append(value.lower())
        else:
            in_rules = True
            if key == "crawl-delay":
                try:
                    delay = float(value)
                except ValueError:
                    continue
                for a in agents:
                    found.setdefault(a, delay)
    mine = next((d for a, d in found.items() if a != "*" and a in token), None)
    return mine if mine is not None else found.get("*")


def _norm_name(s: str) -> str:
    return " ".join(re.findall(r"\w+", s.lower()))


class Crawler:
    def __init__(self, cfg: dict[str, Any], gazetteer: Placer, sink: Sink,
                 client: httpx.AsyncClient | None = None, *, deleter: Deleter | None = None,
                 state: CrawlState | None = None, today: dt.date | None = None,
                 force: bool = False, news_only: bool = False, venues: Placer | None = None,
                 geocoder: "Callable[[str], Awaitable[tuple[float, float] | None]] | None" = None):
        self.c: dict[str, Any] = cfg["crawl"]
        self.gaz = gazetteer
        self.sink = sink
        self.deleter = deleter
        self.state = state or CrawlState()
        self.today = today or dt.date.today()
        self.force = force          # revisit every known page now, ignoring the revisit policy
        self.news_only = news_only  # only read feeds and the articles they list
        self.venues = venues or gazetteer  # checks event venues (place names, postcodes)
        # a postal address → (lat, lon) inside the region, or None (e.g. the node's Nominatim lookup)
        self.geocoder = geocoder
        self.client = client or crawl_client(self.c)
        self.ua: str = self.c["user_agent"]
        self.client.headers["User-Agent"] = self.ua  # also on a client handed in
        self.sites: dict[str, Site] = {}
        self.seen: set[str] = set()
        self.frontier = Frontier()
        self.batch: list[dict[str, Any]] = []
        self.stats = CrawlStats()
        self._n = 0
        self.skip_hosts: set[str] = set(self.c.get("skip_hosts", []))  # with their subdomains (facebook.com)
        self.other_hosts: set[str] = set(self.c.get("other_hosts", []))  # exactly these: other entries of the list
        self.feed_dates: dict[str, str | None] = {}
        self.feeds_done: set[str] = set()
        self.emitted: set[str] = set()
        self.event_body: dict[str, int] = {}
        self.near = NearDuplicates()
        self.suggested: dict[str, dict[str, Any]] = {}  # other websites linked from this one: host -> {url, n}
        self.redirects: dict[str, str] = {}  # host -> the skipped host its pages redirect to
        self.lastmod: dict[str, float] = {}  # url -> when its sitemap says it last changed (epoch)
        for e in self.state.pages.values():  # pages indexed in earlier runs count as "seen" text
            if e.get("sim") is not None and e.get("docs"):
                self.near.add(e["sim"], e["docs"][0])

    # ---- frontier -----------------------------------------------------
    def _skipped_host(self, host: str) -> bool:
        # an entry of its own is skipped by its exact host: klender.helvoirt.net is not part of helvoirt.net
        return host in self.other_hosts or any(host == s or host.endswith("." + s) for s in self.skip_hosts)

    def add_site(self, seed: SiteSeed, enqueue: bool = True, force: bool = False) -> Site | None:
        """force: add even beyond max_sites (embedded pages belong to a site already in the crawl)."""
        host = host_of(seed.url)
        if self._skipped_host(host):
            return None
        site = self.sites.get(host)
        if site is None:
            if len(self.sites) >= self.c["max_sites"] and not force:
                return None
            known = self.state.sites.get(host, {})
            if known.get("local") and not seed.local:  # promoted in an earlier run
                seed.local = True
                if seed.lat is None and known.get("lat") is not None:
                    seed.lat, seed.lon = known["lat"], known["lon"]
            limit = seed.max_pages
            site = Site(host, seed, seed.local, limit or self.c["max_pages_per_site"],
                        seed.scope, delay=self.c["per_host_delay_s"])
            self.sites[host] = site
            self.stats.sites += 1
            if site.local:  # remembered, so the next crawl treats it the same even if no link leads there
                self.state.sites[host] = {"local": True, "lat": seed.lat, "lon": seed.lon}
        if enqueue:
            self.enqueue(seed.url, 0, site)
        return site

    @staticmethod
    def _in_scope(url: str, site: Site) -> bool:
        """A local website limited to a page (a chain's branch, aviavollenhoven.nl/tankstations/
        avia-xpress-boxtel/): only that page and what is under it. A general website's scope is
        its section page instead, whose articles may be anywhere on the site (_follow)."""
        return not (site.local and site.scope) or urlsplit(url).path.startswith(site.scope)

    def enqueue(self, url: str, depth: int, site: Site, priority: int | None = None) -> None:
        if url in self.seen or depth > self.c["max_depth"] or not self._in_scope(url, site):
            return
        self.seen.add(url)
        self._n += 1
        # feed items first, then local sites, then breadth-first; links to what the site's
        # types care about (its news, its agenda) a step ahead of the rest
        prio = priority if priority is not None else depth + (0 if site.local else 2)
        focus = self.c.get("focus")
        if priority is None and focus is not None and focus.search(url):
            prio -= 1
        self.frontier.put(prio, url, depth, site)

    # ---- politeness ---------------------------------------------------
    async def _robots(self, site: Site, url: str) -> bool:
        if site.robots is None:
            scheme = url.split("://", 1)[0]
            netloc = url.split("://", 1)[1].split("/", 1)[0]
            text, refused = await self._robots_txt(f"{scheme}://{netloc}")
            rp = urllib.robotparser.RobotFileParser()
            if refused:
                # the server refuses us outright (usually a firewall); treat as disallowed
                rp.disallow_all = True  # pyright: ignore[reportAttributeAccessIssue]  # not in typeshed's RobotFileParser
                self.stats.refused += 1
                log.warning("%s refuses the crawler (HTTP %s on robots.txt)", netloc, refused)
            elif text is None:
                rp.allow_all = True  # pyright: ignore[reportAttributeAccessIssue]  # not in typeshed; none, or not reachable: everything may be fetched
            else:
                rp.parse(text.splitlines())
            site.robots = rp
            cd = rp.crawl_delay(self.ua)
            if cd is None and text:
                cd = _decimal_crawl_delay(text, self.ua)  # robotparser takes whole seconds only
            if cd:
                site.delay = max(site.delay, float(cd))
            site.sitemaps = re.findall(r"(?im)^\s*sitemap:\s*(\S+)", text or "") or [f"{scheme}://{netloc}/sitemap.xml"]
        return site.robots.can_fetch(self.ua, url)

    async def _robots_txt(self, origin: str) -> tuple[str | None, int | None]:
        """A website's robots.txt: (its text, or None if it has none; the HTTP status if it
        refuses us). Kept in the crawl state and used for ROBOTS_TTL_H hours without asking;
        after that asked again with its validators, so an unchanged one answers 304. A refusal
        or an unreachable server is not kept: the next crawl asks again."""
        known = self.state.robots.get(origin)
        now = time.time()
        if known and now - known.get("fetched", 0) < ROBOTS_TTL_H * HOUR:
            self.stats.robots_cached += 1
            return known.get("text"), None
        headers: dict[str, str] = {}
        if known and known.get("etag"):
            headers["If-None-Match"] = known["etag"]
        if known and known.get("lm"):
            headers["If-Modified-Since"] = known["lm"]
        try:
            r = await self.client.get(f"{origin}/robots.txt", headers=headers)
        except httpx.HTTPError:
            return None, None
        if r.status_code == 304 and known:
            known["fetched"] = now
            self.stats.robots_cached += 1
            return known.get("text"), None
        if r.status_code in (401, 403):
            self.state.robots.pop(origin, None)
            return None, r.status_code
        if r.status_code >= 500:
            return (known or {}).get("text"), None  # a server error: what we had, if anything
        text = r.text if r.status_code < 400 else None
        self.state.robots[origin] = {"text": text, "fetched": now, "etag": r.headers.get("etag"),
                                     "lm": r.headers.get("last-modified")}
        return text, None

    async def _read_sitemaps(self, site: Site, sitemaps: list[str]) -> None:
        """A local website's sitemaps: its pages go into the frontier (also those no link
        reaches), and what <lastmod> says lets unchanged pages be skipped without a request."""
        queue, files, budget = list(dict.fromkeys(sitemaps)), 0, site.max_pages
        while queue and files < MAX_SITEMAP_FILES:
            sm = queue.pop(0)
            if sm.endswith(".gz") or not site.robots or not site.robots.can_fetch(self.ua, sm):
                continue
            files += 1
            try:
                res = await self._fetch(site, sm, feed=True)
            except (httpx.HTTPError, UnicodeError):
                continue
            to = host_of(res.url)
            if to != site.host and self._skipped_host(to):
                self.redirects[site.host] = to  # it sends everything to another entry: an alias
                return
            if res.status != 200 or not res.body:
                continue
            children, urls = parse_sitemap(res.body)
            queue += [c["loc"] for c in children if c["loc"] not in queue]
            for u in urls:
                n = normalize_url(u["loc"])
                if not n or not (host_of(n) == site.host or self.sites.get(host_of(n)) is site):
                    continue
                when = _lastmod(u.get("date"))
                if when is not None:
                    self.lastmod[n] = when
                if budget > 0 and n not in self.seen:
                    budget -= 1
                    self.stats.sitemap_urls += 1
                    self.enqueue(n, 1, site)

    def _unchanged_by_sitemap(self, url: str, entry: dict[str, Any] | None) -> bool | None:
        """True: the sitemap says the page has not changed since it was fetched; False: it
        has; None: no word on it. Overview pages and feeds change without their lastmod
        (a new item in a list), so for them the sitemap has no say."""
        when = self.lastmod.get(url)
        if when is None or not entry or not entry.get("fetched") or entry.get("v") != EXTRACTOR_VERSION \
                or entry.get("status", 200) != 200 or entry.get("kind") in ("hub", "feed"):
            return None
        return when <= entry["fetched"]

    async def _fetch(self, site: Site, url: str, validators: dict[str, Any] | None = None,
                     feed: bool = False) -> Fetched:
        """One request at a time per host, spaced by the site's delay (the frontier hands a
        website out only when due; this also covers a feed read while processing). Sends the
        validators from the last visit, so an unchanged page answers 304."""
        headers: dict[str, str] = {}
        if validators:
            if validators.get("etag"):
                headers["If-None-Match"] = validators["etag"]
            if validators.get("lm"):
                headers["If-Modified-Since"] = validators["lm"]
        if feed:
            headers["Accept"] = FEED_ACCEPT
        async with site.lock:
            wait = site.last_fetch + site.delay - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                async with self.client.stream("GET", url, headers=headers) as r:
                    site.last_fetch = time.monotonic()
                    res = Fetched(r.status_code, str(r.url), etag=r.headers.get("etag"),
                                  last_modified=r.headers.get("last-modified"),
                                  cloudflare=r.status_code in (403, 429, 503) and (
                                      r.headers.get("cf-mitigated") == "challenge"
                                      or r.headers.get("server", "").lower() == "cloudflare"))
                    ctype = r.headers.get("content-type", "").lower()
                    ok = "html" in ctype or (feed and any(x in ctype for x in ("xml", "rss", "atom")))
                    if r.status_code != 200 or not ok:
                        if r.status_code == 200:
                            res.status = 415  # not a page we can read
                        return res
                    chunks: list[bytes] = []
                    size = 0
                    async for chunk in r.aiter_bytes():
                        size += len(chunk)
                        if size > self.c["max_bytes"]:
                            break
                        chunks.append(chunk)
                    res.body = b"".join(chunks).decode(r.encoding or "utf-8", errors="replace")
                    return res
            finally:
                site.last_fetch = time.monotonic()

    # ---- feeds --------------------------------------------------------
    async def _read_feed(self, feed_url: str, site: Site) -> None:
        """New articles show up in the feed first; queue them ahead of everything else."""
        if feed_url in self.feeds_done:
            return
        self.feeds_done.add(feed_url)
        if not await self._robots(site, feed_url):
            return
        known = self.state.feeds.get(feed_url, {})
        try:
            res = await self._fetch(site, feed_url, known, feed=True)
        except (httpx.HTTPError, UnicodeError):
            return
        self.state.feeds[feed_url] = {**known, "host": site.host, "local": site.local, "fetched": time.time(),
                                      "etag": res.etag or known.get("etag"),
                                      "lm": res.last_modified or known.get("lm"), "status": res.status}
        if res.status != 200 or not res.body:
            return
        items = parse_feed(res.body, feed_url)
        self.stats.feeds += 1
        for it in items:
            self.feed_dates[it.url] = it.published
            if host_of(it.url) == site.host or self.sites.get(host_of(it.url)) is site:
                self.enqueue(it.url, 1, site, priority=-1)

    def _other_name(self, url: str, site: Site) -> None:
        """The start page failed because its name does not fit the certificate (or does not
        exist): try the same address with or without www. That name has its own certificate,
        checked as always, and its own robots.txt."""
        site.other_name = True
        alt = other_name(url)  # the same site to the crawler: its key leaves out www.
        self.stats.other_name[url] = alt
        site.robots, site.sitemaps_read = None, False  # robots.txt and sitemaps of the other name
        site.fetched = max(0, site.fetched - 1)
        self.enqueue(alt, 0, site)

    # ---- processing ---------------------------------------------------
    async def _process(self, url: str, depth: int, site: Site) -> None:
        host = site.host
        if site.fetched >= site.max_pages or host in self.redirects:  # an alias: one redirect says enough
            return
        if site.local and not site.sitemaps_read and not self.news_only:
            # first the website's sitemaps (every crawl): which pages there are, and which changed
            site.sitemaps_read = True
            await self._robots(site, url)
            await self._read_sitemaps(site, site.sitemaps)
            if host in self.redirects:
                return
        entry = self.state.pages.get(url)
        if entry and not self.force and not self.state.due(entry, today=self.today) \
                and self._unchanged_by_sitemap(url, entry) is not False:  # changed: fetch it now
            self.stats.not_due += 1  # its documents stay as they are
            return
        if not await self._robots(site, url):
            self.stats.robots_blocked += 1
            return
        if not self.force and self._unchanged_by_sitemap(url, entry):
            self.stats.sitemap_unchanged += 1  # due, but the sitemap says it is the same: not asked
            return
        site.fetched += 1
        current = entry is not None and entry.get("v") == EXTRACTOR_VERSION
        try:
            res = await self._fetch(site, url, entry if current else None)
        except (httpx.HTTPError, UnicodeError) as exc:
            self.stats.errors += 1
            reason = failure_of(exc) if isinstance(exc, httpx.HTTPError) else "not html"
            self.stats.failures[reason] += 1
            log.debug("fetch %s failed: %s", url, exc)
            if depth == 0 and reason in ("tls-name", "dns") and not site.other_name:
                self._other_name(url, site)
            return
        now = time.time()
        if res.status == 304 and entry:
            entry["fetched"] = now
            self.state.touch(url)
            self.stats.not_modified += 1
            return
        if res.status != 200 or res.body is None:
            self.stats.failures["cloudflare" if res.cloudflare else
                                "not html" if res.status == 415 else f"http {res.status}"] += 1
        if res.status in (404, 410):
            if entry:  # the page is gone: so are its documents (unless another page has them too)
                self.state.drop_page(url)
                await self._delete(self._orphans(entry.get("docs", [])))
            return
        if res.status != 200 or res.body is None:
            if entry:
                entry.update(fetched=now, status=res.status)
                self.state.touch(url)
            return
        final_url = normalize_url(res.url) or url
        if host_of(final_url) != host and self._skipped_host(host_of(final_url)):
            # redirected to a website crawled by its own entry (bezoekvught.nl → visitvught.nl):
            # this one is an alias of it, and is not crawled as well
            self.redirects[host] = host_of(final_url)
            return
        self.stats.fetched += 1
        if host_of(final_url) != host and host_of(final_url) not in self.sites:
            self.sites[host_of(final_url)] = site  # redirect alias, e.g. vught.nl → www.vught.nl
        # parsing is CPU work: in a worker thread, so searches and gossip are answered meanwhile
        page = await asyncio.to_thread(extract, res.body, final_url, self.today,
                                       feed_date=self.feed_dates.get(url) or self.feed_dates.get(final_url))
        if page.canonical and page.canonical != final_url and page.canonical in self.seen:
            return
        self.seen.add(final_url)
        site.boiler.observe(page.main_text)

        await self._addresses(page, final_url, site)
        self._contact(page, final_url, site)
        pl = self.gaz.place(page, site.seed.point)
        if site.seed.point is None and pl.how in ("jsonld", "postcode") and site.fetched == 1:
            # the first page (usually the homepage / address) fixes the site's location;
            # later pages without their own geo evidence inherit it
            site.seed.lat, site.seed.lon = pl.lat, pl.lon
        relevant = site.local or pl.relevance >= self.c["min_relevance"]
        docs = [] if page.noindex else self._documents(page, pl, site, relevant)
        if not docs:
            self.stats.skipped_irrelevant += 1

        # links: relevant pages lead on (and so do pages with events in the region)
        if not page.nofollow and (relevant or docs) and not self.news_only:
            self._follow(page, final_url, depth, site, relevant or bool(docs), pl)
            if site.local or relevant:
                for f in page.feeds[:2]:
                    await self._read_feed(f, site)

        # remember the page; re-index only if what we extract from it changed
        digest = hashlib.sha1(json.dumps([d.get("title") + d.get("body", "") + str(d.get("date"))
                                          for d in docs], ensure_ascii=False).encode()).hexdigest()
        events = [e.end or e.start for e in page.events if e.start]
        new_entry: dict[str, Any] = {"v": EXTRACTOR_VERSION, "fetched": now, "status": 200, "etag": res.etag,
                     "lm": res.last_modified,
                     "kind": page.kind, "published": page.published, "hash": digest,
                     "last_event": max(events) if events else None,
                     "docs": entry.get("docs", []) if entry else [], "sim": entry.get("sim") if entry else None}
        self.state.put_page(url, new_entry)
        if final_url != url:
            self.state.drop_page(final_url)
        if current and entry is not None and entry.get("hash") == digest:
            self.stats.unchanged += 1
            return
        site.pending.append((url, docs, entry.get("docs", []) if entry else []))
        if site.warm or site.boiler.pages >= WARM_PAGES:
            site.warm = True
            await self._release(site)

    def _contact(self, page: Page, url: str, site: Site) -> None:
        """A local site's own phone, e-mail, address and opening hours: from its first page and
        its contact pages, where it gives its address too; the first one found counts."""
        if not site.local or not (site.fetched == 1 or CONTACT_PAGE.search(urlsplit(url).path)):
            return
        for key, value in page.contact.items():
            site.contact.setdefault(key, value)
        if page.addresses:
            site.contact.setdefault("address", page.addresses[0])

    async def _addresses(self, page: Page, url: str, site: Site) -> None:
        """Postal addresses found on a page give positions: a local site's own address (on its
        home page or contact page) becomes the site's position, and an event's venue street
        its exact spot. Addresses outside the region are not used."""
        if not self.geocoder:
            return
        if (site.local and site.seed.point is None and page.addresses
                and (site.fetched == 1 or CONTACT_PAGE.search(urlsplit(url).path))):
            for a in page.addresses[:2]:
                pt = await self.geocoder(a)
                if pt and self.gaz.point_ok(*pt):
                    site.seed.lat, site.seed.lon = pt
                    site.address = a
                    self.stats.addresses += 1
                    log.info("%s: located at its address %s", site.host, a)
                    break
        # every event at its own venue: a calendar page lists many, each with its address
        # (looked up once per address and cached, one request a second)
        asked = 0
        for ev in page.events:
            if ev.geo or not ev.street or asked >= MAX_EVENT_LOOKUPS:
                continue
            a = ", ".join(x for x in (ev.street, " ".join(x for x in (ev.postal_code, ev.locality) if x)) if x)
            asked += 1
            pt = await self.geocoder(a)
            if pt:
                ev.geo = pt
                self.stats.addresses += 1

    def _follow(self, page: Page, final_url: str, depth: int, site: Site, relevant: bool, pl: Placement) -> None:
        # scoped sites (a regional news section): only hub pages under the scope are
        # expanded within the site; the articles they link to are fetched, not expanded
        expand_site = not site.scope or urlsplit(final_url).path.startswith(site.scope)
        # an embedded page (an agenda widget) is part of this page, wherever it is hosted
        for frame in page.frames:
            fh = host_of(frame)
            if fh == site.host or self.sites.get(fh) is site:
                self.enqueue(frame, depth, site)
            elif not self._skipped_host(fh):
                existing = self.sites.get(fh)
                if existing:
                    if site.local and not existing.local:  # embedded in a local site: local too
                        existing.local = True
                        self.state.sites[fh] = {"local": True, "lat": existing.seed.lat, "lon": existing.seed.lon}
                    self.enqueue(frame, 0, existing)
                else:
                    self.add_site(SiteSeed(frame, source="embedded", local=site.local), force=True)
        for link in page.links:
            lh = host_of(link)
            if lh == site.host or self.sites.get(lh) is site:
                if expand_site:
                    self.enqueue(link, depth + 1, site)
            elif site.local and lh and not self._skipped_host(lh):
                # a crawl never leaves the website; a link elsewhere is only remembered, so
                # its operator can add that website to the list if it belongs there
                s = self.suggested.setdefault(lh, {"url": f"{urlsplit(link).scheme}://{urlsplit(link).netloc}/", "n": 0})
                s["n"] += 1

    # ---- documents ------------------------------------------------------
    def _documents(self, page: Page, pl: Placement, site: Site, relevant: bool) -> list[dict[str, Any]]:
        tags = [t for t in [site.host, pl.place, "local-site" if site.local else "mentions",
                            f"geo:{pl.how}", page.lang, *site.seed.categories] if t]
        docs: list[dict[str, Any]] = []
        for ev in page.events:
            placed = self._place_event(ev, page, pl, relevant)
            if placed is None:
                self.stats.events_elsewhere += 1
                continue
            lat, lon, place, how = placed
            # one event, one id: by its own page, not by the website entry that found it (a website
            # listed under two names, or an agenda and the event's page, give the same document)
            key = f"{ev.url or page.url}|{_norm_name(ev.name)}|{(ev.start or '')[:16]}"
            body = ev.description or (page.main_text if page.kind == "event" else "")
            if ev.venue and ev.venue not in body:
                body = f"{body}\n{ev.venue}".strip()
            docs.append({
                "id": hashlib.sha1(key.encode()).hexdigest()[:20],
                "title": ev.name[:300], "body": body[:5000], "url": ev.url or page.url,
                "tags": [t for t in [site.host, place, "event", f"geo:{how}", page.lang,
                                     ev.status or None] if t],
                "location": {"lat": round(lat, 6), "lon": round(lon, 6)} if lat is not None and lon is not None else None,
                "kind": "event", "date": ev.start, "ends": ev.end, "venue": ev.venue[:300] or None,
            })
        if not relevant or page.kind == "event":
            return docs  # a single event page is represented by its event (or by nothing)
        main = page.main_text or page.text[:3000]
        if page.kind == "hub" or len(page.events) >= 2:
            main = main[:600]  # an overview: its intro, not the list it links to
        body = main if page.description and page.description[:60] in main else \
            (page.description + "\n" + main).strip()
        kind = "news" if page.kind == "news" else "page"
        docs.append({
            "id": hashlib.sha1(page.url.encode()).hexdigest()[:20],
            "title": page.title or site.seed.name or page.url,
            "body": body[:5000],
            "url": page.url,
            "tags": tags + (["news"] if kind == "news" else []),
            "location": {"lat": round(pl.lat, 6), "lon": round(pl.lon, 6)} if pl.lat is not None and pl.lon is not None else None,
            "kind": kind, "date": page.published if kind == "news" else None,
        })
        return docs

    def _place_event(self, ev: Event, page: Page, pl: Placement,
                     page_relevant: bool) -> tuple[float | None, float | None, str | None, str] | None:
        """An event is placed by its own venue. Venues outside the region are dropped,
        so a regional agenda only contributes the events that happen here."""
        if ev.geo:
            if not self.gaz.point_ok(*ev.geo):
                return None
            return ev.geo[0], ev.geo[1], pl.place, "jsonld"
        if ev.postal_code or ev.locality or ev.venue:
            evpage = Page(page.url, title=ev.name, text=f"{ev.venue}\n{ev.locality}",
                          postal_codes=[ev.postal_code.replace(" ", "")] if ev.postal_code else [])
            epl = self.venues.place(evpage, None)
            if epl.how in ("postcode", "place", "pin", "jsonld"):
                return epl.lat, epl.lon, epl.place, epl.how
            if ev.postal_code or ev.locality:
                return None  # a known address, and it is not here
        if not page_relevant:
            return None
        return pl.lat, pl.lon, pl.place, pl.how

    async def _release(self, site: Site) -> None:
        """Hand a site's pending documents to the sink: template lines removed,
        duplicates dropped, and documents a page no longer produces deleted."""
        pending, site.pending = site.pending, []
        for url, docs, old_ids in pending:
            ids: list[str] = []
            for doc in docs:
                if doc["kind"] == "event":
                    n = len(doc["body"])
                    if self.event_body.get(doc["id"], -1) >= n:
                        continue  # same event, already indexed from a richer listing
                    self.event_body[doc["id"]] = n
                    self.stats.events += 1
                else:
                    doc["body"] = site.boiler.clean(doc["body"])
                    if len(doc["body"]) >= 200:
                        h = simhash(doc["title"] + "\n" + doc["body"])
                        dup = self.near.find(h)
                        if dup and dup != doc["id"]:
                            self.stats.duplicates += 1
                            continue
                        self.near.add(h, doc["id"])
                        if url in self.state.pages:
                            self.state.pages[url]["sim"] = h
                            self.state.touch(url)
                    if doc["kind"] == "news":
                        self.stats.news += 1
                ids.append(doc["id"])
                self.emitted.add(doc["id"])
                site.indexed += 1
                self.stats.indexed += 1
                self.batch.append(doc)
            if url in self.state.pages:
                self.state.set_docs(url, ids)
            await self._delete(self._orphans([d for d in old_ids if d not in ids]))
        if len(self.batch) >= 50:
            await self.flush()

    def _orphans(self, ids: list[str]) -> list[str]:
        """Of these documents, those no page produces any more. One event is often listed on
        several pages (the agenda, its detail page): it stays while any of them still has it."""
        ids = [d for d in ids if d not in self.emitted]
        if not ids:
            return []
        return [d for d in ids if not self.state.claimed(d)]

    async def _delete(self, ids: list[str]) -> None:
        if ids and self.deleter:
            await self.flush()  # never delete before an earlier write of the same id lands
            await self.deleter(ids)
            self.stats.removed += len(ids)

    async def flush(self) -> None:
        if self.batch:
            batch, self.batch = self.batch, []
            await self.sink(batch)

    # ---- run ----------------------------------------------------------
    async def run(self, seeds: list[SiteSeed], progress_every: float = 10.0) -> CrawlStats:
        for s in seeds:
            self.add_site(s)
        if self.news_only:
            for feed_url, f in list(self.state.feeds.items()):
                site = self.add_site(SiteSeed(feed_url, source="feed", local=f.get("local", False)),
                                     enqueue=False)
                if site:
                    await self._read_feed(feed_url, site)
        else:
            # revisit pages indexed before that are due, even if no link leads there this time
            for url, e in list(self.state.pages.items()):
                known = self.sites.get(host_of(url))
                if known and not self._in_scope(url, known):  # outside its page (indexed before, or narrowed since)
                    self.state.drop_page(url)
                    await self._delete(self._orphans(e.get("docs", [])))
                    self.stats.removed += 1
                    continue
                if e.get("docs") and (self.force or self.state.due(e, today=self.today)):
                    site = self.sites.get(host_of(url)) or self.add_site(
                        SiteSeed(url, source="known"), enqueue=False, force=True)  # part of this crawl before
                    if site:
                        self.enqueue(url, 1, site)

        async def worker() -> None:
            while True:
                url, depth, site = await self.frontier.get()
                try:
                    await self._process(url, depth, site)
                except Exception:
                    self.stats.errors += 1
                    log.exception("processing %s", url)
                finally:
                    self.frontier.done(site)

        async def progress() -> None:
            while True:
                await asyncio.sleep(progress_every)
                log.info("%s queued=%d", self.stats, self.frontier.qsize())
                await self.state.save_async()

        tasks = [asyncio.create_task(worker()) for _ in range(self.c["concurrency"])]
        tasks.append(asyncio.create_task(progress()))
        try:
            await self.frontier.idle.wait()
        finally:
            for t in tasks:
                t.cancel()
            for site in {id(s): s for s in self.sites.values()}.values():  # aliases share a Site
                if site.pending:
                    await self._release(site)
            await self.flush()
            await self.state.save_async()
        return self.stats


# ---- sinks ---------------------------------------------------------------
def node_headers() -> dict[str, str]:
    """The node's admin password (GEOFED_NODE_PASSWORD), for nodes that need a login to take documents."""
    pw = os.environ.get("GEOFED_NODE_PASSWORD")
    return {"Authorization": f"Bearer {pw}"} if pw else {}


def node_sink(node_url: str) -> Sink:
    client = httpx.AsyncClient(timeout=60, headers=node_headers())

    async def send(docs: list[dict[str, Any]]) -> None:
        r = await client.post(f"{node_url.rstrip('/')}/documents/bulk", json=docs)
        r.raise_for_status()
        log.info("indexed %d docs → %s", len(docs), r.json().get("stored"))
    return send


def node_deleter(node_url: str) -> Deleter:
    client = httpx.AsyncClient(timeout=60, headers=node_headers())

    async def delete(ids: list[str]) -> None:
        r = await client.post(f"{node_url.rstrip('/')}/documents/delete", json={"ids": ids})
        r.raise_for_status()
        log.info("removed %d docs", len(ids))
    return delete


def jsonl_sink(path: str) -> Sink:
    async def send(docs: list[dict[str, Any]]) -> None:
        with open(path, "a", encoding="utf-8") as f:
            for d in docs:
                f.write(json.dumps(d, ensure_ascii=False) + "\n")
    return send
