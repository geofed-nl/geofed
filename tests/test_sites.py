"""The crawl list of a crawl node: one list, every entry added, edited, crawled and removed alike."""
import asyncio
import json
from pathlib import Path
from collections.abc import Callable, Coroutine
from typing import Any, NoReturn

import httpx
import pytest

from geofed.geo import Region
from geofed.index import Doc
from geofed.node import Config, Node
from geofed.sites import SiteEdit, SiteError, SiteIn, SiteManager

ROOT = Path(__file__).resolve().parent.parent

PAGES = {
    "/": "<html><head><title>Vught.nu</title></head><body><p>Nieuws</p>"
         '<a href="/a">a</a><a href="/b">b</a><a href="https://elders.example/">elders</a>'
         # coordinates in Amsterdam: outside the region, so the pin must win
         '<script type="application/ld+json">{"geo":{"latitude":52.37,"longitude":4.9}}</script></body></html>',
    "/a": "<html><head><title>A</title></head><body><p>Agenda, geen plaatsnaam</p></body></html>",
    "/b": "<html><head><title>B</title></head><body><p>Bezoek ons"
          '<meta name="geo.position" content="51.6317;5.2306"></p></body></html>',  # Helvoirt: inside
}


def handler(request: httpx.Request) -> httpx.Response:
    if request.url.host != "www.vught.example":
        return httpx.Response(500, text="crawled outside the site")
    if request.url.path == "/robots.txt":
        return httpx.Response(404)
    body = PAGES.get(request.url.path)
    return httpx.Response(200, text=body, headers={"content-type": "text/html"}) if body else httpx.Response(404)


