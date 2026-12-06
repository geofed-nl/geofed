"""Website types: they steer the crawl, schedule re-crawls and show with search results."""
import asyncio
import time
from pathlib import Path

import httpx
import pytest

from geofed.node import Config, InternalQuery, Node
from geofed.sites import SiteEdit, SiteError, SiteIn, SiteManager
from geofed.sitetypes import TYPES, clean, profile


class AskedNode(Node):
    asked: list[str]  # the paths the crawl fetched


ROOT = Path(__file__).resolve().parent.parent
DEFAULTS = {"max_pages_per_site": 50, "max_depth": 3}


def test_combined_types_take_the_most_generous_setting() -> None:
    p = profile(["bedrijf", "nieuws"], DEFAULTS)
    assert p["max_pages"] == 300 and p["max_depth"] == 3 and p["every_h"] == 24
    assert p["revisit"]["news_fresh"] == 3 and p["revisit"]["page"] == 30 * 24
    assert p["focus"].search("https://x.nl/nieuws/2026/kerst") and not p["focus"].search("https://x.nl/contact")
    assert profile(["overheid", "persoonlijk"], DEFAULTS)["revisit"]["page"] == 14 * 24
    none = profile([], DEFAULTS)
    assert none["every_h"] is None and none["max_pages"] == 50 and none["focus"] is None
    assert clean(["nieuws", "overheid", "nieuws"]) == ["overheid", "nieuws"]  # fixed order, once
    with pytest.raises(ValueError):
        clean(["winkel"])
    assert set(TYPES) == {"overheid", "bedrijf", "vereniging", "nieuws", "evenementen", "persoonlijk"}


PAGES = {"/": '<html><head><title>Vereniging</title></head><body><p>Welkom</p>'
              '<a href="/over-ons">over ons</a><a href="/contact">contact</a><a href="/agenda">agenda</a></body></html>',
         "/agenda": "<html><head><title>Agenda</title></head><body><p>Activiteiten</p></body></html>",
         "/over-ons": "<html><head><title>Over ons</title></head><body><p>Wie we zijn</p></body></html>",
         "/contact": "<html><head><title>Contact</title></head><body><p>Bel ons</p></body></html>"}


@pytest.fixture
def node(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AskedNode:
    monkeypatch.setenv("GEOFED_NODE_ID", "vught")
    monkeypatch.setenv("GEOFED_REGION", str(ROOT / "regions" / "vught.geojson"))
    monkeypatch.setenv("GEOFED_DATA_DIR", str(tmp_path))
    n = AskedNode(Config())
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        body = PAGES.get(request.url.path)
        return httpx.Response(200, text=body, headers={"content-type": "text/html"}) if body else httpx.Response(404)

    n.sites = SiteManager(n, n.cfg.sites_file, {"per_host_delay_s": 0, "concurrency": 1},
                          client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    n.asked = asked
    return n


def test_types_steer_the_crawl_and_show_with_results(node: AskedNode) -> None:
    async def go() -> None:
        node.http = httpx.AsyncClient()
        with pytest.raises(SiteError):
            node.sites.add(SiteIn(url="club.example", types=["winkel"]))
        # a club with an agenda: at most 2 pages, the agenda before "over ons" and "contact"
        s = node.sites.add(SiteIn(url="club.example", types=["vereniging"], max_pages=2))
        assert s["types"] == ["vereniging"] and s["profile"]["every_h"] == 7 * 24
        await node.sites.tasks[s["id"]]
        assert [p for p in node.asked if p not in ("/robots.txt", "/sitemap.xml")] == ["/", "/agenda"]
        # its results carry the type
        res = await node.tree_search(InternalQuery(terms=["activiteiten"], k=5))
        assert res["hits"] and res["hits"][0]["site_types"] == ["vereniging"]
        # changing the type changes it at once, without crawling again
        node.sites.edit(s["id"], SiteEdit(types=["vereniging", "evenementen"]))
        res = await node.tree_search(InternalQuery(terms=["activiteiten"], k=5))
        assert res["hits"][0]["site_types"] == ["vereniging", "evenementen"]
        assert node.sites.public(node.sites.get(s["id"]))["profile"]["every_h"] == 24

    asyncio.run(go())


def test_sites_with_types_are_crawled_again_when_due(node: AskedNode) -> None:
    plain = node.sites.add(SiteIn(url="a.example", crawl=False))
    daily = node.sites.add(SiteIn(url="b.example", types=["nieuws"], crawl=False))
    monthly = node.sites.add(SiteIn(url="c.example", types=["bedrijf"], crawl=False))
    now = time.time()
    for s, ago_h in ((plain, 1000), (daily, 25), (monthly, 25)):
        node.sites.get(s["id"])["last_crawl"] = now - ago_h * 3600
    assert node.sites.due(now) == [daily["id"]]          # untyped: only by hand
    node.sites.get(monthly["id"])["last_crawl"] = now - 31 * 24 * 3600
    assert set(node.sites.due(now)) == {daily["id"], monthly["id"]}
    # removed and put back: the types come back too
    asyncio.run(node.sites.remove(daily["id"]))
    back = node.sites.include("https://b.example/")["site"]
    assert back["types"] == ["nieuws"]
