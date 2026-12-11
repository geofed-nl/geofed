"""A local website limited to a page (a chain's branch: aviavollenhoven.nl/tankstations/
avia-xpress-boxtel/) is crawled there only: that page and what is under it, never the rest of
the chain's website, also not through its menu. Pages indexed before outside it go."""
import asyncio
from pathlib import Path

import httpx
import pytest

from geofed.node import Config, Node
from geofed.sites import SiteEdit, SiteIn, SiteManager

ROOT = Path(__file__).resolve().parent.parent
MENU = '<a href="/">Home</a><a href="/brandstof/">Brandstof</a><a href="/tankstations/boxtel/">Boxtel</a>'
PAGES = {
    "/": f"<html><body><h1>Keten</h1><p>Tanken in heel Nederland.</p>{MENU}</body></html>",
    "/brandstof/": f"<html><body><h1>Brandstof</h1><p>Diesel en benzine.</p>{MENU}</body></html>",
    "/tankstations/boxtel/": f'<html><body><h1>Tankstation Boxtel</h1><p>Baandervrouwenlaan 50, Boxtel.</p>{MENU}'
                             '<a href="/tankstations/boxtel/wasstraat/">Wasstraat</a></body></html>',
    "/tankstations/boxtel/wasstraat/": f"<html><body><h1>Wasstraat Boxtel</h1><p>Wassen.</p>{MENU}</body></html>",
}


@pytest.fixture
def node(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Node:
    monkeypatch.setenv("GEOFED_NODE_ID", "vught")
    monkeypatch.setenv("GEOFED_REGION", str(ROOT / "regions" / "vught.geojson"))
    monkeypatch.setenv("GEOFED_DATA_DIR", str(tmp_path))
    n = Node(Config())
    asked: list[str] = []

    def handler(r: httpx.Request) -> httpx.Response:
        asked.append(r.url.path)
        body = PAGES.get(r.url.path)
        return httpx.Response(200, text=body, headers={"content-type": "text/html"}) if body else httpx.Response(404)
    n.sites = SiteManager(n, n.cfg.sites_file, {"per_host_delay_s": 0, "concurrency": 1},
                          client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    n.asked = asked  # type: ignore[attr-defined]
    return n


def pages(node: Node, sid: str) -> set[str]:
    return {str(d.data.get("url")).split("keten.example", 1)[1] for d in node.sites._docs(list(node.sites.get(sid)["doc_ids"]))}


def test_a_branch_page_is_crawled_without_the_rest_of_the_website(node: Node) -> None:
    async def go() -> None:
        node.http = httpx.AsyncClient()
        s = node.sites.add(SiteIn(url="keten.example/tankstations/boxtel/", scope="/tankstations/boxtel/"))
        await node.sites.tasks[s["id"]]
        asked = [p for p in node.asked if p not in ("/robots.txt", "/sitemap.xml")]  # type: ignore[attr-defined]
        assert asked == ["/tankstations/boxtel/", "/tankstations/boxtel/wasstraat/"]
        assert pages(node, s["id"]) == {"/tankstations/boxtel/", "/tankstations/boxtel/wasstraat/"}

    asyncio.run(go())


def test_pages_indexed_before_outside_the_page_go(node: Node) -> None:
    async def go() -> None:
        node.http = httpx.AsyncClient()
        s = node.sites.add(SiteIn(url="keten.example/tankstations/boxtel/"))  # the whole website, at first
        await node.sites.tasks[s["id"]]
        assert "/brandstof/" in pages(node, s["id"])
        node.sites.edit(s["id"], SiteEdit(scope="/tankstations/boxtel/"))
        node.sites.start(s["id"])
        await node.sites.tasks[s["id"]]
        assert pages(node, s["id"]) == {"/tankstations/boxtel/", "/tankstations/boxtel/wasstraat/"}
        assert node.sites.public(node.sites.get(s["id"]))["doc_count"] == 2

    asyncio.run(go())