@pytest.fixture
def node(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Node:
    monkeypatch.setenv("GEOFED_NODE_ID", "vught")
    monkeypatch.setenv("GEOFED_REGION", str(ROOT / "regions" / "vught.geojson"))
    monkeypatch.setenv("GEOFED_DATA_DIR", str(tmp_path))
    n = Node(Config())
    n.sites = SiteManager(n, n.cfg.sites_file, {"per_host_delay_s": 0, "concurrency": 2},
                          client_factory=lambda: httpx.AsyncClient(
                              transport=httpx.MockTransport(handler), follow_redirects=True))
    return n


def docs_of(node: Node) -> dict[str, Doc]:
    return {d.data["url"]: d for d in node.index.docs.values()}


def test_a_local_site_without_a_known_position_is_about_the_whole_region(node: Node) -> None:
    async def go() -> dict[str, Any]:
        node.http = httpx.AsyncClient()
        s = node.sites.add(SiteIn(url="www.vught.example", name="Vught.nu"))
        await node.sites.tasks[s["id"]]
        return node.sites.get(s["id"])

    site = asyncio.run(go())
    assert site["state"] == "done" and site["url"] == "https://www.vught.example/"
    docs = docs_of(node)
    assert set(docs) == {"https://www.vught.example/", "https://www.vught.example/a", "https://www.vught.example/b"}
    home, a, b = (docs[f"https://www.vught.example/{x}"] for x in ("", "a", "b"))
    # no clear position (Amsterdam coords ignored, no pin): about the whole region, not its centre
    assert not home.has_location and home.data["location"] is None
    assert "geo:area" in home.data["tags"] and "local-site" in home.data["tags"] and not a.has_location
    assert (b.lat, b.lon) == (51.6317, 5.2306) and "geo:jsonld" in b.data["tags"]  # own coords inside region kept
    # one page with coordinates does not make them the website's address
    assert site["lat"] is None and not site["pinned"]
    assert all(d.owner == "vught" for d in node.index.docs.values())
    assert len(site["doc_ids"]) == 3


def test_validation_recrawl_and_remove(node: Node) -> None:
    async def go() -> None:
        node.http = httpx.AsyncClient()
        with pytest.raises(SiteError, match="outside the region"):
            node.sites.add(SiteIn(url="https://x.example/", lat=52.37, lon=4.9))  # Amsterdam
        with pytest.raises(SiteError, match="not a crawlable"):
            node.sites.add(SiteIn(url="ftp://x.example/"))
        s = node.sites.add(SiteIn(url="https://www.vught.example/", lat=51.65, lon=5.29))
        with pytest.raises(SiteError, match="already"):
            node.sites.add(SiteIn(url="https://www.vught.example"))
        await node.sites.tasks[s["id"]]
        assert docs_of(node)["https://www.vught.example/a"].lat == 51.65  # explicit pin

        # page /a disappears → a re-crawl removes it from the index
        del PAGES["/a"]
        try:
            node.sites.start(s["id"])
            await node.sites.tasks[s["id"]]
        finally:
            PAGES["/a"] = "<html><head><title>A</title></head><body><p>Agenda</p></body></html>"
        assert "https://www.vught.example/a" not in docs_of(node)
        assert len(node.sites.get(s["id"])["doc_ids"]) == 2

        # the list survives a restart
        reloaded = SiteManager(node, node.cfg.sites_file)
        assert [x["url"] for x in reloaded.list()] == ["https://www.vught.example/"]

        r = await node.sites.remove(s["id"])
        assert r["docs_removed"] == 2 and not node.index.docs
        saved = node.sites.stored()  # what the node database holds
        assert saved["sites"] == [] and [e["url"] for e in saved["excluded"]] == ["https://www.vught.example/"]
        # adding it again lifts the exclusion
        node.sites.add(SiteIn(url="www.vught.example", crawl=False))
        assert node.sites.excluded == []

    asyncio.run(go())


def test_one_list_config_seeds_crawled_sites_and_hand_added_alike(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tmp_path / "vught.json"
    cfg.write_text(json.dumps({"name": "vught", "region_file": str(ROOT / "regions" / "vught.geojson"),
                               "seeds": [{"url": "https://www.vught.example/", "local": True, "note": "gemeente"},
                                         {"url": "https://nieuws.example/", "max_pages": 5}],
                               "gazetteer": {"places": {"Vught": [51.655, 5.29]}, "postcodes": {"5261": "Vught"}},
                               "crawl": {"per_host_delay_s": 0}}))
    for k, v in {"GEOFED_NODE_ID": "vught", "GEOFED_REGION": str(ROOT / "regions" / "vught.geojson"),
                 "GEOFED_DATA_DIR": str(tmp_path / "data"), "GEOFED_CRAWL_CONFIG": str(cfg)}.items():
        monkeypatch.setenv(k, v)
    node = Node(Config())
    node.sites.client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)
    by_url = lambda: {s["url"]: s for s in node.sites.list()}

    # the config's seeds are copied into the list, with their settings, not crawled yet
    seeds = by_url()
    assert seeds["https://www.vught.example/"]["local"] and seeds["https://www.vught.example/"]["state"] == "new"
    assert not seeds["https://nieuws.example/"]["local"] and seeds["https://nieuws.example/"]["max_pages"] == 5
    assert all("source" not in s for s in seeds.values())

    async def go() -> None:
        # documents from the command-line crawler, for a website not in the list, join the same list
        club = [{"id": f"c{i}", "title": f"Club {i}", "url": f"https://www.club.example/p{i}",
                 "tags": ["club.example", "local-site"], "location": {"lat": 51.65, "lon": 5.3}} for i in range(3)]
        r = await node.ingest(club)
        assert r["stored"] == {"vught": 3}
        site = by_url()["https://www.club.example/"]
        assert site["doc_count"] == 3 and site["state"] == "done"

        # removing any entry deletes its documents and keeps it out
        r = await node.sites.remove(site["id"])
        assert r == {"removed": site["id"], "docs_removed": 3}
        assert not any(i in node.index.docs for i in ("c0", "c1", "c2"))
        assert (await node.ingest(club[:1]))["rejected"] == {"c0": "excluded"}
        node.sites.include("https://www.club.example/")
        assert (await node.ingest(club[:1]))["stored"] == {"vught": 1}

        # a removed config seed stays removed: the config is not read again
        news = by_url()["https://nieuws.example/"]
        await node.sites.remove(news["id"])
        node.sites.sync()
        assert "https://nieuws.example/" not in by_url()

        # every entry can be edited
        vught = by_url()["https://www.vught.example/"]
        with pytest.raises(SiteError, match="outside the region"):
            node.sites.edit(vught["id"], SiteEdit(lat=52.37, lon=4.9))
        e = node.sites.edit(vught["id"], SiteEdit(name="Gemeente", max_pages=10, lat=51.65, lon=5.29))
        assert (e["name"], e["max_pages"], e["pinned"], e["local"]) == ("Gemeente", 10, True, True)

        # crawl the whole list
        assert node.sites.start_all()["started"] == len(node.sites.sites)
        await asyncio.gather(*node.sites.tasks.values())
        s = node.sites.get(vught["id"])
        assert s["state"] == "done" and len(s["doc_ids"]) == 3
        assert node.index.docs[s["doc_ids"][0]].data["location"] is not None

        # it all survives a restart, the removed seed included
        again = SiteManager(node, node.cfg.sites_file)
        again.sync()
        assert set(x["url"] for x in again.list()) == {"https://www.vught.example/", "https://www.club.example/"}

    asyncio.run(go())


def test_a_site_that_refuses_the_crawler_says_so(node: Node) -> None:
    """A firewall answering 403 to everything is reported as such, not as a robots.txt rule."""
    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="<html><body>The request is blocked.</body></html>")

    node.sites.client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(refuse))

    async def go() -> dict[str, Any]:
        node.http = httpx.AsyncClient()
        s = node.sites.add(SiteIn(url="www.vught.example"))
        await node.sites.tasks[s["id"]]
        return node.sites.get(s["id"])

    site = asyncio.run(go())
    assert site["state"] == "error" and "weigert de crawler" in site["error"]
    assert not node.index.docs


