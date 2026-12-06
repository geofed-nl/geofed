"""One event, one result: an event listed on an agenda, on its own page and on the organiser's
website, or a website listed under two names, shows up once."""
import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from geofed.crawler.extract import extract
from geofed.node import Config, Node, merge_hits
from geofed.sites import SiteError, SiteIn, SiteManager

ROOT = Path(__file__).resolve().parent.parent


def hit(id: str, title: str, score: float, kind: str = "event", date: str | None = "2099-12-20") -> dict[str, Any]:
    return {"id": id, "title": title, "score": score, "kind": kind, "date": date}


def test_the_same_event_from_several_websites_is_one_hit() -> None:
    hits = [hit("a", "Santa Fun Run", 37.4), hit("b", "Santa Fun Run", 47.0, date="2099-12-20T12:00"),
            hit("c", "Santa fun run!", 38.6), hit("d", "Santa Fun Run", 30.0, date="2099-12-27"),
            hit("e", "Contact", 5.0, kind="page", date=None), hit("f", "Contact", 4.0, kind="page", date=None)]
    out = merge_hits(hits, "relevance", 10)
    assert [h["id"] for h in out] == ["b", "d", "e", "f"]  # the best copy; another day is another event; pages stay


def test_the_dates_in_event_schedule_win_over_a_creation_date_in_start_date() -> None:
    """visitvught.nl: startDate is when the item was made, the run itself is in eventSchedule."""
    ld: dict[str, Any] = {"@context": "https://schema.org", "@type": "Event", "name": "Santa Fun Run",
          "startDate": "2022-10-04T22:44:34+02:00", "endDate": "2099-12-21T00:00:00+01:00",
          "eventSchedule": [{"@type": "Schedule", "startDate": "2099-12-20T13:00:00"},
                            {"@type": "Schedule", "startDate": "2099-12-20T12:00:00"}]}
    html = f'<html><head><script type="application/ld+json">{json.dumps(ld)}</script></head><body></body></html>'
    ev = extract(html, "https://visit.example/agenda/1/santa-fun-run").events[0]
    assert ev.start == "2099-12-20T12:00" and ev.end == "2099-12-21T00:00"
    ld["startDate"] = "2099-12-20T12:00:00+01:00"  # a correct startDate is left alone
    html = f'<html><head><script type="application/ld+json">{json.dumps(ld)}</script></head><body></body></html>'
    assert extract(html, "https://visit.example/agenda/1/santa-fun-run").events[0].start == "2099-12-20T12:00"


RUN: dict[str, Any] = {"@context": "https://schema.org", "@type": "Event", "name": "Santa Fun Run",
       "url": "https://visit.example/agenda/1/santa-fun-run", "startDate": "2099-12-20T12:00:00+01:00",
       "location": {"@type": "Place", "name": "Strandbad", "geo": {"latitude": 51.654, "longitude": 5.2586}}}
PAGE = ('<html><head><title>Santa Fun Run</title><script type="application/ld+json">' + json.dumps(RUN) +
        '</script></head><body><h1>Santa Fun Run</h1><p>Rennen als kerstman in Vught.</p></body></html>')


