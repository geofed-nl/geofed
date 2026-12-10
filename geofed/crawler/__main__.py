"""geofed crawler CLI.

  python -m geofed.crawler boundary crawl/vught.json        # exact municipal boundary → region file
  python -m geofed.crawler discover crawl/vught.json        # list the region's websites (OSM + Wikidata + seeds)
  python -m geofed.crawler crawl crawl/vught.json --node http://127.0.0.1:8004
  python -m geofed.crawler crawl crawl/vught.json --out vught-docs.jsonl   # dry run, no node
  python -m geofed.crawler news crawl/vught.json --node http://127.0.0.1:8004   # new articles from feeds

Recrawls are incremental: what each page produced is kept in <config>.state.sqlite, unchanged
pages are not downloaded or re-indexed again, and pages that disappeared are removed.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx

from ..geo import Region
from .crawl import Crawler, jsonl_sink, node_deleter, node_headers, node_sink
from .state import CrawlState
from .discover import discover, fetch_boundary, load_seeds, save_seeds
from .geoparse import Gazetteer


def main(argv: list[str] | None = None, prog: str = "python -m geofed.crawler") -> None:
    ap = argparse.ArgumentParser(prog=prog)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("boundary", help="download the region boundary from OpenStreetMap")
    b.add_argument("config")
    b.add_argument("--out", help="default: region_file from the config")
    d = sub.add_parser("discover", help="find websites located in the region")
    d.add_argument("config")
    d.add_argument("--out", help="default: <config>.seeds.json")
    c = sub.add_parser("crawl", help="discover + crawl + index")
    c.add_argument("config")
    c.add_argument("--seeds", help="use a seeds file from `discover` instead of discovering again")
    c.add_argument("--node", help="URL of the crawl node this config belongs to (not a province: "
                                  "each crawl node crawls for itself)")
    c.add_argument("--out", help="write documents to a JSONL file instead")
    c.add_argument("--max-sites", type=int)
    c.add_argument("--max-pages", type=int, help="pages per site")
    c.add_argument("--full", action="store_true",
                   help="revisit every known page now (still skips unchanged ones cheaply)")
    c.add_argument("--state", help="default: <config>.state.sqlite (a .state.json of before is taken "
                                   "over once); 'none' for a stateless crawl")
    n = sub.add_parser("news", help="read the RSS/Atom feeds found so far and index new articles")
    n.add_argument("config")
    n.add_argument("--node")
    n.add_argument("--out")
    n.add_argument("--state", help="default: <config>.state.sqlite")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    cfg = json.loads(Path(a.config).read_text(encoding="utf-8"))
    region_file = Path(cfg["region_file"])

    if a.cmd == "boundary":
        feat = fetch_boundary(cfg, cfg["crawl"]["user_agent"])
        out = Path(a.out or region_file)
        out.write_text(json.dumps(feat), encoding="utf-8")
        r = Region(feat)
        print(f"wrote {out}: {r.bbox.to_list()} ({sum(len(p[0]) for p in r.polygons)} vertices)")
        print("restart the node that uses this region so the federation picks it up")
        return

    region = Region(json.loads(region_file.read_text(encoding="utf-8")))
    if "APPROXIMATE" in json.dumps(region.geojson.get("properties", {})):
        logging.warning("%s is an approximate outline — run the `boundary` command first", region_file)

    if a.cmd == "discover":
        seeds = discover(cfg, region, log=logging.info)
        out = a.out or str(Path(a.config).with_suffix(".seeds.json"))
        save_seeds(seeds, out)
        print(f"wrote {len(seeds)} sites to {out}")
        print("by source:", dict(Counter(s.source for s in seeds)))
        return

    if not (a.node or a.out):
        ap.error(f"{a.cmd} needs --node or --out")
    if a.node:
        problem = check_node(a.node, cfg.get("name"))
        if problem:
            ap.error(problem)
        ua = node_user_agent(a.node)
        if ua:  # crawl as the node's owner set it on the node's settings page
            cfg["crawl"]["user_agent"] = ua
        print(f"user agent: {cfg['crawl']['user_agent']}")
    state_path = a.state or str(Path(a.config).with_suffix(".state.json"))
    state = CrawlState(None if state_path == "none" else state_path,
                       revisit_hours=cfg["crawl"].get("revisit_hours"))
    gaz = Gazetteer(cfg["gazetteer"], region)
    sink = node_sink(a.node) if a.node else jsonl_sink(a.out)
    deleter = node_deleter(a.node) if a.node else None
    geocoder = node_geocoder(a.node) if a.node else None  # addresses found → spots, via the node

    if a.cmd == "news":
        # feeds listed in the config (e.g. a regional news site) plus those found while crawling
        for f in cfg.get("news", {}).get("feeds", []):
            state.feeds.setdefault(f, {"local": False})
        if not state.feeds:
            print("no feeds known yet: run `crawl` first, or list feeds under news.feeds in the config")
            return
        crawler = Crawler(cfg, gaz, sink, deleter=deleter, state=state, news_only=True, geocoder=geocoder)
        stats = asyncio.run(crawler.run([]))
        print(f"done: {stats.feeds} feeds read, {stats.news} new or changed articles, "
              f"{stats.not_modified + stats.unchanged + stats.not_due} already known")
        return

    if a.max_sites:
        cfg["crawl"]["max_sites"] = a.max_sites
    if a.max_pages:
        cfg["crawl"]["max_pages_per_site"] = a.max_pages
    seeds = load_seeds(a.seeds) if a.seeds else discover(cfg, region, log=logging.info)
    crawler = Crawler(cfg, gaz, sink, deleter=deleter, state=state, force=a.full, geocoder=geocoder)
    try:
        stats = asyncio.run(crawler.run(seeds))
    except KeyboardInterrupt:
        crawler.state.save()  # what was done until now
        print(f"stopped; progress saved to {state.path}")
        stats = crawler.stats
    print("done:", stats)
    top = sorted({id(s): s for s in crawler.sites.values()}.values(), key=lambda s: -s.indexed)[:15]
    for s in top:
        print(f"  {s.indexed:4d} pages  {'local ' if s.local else 'mention'}  {s.host}")


def check_node(url: str, node_id: str | None) -> str | None:
    """A crawl indexes into the crawl node it is for, and only that one.
    Returns what is wrong, or None. A province (aggregator) node never takes documents."""
    try:
        h = httpx.get(f"{url.rstrip('/')}/health", timeout=10).json()
    except (httpx.HTTPError, ValueError) as exc:
        return f"cannot reach the node at {url}: {exc}"
    if h.get("type") == "aggregator":
        return (f"{h['id']!r} at {url} is an aggregator (a province or the country): it holds no "
                f"documents and does not crawl for the crawl nodes below it. Use the crawl node "
                f"{node_id or '…'} instead")
    if node_id and h.get("id") != node_id:
        return (f"this config is for crawl node {node_id!r}, but the node at {url} is {h.get('id')!r}; "
                "each crawl node crawls into its own index")
    s: dict[str, Any]
    try:
        s = httpx.get(f"{url.rstrip('/')}/admin/session", headers=node_headers(), timeout=10).json()
    except (httpx.HTTPError, ValueError):
        s = {}
    if s.get("required") and not s.get("logged_in"):
        return (f"the node at {url} needs its admin password to take documents: set GEOFED_NODE_PASSWORD "
                "in the environment (e.g. read -s GEOFED_NODE_PASSWORD; export GEOFED_NODE_PASSWORD)")
    return None


def node_geocoder(url: str) -> Callable[[str], Awaitable[tuple[float, float] | None]]:
    """Postal addresses found while crawling → spots, looked up by the node (which caches them)."""
    async def locate(address: str) -> tuple[float, float] | None:
        try:
            async with httpx.AsyncClient(timeout=20, headers=node_headers()) as c:
                r = (await c.get(f"{url.rstrip('/')}/geo/search", params={"q": address})).json()
        except (httpx.HTTPError, ValueError):
            return None
        hits: list[dict[str, Any]] = r.get("results") or []
        return (hits[0]["lat"], hits[0]["lon"]) if hits else None
    return locate


def node_user_agent(url: str) -> str | None:
    """The User-Agent configured on the node (its owner's contact details), if any."""
    try:
        s = httpx.get(f"{url.rstrip('/')}/settings", timeout=10).json()
    except (httpx.HTTPError, ValueError):
        return None
    return s.get("effective_user_agent") if s.get("user_agent_source") != "config" else None


if __name__ == "__main__":
    main()