WEB = {  # a regional site linking out to two other websites
    ("regio.example", "/"): '<html><head><title>Nieuws uit Vught</title></head><body><p>Vught en omgeving</p>'
                            '<a href="https://ander.example/kermis">kermis</a><a href="https://ander.example/amsterdam">elders</a>'
                            '<a href="https://www.vught.example/">gemeente</a></body></html>',
    ("ander.example", "/kermis"): "<html><head><title>Kermis in Vught</title></head><body><p>De kermis in Vught: "
                                  "Vught viert feest op het Marktveld in Vught.</p></body></html>",
    ("ander.example", "/amsterdam"): "<html><head><title>Grachten</title></head><body><p>Een rondvaart door Amsterdam.</p></body></html>",
}


def web(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/robots.txt":
        return httpx.Response(404)
    if request.url.host == "www.vught.example":
        return httpx.Response(500, text="has its own entry: must be left alone")
    body = WEB.get((request.url.host, request.url.path))
    return httpx.Response(200, text=body, headers={"content-type": "text/html"}) if body else httpx.Response(404)


def test_ticked_stays_on_the_website(node: Node) -> None:
    node.sites.client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(web))

    async def go() -> dict[str, Any]:
        node.http = httpx.AsyncClient()
        s = node.sites.add(SiteIn(url="regio.example"))  # ticked: the default
        await node.sites.tasks[s["id"]]
        return node.sites.get(s["id"])

    s = asyncio.run(go())
    assert {node.index.docs[i].data["url"] for i in s["doc_ids"]} == {"https://regio.example/"}


ADDR = {  # a website whose home page says where it is
    "/": '<html><head><title>Bakkerij</title><script type="application/ld+json">'
         '{"@type":"Bakery","geo":{"latitude":51.6601,"longitude":5.2952}}</script></head>'
         '<body><p>Brood</p><a href="/taart">taart</a></body></html>',
    "/taart": "<html><head><title>Taart</title></head><body><p>Taarten op bestelling</p></body></html>",
}