def handler(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/robots.txt":
        return httpx.Response(404)
    if request.url.path == "/":
        return httpx.Response(200, text=PAGE, headers={"content-type": "text/html"})
    return httpx.Response(404)


@pytest.fixture
def node(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Node:
    monkeypatch.setenv("GEOFED_NODE_ID", "vught")
    monkeypatch.setenv("GEOFED_REGION", str(ROOT / "regions" / "vught.geojson"))
    monkeypatch.setenv("GEOFED_DATA_DIR", str(tmp_path))
    n = Node(Config())
    n.sites = SiteManager(n, n.cfg.sites_file, {"per_host_delay_s": 0, "concurrency": 2},
                          client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return n


def test_a_website_listed_under_two_names_gives_each_event_once(node: Node) -> None:
    async def go() -> None:
        node.http = httpx.AsyncClient()
        a = node.sites.add(SiteIn(url="visit.example", types=["evenementen"]))
        await node.sites.tasks[a["id"]]
        b = node.sites.add(SiteIn(url="bezoek.example", types=["evenementen"]))
        await node.sites.tasks[b["id"]]

    asyncio.run(go())
    events = [d for d in node.index.docs.values() if d.data.get("kind") == "event"]
    assert len(events) == 1 and events[0].data["url"] == RUN["url"]


def test_pages_of_another_listed_website_left_from_following_links_are_removed(node: Node) -> None:
    """Before crawls stayed on their own website, a link could bring in another website's pages."""
    async def go() -> dict[str, Any]:
        node.http = httpx.AsyncClient()
        await node.ingest([{"id": "old", "title": "Santa Fun Run", "body": "oud", "kind": "event",
                            "url": "https://ijm.example/santarun", "date": "2099-12-20"}], adopt=False)
        ijm = node.sites.add(SiteIn(url="ijm.example", crawl=False))
        zita = node.sites.add(SiteIn(url="zita.example", crawl=False))
        node.sites.get(zita["id"])["doc_ids"] = ["old"]
        node.sites.get(zita["id"])["crawl_state"] = {"pages": {"https://ijm.example/santarun": {
            "v": 1, "fetched": 0, "status": 200, "docs": ["old"]}}}
        node.sites.start(zita["id"])
        await node.sites.tasks[zita["id"]]
        return ijm

    asyncio.run(go())
    assert "old" not in node.index.docs


def test_a_website_that_redirects_to_another_in_the_list_is_an_alias_and_not_indexed(node: Node) -> None:
    fetched: list[str] = []

    def redirecting(request: httpx.Request) -> httpx.Response:
        fetched.append(f"{request.url.host}{request.url.path}")
        if request.url.host == "bezoek.example" and request.url.path != "/robots.txt":
            return httpx.Response(301, headers={"location": "https://www.visit.example" + request.url.path})
        return handler(request)
    node.sites.client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(redirecting),
                                                          follow_redirects=True)

    async def go() -> tuple[dict[str, Any], dict[str, Any], str]:
        node.http = httpx.AsyncClient()
        a = node.sites.add(SiteIn(url="visit.example", name="Visit", types=["evenementen"]))
        await node.sites.tasks[a["id"]]
        b = node.sites.add(SiteIn(url="bezoek.example", types=["evenementen"], crawl=False))
        # what an earlier crawl of it (before it was known as an alias) left attached to it
        held = node.sites.get(a["id"])["doc_ids"][0]
        node.sites._attach(node.sites.get(b["id"]), held)
        # ... and a copy the real website no longer produces (an older extractor: a date from 2022)
        await node.ingest([{"id": "stale", "title": "Santa Fun Run", "body": "oud", "kind": "event",
                            "url": RUN["url"], "date": "2022-10-04T22:44", "ends": "2099-12-21T00:00"}], adopt=False)
        node.sites._attach(node.sites.get(b["id"]), "stale")
        fetched.clear()
        node.sites.start(b["id"])
        await node.sites.tasks[b["id"]]
        node.sites.add(SiteIn(url="anders.example", crawl=False))
        return a, b, held

    a, b, held = asyncio.run(go())
    # the alias's crawl stops at the redirect (which the client follows once, as a browser would):
    # here already its sitemap's, read first
    assert fetched == ["bezoek.example/robots.txt", "bezoek.example/sitemap.xml", "www.visit.example/sitemap.xml"]
    same = {s["host"]: s for s in node.sites.list()}
    assert same["bezoek.example"]["same_as"] == [{"id": a["id"], "name": "Visit", "host": "visit.example", "how": "redirects"}]
    assert same["visit.example"]["same_as"] == [{"id": b["id"], "name": "bezoek.example", "host": "bezoek.example", "how": "redirected"}]
    assert same["anders.example"]["same_as"] == [] and same["anders.example"]["alias_of"] is None
    assert same["bezoek.example"]["state"] == "alias" and same["bezoek.example"]["alias_of"]["id"] == a["id"]
    assert same["bezoek.example"]["doc_count"] == 0 and held in node.sites.get(a["id"])["doc_ids"]  # handed over
    assert "stale" not in node.index.docs and "stale" not in node.sites.get(a["id"])["doc_ids"]  # out of date: gone
    with pytest.raises(SiteError, match="stuurt door naar visit.example"):
        node.sites.start(b["id"])
    node.sites.get(b["id"])["last_crawl"] = 0
    assert b["id"] not in node.sites.due()

    assert node.sites.get(a["id"])["redirected_from"] == ["bezoek.example"]  # the real website remembers it

    async def remove() -> None:
        await node.sites.remove(b["id"])
    asyncio.run(remove())
    assert held in node.index.docs                            # removing the alias removes nothing
    node.sites.forget("https://bezoek.example/")              # also permanently: still not suggested
    node.sites._collect(node.sites.get(a["id"]), {"bezoek.example": {"url": "https://bezoek.example/", "n": 3}})
    assert node.sites.suggestion_list() == []
    assert next(s for s in node.sites.list() if s["host"] == "visit.example")["redirected_from"] == ["bezoek.example"]


def test_a_subdomain_with_its_own_entry_is_crawled(node: Node) -> None:
    """klender.helvoirt.net next to helvoirt.net: not part of it, so not skipped."""
    async def go() -> dict[str, Any]:
        node.http = httpx.AsyncClient()
        node.sites.add(SiteIn(url="helvoirt.example", crawl=False))
        k = node.sites.add(SiteIn(url="klender.helvoirt.example", types=["evenementen"]))
        await node.sites.tasks[k["id"]]
        return node.sites.get(k["id"])

    k = asyncio.run(go())
    assert k["state"] == "done" and k["doc_ids"]


def test_a_website_under_an_excluded_domain_says_why_it_is_not_crawled(node: Node) -> None:
    async def go() -> dict[str, Any]:
        node.http = httpx.AsyncClient()
        h = node.sites.add(SiteIn(url="helvoirt.example", crawl=False))
        await node.sites.remove(h["id"])                     # excluded, with its subdomains
        k = node.sites.add(SiteIn(url="klender.helvoirt.example", types=["evenementen"]))
        await node.sites.tasks[k["id"]]
        return node.sites.get(k["id"])

    k = asyncio.run(go())
    assert k["state"] == "error" and "uitgesloten of overgeslagen" in k["error"]


def test_a_suggested_website_that_redirects_to_an_entry_becomes_its_alias(node: Node) -> None:
    """bezoekvught.nl, removed before it was ever recognised, is linked from a local website."""
    asked: list[str] = []

    def redirecting(request: httpx.Request) -> httpx.Response:
        asked.append(f"{request.method} {request.url.host}{request.url.path}")
        if request.url.host == "bezoek.example":
            return httpx.Response(301, headers={"location": "https://www.visit.example/"})
        if request.url.host == "elders.example":
            return httpx.Response(200, text="<html></html>", headers={"content-type": "text/html"})
        return handler(request)
    node.sites.client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(redirecting),
                                                          follow_redirects=True)

    async def go() -> tuple[dict[str, Any], dict[str, Any]]:
        node.http = httpx.AsyncClient()
        a = node.sites.add(SiteIn(url="visit.example", name="Visit", crawl=False))
        node.sites._collect(node.sites.get(a["id"]), {"bezoek.example": {"url": "https://bezoek.example/", "n": 3},
                                                     "elders.example": {"url": "https://elders.example/", "n": 1}})
        await node.sites._probe_suggestions("test")
        await node.sites._probe_suggestions("test")       # once per suggestion
        b = node.sites.add(SiteIn(url="bezoek.example"))   # added again anyway: an alias, not crawled
        return a, b

    a, b = asyncio.run(go())
    assert [x["host"] for x in node.sites.suggestion_list()] == ["elders.example"]
    assert node.sites.get(a["id"])["redirected_from"] == ["bezoek.example"]
    assert asked.count("HEAD bezoek.example/") == 1 and asked.count("HEAD elders.example/") == 1
    assert b["state"] == "alias" and b["alias_of"]["id"] == a["id"] and b["id"] not in node.sites.tasks