def addr(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/robots.txt":
        return httpx.Response(404)
    body = ADDR.get(request.url.path)
    return httpx.Response(200, text=body, headers={"content-type": "text/html"}) if body else httpx.Response(404)


def test_a_position_comes_only_from_a_pin_or_the_websites_own_address(node: Node) -> None:
    node.sites.client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(addr))

    async def go() -> None:
        node.http = httpx.AsyncClient()
        s = node.sites.add(SiteIn(url="bakker.example"))
        await node.sites.tasks[s["id"]]
        found = node.sites.get(s["id"])
        docs = {node.index.docs[i].data["url"]: node.index.docs[i] for i in found["doc_ids"]}
        # the home page's address is the website's position, and its other pages inherit it
        assert (found["lat"], found["lon"]) == (51.6601, 5.2952) and not found["pinned"]
        assert (docs["https://bakker.example/taart"].lat, docs["https://bakker.example/taart"].lon) == (51.6601, 5.2952)

        # a pin wins for pages without their own coordinates
        node.sites.edit(s["id"], SiteEdit(lat=51.64, lon=5.30))
        node.sites.start(s["id"])
        await node.sites.tasks[s["id"]]
        taart = next(node.index.docs[i] for i in node.sites.get(s["id"])["doc_ids"]
                     if node.index.docs[i].data["url"].endswith("/taart"))
        assert (taart.lat, taart.lon) == (51.64, 5.30)

    asyncio.run(go())


def test_pages_about_the_whole_region_pass_an_area_filter_that_meets_it(node: Node) -> None:
    from geofed.node import InternalQuery
    node.index.put({"id": "a", "title": "Kermis", "body": "kermis", "location": None, "tags": ["geo:area"]}, "vught")

    async def go() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        inside = await node.tree_search(InternalQuery(terms=["kermis"], bbox=[5.2, 51.6, 5.4, 51.7]))
        elsewhere = await node.tree_search(InternalQuery(terms=["kermis"], bbox=[4.8, 52.3, 4.95, 52.4]))
        return inside["hits"], elsewhere["hits"]

    inside, elsewhere = asyncio.run(go())
    assert [h["area"] for h in inside] == ["vught"] and elsewhere == []


def test_old_pages_put_at_the_centre_become_about_the_whole_region(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in {"GEOFED_NODE_ID": "vught", "GEOFED_REGION": str(ROOT / "regions" / "vught.geojson"),
                 "GEOFED_DATA_DIR": str(tmp_path)}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("GEOFED_CRAWL_CONFIG", raising=False)
    n = Node(Config())
    sites_file = n.cfg.sites_file
    assert sites_file is not None
    c = n.cfg.region.centroid()
    n.index.put({"id": "p", "title": "x", "url": "https://oud.example/", "tags": ["oud.example", "geo:pin"],
                 "location": {"lat": c[0], "lon": c[1]}}, "vught")
    n.index.put({"id": "q", "title": "y", "url": "https://oud.example/q", "tags": ["oud.example", "geo:jsonld"],
                 "location": {"lat": 51.6317, "lon": 5.2306}}, "vught")
    # a sites.json from before, with an unpinned entry at the centre
    Path(sites_file).write_text(json.dumps({"sites": [{
        "id": "s1", "url": "https://oud.example/", "host": "oud.example", "name": "", "local": True,
        "lat": c[0], "lon": c[1], "pinned": False, "located": True, "max_pages": None, "scope": None,
        "added": 0, "state": "done", "doc_ids": ["p", "q"]}], "excluded": [], "config_imported": True}))
    n.sites = SiteManager(n, sites_file)
    n.sites.sync()
    assert n.index.docs["p"].data["location"] is None and "geo:area" in n.index.docs["p"].data["tags"]
    assert n.index.docs["q"].lat == 51.6317                   # its own coordinates stay
    assert n.sites.get("s1")["lat"] is None                   # one page with coordinates is not the address
    assert n.sites.stored()["area_version"] == 1
    assert (Path(sites_file).parent / "sites.json.imported").exists()   # taken over once


FOUND = {
    "/": '<html><head><title>Muziekschool</title>'
         '<script type="application/ld+json">{"@type":"Event","name":"Kerstconcert","startDate":"2099-12-20T20:00",'
         '"location":{"@type":"Place","name":"De Speeldoos","address":{"streetAddress":"Markt 3","postalCode":"5261 EH","addressLocality":"Vught"}}}</script>'
         '</head><body><p>Les voor iedereen</p><a href="/lessen">lessen</a>'
         '<footer><address>Taalstraat 1<br>5261 BD Vught</address></footer></body></html>',
    "/lessen": "<html><head><title>Lessen</title></head><body><p>Piano en gitaar</p></body></html>",
}
SPOTS = {"Taalstraat 1, 5261 BD Vught": (51.6603, 5.2997), "Markt 3, 5261 EH Vught": (51.6558, 5.2936)}


def found(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/robots.txt":
        return httpx.Response(404)
    body = FOUND.get(request.url.path)
    return httpx.Response(200, text=body, headers={"content-type": "text/html"}) if body else httpx.Response(404)


def test_an_address_found_while_crawling_gives_the_location(node: Node) -> None:
    node.sites.client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(found))
    asked: list[str] = []

    async def locate(address: str, region: Region) -> tuple[float, float] | None:
        asked.append(address)
        return SPOTS.get(address)
    node.geocoder.locate = locate

    async def go() -> dict[str, Any]:
        node.http = httpx.AsyncClient()
        s = node.sites.add(SiteIn(url="muziek.example"))
        await node.sites.tasks[s["id"]]
        return node.sites.get(s["id"])

    s = asyncio.run(go())
    assert s["address"] == "Taalstraat 1, 5261 BD Vught" and (s["lat"], s["lon"]) == (51.6603, 5.2997)
    docs = {node.index.docs[i].data.get("title"): node.index.docs[i] for i in s["doc_ids"]}
    assert (docs["Lessen"].lat, docs["Lessen"].lon) == (51.6603, 5.2997)            # the site's pages follow its address
    assert (docs["Kerstconcert"].lat, docs["Kerstconcert"].lon) == (51.6558, 5.2936)  # the event: its venue's street
    assert set(asked) == set(SPOTS)


def test_an_address_outside_the_region_is_not_used(node: Node) -> None:
    node.sites.client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(found))

    async def locate(address: str, region: Region) -> tuple[float, float] | None:
        return (52.37, 4.90)  # Amsterdam
    node.geocoder.locate = locate

    async def go() -> dict[str, Any]:
        node.http = httpx.AsyncClient()
        s = node.sites.add(SiteIn(url="muziek.example"))
        await node.sites.tasks[s["id"]]
        return node.sites.get(s["id"])

    s = asyncio.run(go())
    assert s["lat"] is None and not s.get("address")


def test_excluded_sites_can_be_allowed_back_or_forgotten(node: Node) -> None:
    async def go() -> None:
        node.http = httpx.AsyncClient()
        a = node.sites.add(SiteIn(url="een.example", name="Een", local=False, max_pages=7, lat=51.65, lon=5.29, crawl=False))
        b = node.sites.add(SiteIn(url="twee.example", crawl=False))
        node.sites.sites[a["id"]].update(state="error", error="ConnectError: geen verbinding")
        await node.sites.remove(a["id"]); await node.sites.remove(b["id"])
        assert {e["url"] for e in node.sites.excluded} == {"https://een.example/", "https://twee.example/"}
        # the crawl error sticks to the removed site
        assert {e["url"]: e["error"] for e in node.sites.excluded}["https://een.example/"] == "ConnectError: geen verbinding"

        # weer toestaan: back in the list, as it was (not crawled yet)
        back = node.sites.include("https://een.example/")["site"]
        assert (back["name"], back["local"], back["max_pages"], back["pinned"], back["lat"], back["state"]) == \
               ("Een", False, 7, True, 51.65, "new")
        assert back["error"] == "ConnectError: geen verbinding"  # until its next crawl

        # definitief verwijderen: no longer listed, no longer blocked
        node.sites.forget("https://twee.example/")
        assert node.sites.excluded == [] and "https://twee.example/" not in {s["url"] for s in node.sites.list()}
        assert not node.sites.is_excluded("https://twee.example/pagina")
        with pytest.raises(KeyError):
            node.sites.forget("https://twee.example/")

    asyncio.run(go())


def test_every_event_on_a_calendar_page_gets_its_own_venue(node: Node) -> None:
    """A calendar (The Events Calendar, as on klender.helvoirt.net): each event's venue address is looked up."""
    venues = [(f"Straat {i}", "5268 AA", "Helvoirt", (round(51.630 + i / 10000, 4), 5.230)) for i in range(15)]
    venues.append(("De Lind 79A", "5061 HV", "Oisterwijk", (51.58, 5.19)))  # outside the region: dropped
    events = [{"@context": "https://schema.org", "@type": "Event", "name": f"Activiteit {i}",
               "startDate": f"2099-12-{i + 1:02d}T19:30:00+01:00",
               "location": {"@type": "Place", "name": f"Zaal {i}", "address": {
                   "@type": "PostalAddress", "streetAddress": street, "postalCode": pc, "addressLocality": town}}}
              for i, (street, pc, town, _) in enumerate(venues)]
    page = ("<html><head><title>Klender</title><script type=\"application/ld+json\">" + json.dumps(events) +
            "</script></head><body><h1>Evenementen</h1><p>Agenda Helvoirt</p></body></html>")
    spots = {f"{street}, {pc} {town}": pt for street, pc, town, pt in venues}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, text=page, headers={"content-type": "text/html"}) if request.url.path == "/" \
            else httpx.Response(404)
    node.sites.client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def locate(address: str, region: Region) -> tuple[float, float] | None:
        pt = spots.get(address)
        return pt if pt and region.contains(*pt) else None
    node.geocoder.locate = locate

    async def go() -> dict[str, Any]:
        node.http = httpx.AsyncClient()
        s = node.sites.add(SiteIn(url="klender.example", profiles=["events"]))
        await node.sites.tasks[s["id"]]
        return node.sites.get(s["id"])

    s = asyncio.run(go())
    evs = {d.data["title"]: d for d in (node.index.docs[i] for i in s["doc_ids"]) if d.data.get("kind") == "event"}
    assert len(evs) == 15 and "Activiteit 15" not in evs          # Oisterwijk is not Vught
    for i in range(15):
        assert (evs[f"Activiteit {i}"].lat, evs[f"Activiteit {i}"].lon) == venues[i][3]


def test_crawl_states_move_from_sites_json_to_the_store_and_go_with_their_website(node: Node, tmp_path: Path) -> None:
    async def go() -> str:
        node.http = httpx.AsyncClient()
        s = node.sites.add(SiteIn(url="www.vught.example", name="Vught.nu"))
        await node.sites.tasks[s["id"]]
        return s["id"]

    sid = asyncio.run(go())
    assert "crawl_state" not in node.sites.stored()["sites"][0]
    stored = node.sites.crawl_store.load(sid)["pages"]
    assert set(stored) == {"https://www.vught.example/", "https://www.vught.example/a", "https://www.vught.example/b"}

    # a sites.json from before, with the state in it: moved to the store when the node starts
    data = node.sites.stored()
    data["sites"][0]["crawl_state"] = {"pages": {"https://www.vught.example/oud": {"v": 7, "fetched": 1.0, "docs": ["oud"]}}}
    (tmp_path / "sites.json").write_text(json.dumps(data))
    node.sites.crawl_store.clear(sid)
    again = SiteManager(node, node.cfg.sites_file)
    assert "crawl_state" not in again.stored()["sites"][0] and not (tmp_path / "sites.json").exists()
    assert set(again.crawl_store.load(sid)["pages"]) == {"https://www.vught.example/oud"}

    asyncio.run(again.remove(sid))
    assert again.crawl_store.load(sid)["pages"] == {} and not again.crawl_store.has(sid)


def _crawl_with(node: Node, handler: Callable[[httpx.Request], httpx.Response], url: str) -> dict[str, Any]:
    node.sites.client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def go() -> dict[str, Any]:
        node.http = httpx.AsyncClient()
        s = node.sites.add(SiteIn(url=url))
        await node.sites.tasks[s["id"]]
        return node.sites.get(s["id"])
    return asyncio.run(go())


def _tls_name_error(request: httpx.Request) -> NoReturn:
    import ssl
    err = ssl.SSLCertVerificationError(1, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: "
                                          f"Hostname mismatch, certificate is not valid for '{request.url.host}'")
    err.verify_code = 62
    raise httpx.ConnectError(str(err), request=request) from err


def _dns_error(request: httpx.Request) -> NoReturn:
    import socket
    err = socket.gaierror(-2, "Name or service not known")
    raise httpx.ConnectError("[Errno -2] Name or service not known", request=request) from err


def test_cloudflare_and_a_domain_that_is_gone_are_named(node: Node) -> None:
    def cloudflare(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n", headers={"content-type": "text/plain"})
        return httpx.Response(403, text="<html>Just a moment...</html>",
                              headers={"server": "cloudflare", "cf-mitigated": "challenge", "content-type": "text/html"})

    site = _crawl_with(node, cloudflare, "www.vught.example")
    assert site["state"] == "error" and "Cloudflare" in site["error"] and "robots.txt staat" in site["error"]
    assert site["last_stats"]["failures"]["cloudflare"] >= 1

    site = _crawl_with(node, _dns_error, "www.club.example")
    assert site["state"] == "error" and site["error"].startswith("De domeinnaam www.club.example bestaat niet")
    assert "Ook club.example lukt niet" in site["error"]   # the other name was tried too


def test_a_certificate_for_the_other_name_crawls_that_name(node: Node) -> None:
    asked: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append((request.url.host, request.url.path))
        if request.url.host == "kaatje.example":            # its certificate is for www.kaatje.example
            _tls_name_error(request)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /dicht\n", headers={"content-type": "text/plain"})
        if request.url.path == "/sitemap.xml":
            return httpx.Response(404)
        return httpx.Response(200, headers={"content-type": "text/html"},
                              text="<html><head><title>Kaatje bij de Sluis</title></head><body><p>"
                                   + "Restaurant in Vught aan de Taalstraat. " * 20 + "</p>"
                                   "<a href='/menu'>menu</a> <a href='/dicht'>dicht</a></body></html>")

    site = _crawl_with(node, handler, "https://kaatje.example/")
    assert site["state"] == "done" and site["doc_ids"]
    assert ("www.kaatje.example", "/robots.txt") in asked          # its own robots.txt, and obeyed
    assert ("www.kaatje.example", "/dicht") not in asked and ("www.kaatje.example", "/menu") in asked
    assert "het certificaat hoort bij een andere naam" in site["notice"]
    assert "https://www.kaatje.example/" in site["notice"]

    def neither(request: httpx.Request) -> NoReturn:
        _tls_name_error(request)

    site = _crawl_with(node, neither, "https://repair.example/")
    assert site["state"] == "error" and "hoort niet bij repair.example" in site["error"]
    assert "Ook www.repair.example lukt niet" in site["error"] and "notice" not in site


def test_visitors_propose_websites_and_the_operator_decides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from geofed import sites as sites_module
    from geofed.node import create_app
    for k, v in {"GEOFED_NODE_ID": "vught", "GEOFED_URL": "http://vught",
                 "GEOFED_REGION": str(ROOT / "regions" / "vught.geojson"), "GEOFED_DATA_DIR": str(tmp_path)}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(sites_module, "PROPOSALS_PER_HOUR", 3)
    app = create_app(Config())
    node: Node = app.state.node
    asked: list[str] = []
    node.sites.client_factory = lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: asked.append(str(r.url)) or httpx.Response(404)))

    async def go() -> dict[str, Any]:
        node.http = httpx.AsyncClient()
        out: dict[str, Any] = {}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://vught") as c:
            node.admin.set_password("geheim wachtwoord")
            op = {"Authorization": "Bearer geheim wachtwoord"}
            add: Callable[[dict[str, Any]], Coroutine[Any, Any, httpx.Response]] = lambda body: c.post("/regions/vught/sites/proposals", json=body)
            out["first"] = (await add({"url": "Repaircafevught.nl", "name": "Repair Café",
                                       "note": "elke eerste zaterdag in de bieb"})).json()
            out["again"] = (await add({"url": "https://repaircafevught.nl/agenda", "note": "ook op de markt"})).json()
            out["bot"] = (await add({"url": "spam.example", "website": "http://spam.example"})).json()
            out["bad"] = [(await add({"url": u})).status_code for u in ("localhost", "http://10.0.0.1/", "geen adres")]
            await c.post("/regions/vught/sites", json={"url": "www.bieb.example", "crawl": False}, headers=op)
            out["listed"] = (await add({"url": "bieb.example"})).json()
            bieb = next(x for x in node.sites.sites.values() if x["host"] == "bieb.example")
            bieb.setdefault("redirected_from", []).append("debieb.example")       # an alias of an entry
            out["alias"] = (await add({"url": "debieb.example"})).json()
            await c.post("/regions/vught/sites/suggestions/dismiss", json={"host": "nee.example"}, headers=op)
            out["dismissed"] = [(await add({"url": "nee.example", "note": "toch handig"})).json() for _ in range(2)]
            weg = (await c.post("/regions/vught/sites", json={"url": "weg.example", "crawl": False}, headers=op)).json()
            await c.delete(f"/regions/vught/sites/{weg['id']}", headers=op)       # removed: Uitgesloten
            out["excluded"] = (await add({"url": "https://weg.example/", "note": "weer actief"})).json()
            out["more"] = [(await add({"url": f"site{i}.example"})).status_code for i in range(3)]
            out["visitor_view"] = (await c.get("/regions/vught/sites")).json()
            full = (await c.get("/regions/vught/sites", headers=op)).json()
            out["operator"], out["dis"], out["ex"] = full["suggestions"], full["dismissed"], full["excluded"]
            await c.post("/regions/vught/sites", json={"url": "repaircafevught.nl", "crawl": False}, headers=op)
            out["after"] = [x["host"] for x in (await c.get("/regions/vught/sites", headers=op)).json()["suggestions"]]
        await node.http.aclose()
        return out

    out = asyncio.run(go())
    assert out["first"] == {"status": "received", "host": "repaircafevught.nl"} and out["again"]["status"] == "again"
    assert out["bot"]["status"] == "received" and out["bad"] == [400, 400, 400]
    assert out["listed"]["status"] == "listed"
    assert out["alias"] == {"status": "listed", "host": "debieb.example", "name": "bieb.example"}
    assert [r["status"] for r in out["dismissed"]] == ["known", "known"] and out["excluded"]["status"] == "known"
    assert out["more"] == [200, 200, 429]       # 3 an hour: repaircafe, site0, site1, then busy
    rc = next(x for x in out["operator"] if x["host"] == "repaircafevught.nl")
    assert out["operator"][0]["host"] == "repaircafevught.nl"   # proposed by visitors: first
    assert rc["visitor"]["times"] == 2 and rc["visitor"]["name"] == "Repair Café"
    assert rc["visitor"]["notes"] == ["elke eerste zaterdag in de bieb", "ook op de markt"]
    # visitors see the crawl list only
    vv = out["visitor_view"]
    assert vv["suggestions"] == [] and vv["dismissed"] == [] and vv["excluded"] == [] and vv["sites"]
    # turned down and removed websites stay where they are, and show that visitors want them
    nee = next(x for x in out["dis"] if x["host"] == "nee.example")
    assert nee["visitor"]["times"] == 2 and nee["visitor"]["notes"] == ["toch handig", "toch handig"]
    weg = next(x for x in out["ex"] if x["host"] == "weg.example")
    assert weg["visitor"]["times"] == 1 and weg["visitor"]["notes"] == ["weer actief"]
    hosts = {x["host"] for x in out["operator"]}
    assert not hosts & {"spam.example", "nee.example", "bieb.example", "site2.example"}
    assert "repaircafevught.nl" not in out["after"]               # added: no longer a suggestion
    assert not asked                                               # nothing fetched on a visitor's word
    again = SiteManager(node, node.cfg.sites_file)                 # the counts survive a restart
    assert next(x for x in again.excluded if x["host"] == "weg.example")["visitor"]["times"] == 1
    assert again.suggestions["nee.example"]["visitor"]["times"] == 2 and "nee.example" in again.dismissed
