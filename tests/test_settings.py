"""The node's owner: contact details, the contact page, and the crawler's User-Agent."""
import asyncio
import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from geofed.node import Config, Node, create_app
from geofed.settings import PRODUCT
from geofed.sites import SiteIn

ROOT = Path(__file__).resolve().parent.parent


def make(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nid: str = "vught",
         children: str = "") -> tuple[FastAPI, httpx.AsyncClient]:
    for k, v in {"GEOFED_NODE_ID": nid, "GEOFED_URL": f"http://{nid}.example", "GEOFED_CHILDREN": children,
                 "GEOFED_REGION": str(ROOT / "regions" / f"{nid}.geojson"),
                 "GEOFED_DATA_DIR": str(tmp_path / nid)}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("GEOFED_CRAWL_CONFIG", raising=False)
    app = create_app(Config())
    return app, httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=f"http://{nid}")


def test_contact_details_make_the_user_agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, c = make(tmp_path, monkeypatch)
    seen: list[str] = []

    def site(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["user-agent"])
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, text="<html><head><title>Vught</title></head><body><p>Nieuws uit Vught</p></body></html>",
                              headers={"content-type": "text/html"})

    async def go():
        node: Node = app.state.node
        node.http = httpx.AsyncClient()
        node.sites.crawl_cfg["per_host_delay_s"] = 0
        node.sites.client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(site))
        async with c:
            s = (await c.get("/settings")).json()
            assert s["user_agent_source"] == "config" and s["crawls"] is True

            # bad input is refused
            for bad in ({"email": "geen-adres"}, {"website": "vught.nl"}, {"user_agent": "mijn crawler"},
                        {"user_agent": "crawler\r\nX-Evil: 1 https://x.example"}):
                assert (await c.put("/settings", json=bad)).status_code == 400, bad

            # contact details → the User-Agent points at whom to ask
            r = await c.put("/settings", json={"name": "Team Zoeken", "organisation": "Gemeente Vught",
                                               "email": "zoeken@vught.example"})
            ua = r.json()["effective_user_agent"]
            assert ua == f"{PRODUCT} (+http://vught.example/contact; zoeken@vught.example)"

            # the contact page (a view of the app) shows these settings to website owners
            page = await c.get("/contact")
            assert page.status_code == 200 and 'id="v-contact"' in page.text

            # the status (what the province shows) carries the contact details
            assert (await c.get("/federation/status")).json()["contact"]["email"] == "zoeken@vught.example"

            # a crawl sends it
            site_ = node.sites.add(SiteIn(url="www.vught.example"))
            await node.sites.tasks[site_["id"]]
            assert seen and set(seen) == {ua}

            # set by hand, it wins, and survives a restart
            await c.put("/settings", json={"email": "zoeken@vught.example",
                                           "user_agent": "VughtBot/1.0 (+https://www.vught.example/bot)"})
        again = Node(Config())
        assert again.settings.user_agent() == "VughtBot/1.0 (+https://www.vught.example/bot)"

    asyncio.run(go())


def test_aggregators_have_contact_details_but_no_crawler(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, c = make(tmp_path, monkeypatch, "noord-brabant", children="vught")

    async def go():
        async with c:
            r = await c.put("/settings", json={"organisation": "Provincie Noord-Brabant", "email": "geo@brabant.example"})
            assert r.status_code == 200 and r.json()["crawls"] is False
            assert (await c.get("/contact")).status_code == 200

    asyncio.run(go())


def test_address_lookup_is_cached_and_sends_the_node_user_agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEOFED_GEOCODER", "nominatim")  # only Nominatim, as before PDOK
    app, c = make(tmp_path, monkeypatch)
    asked: list[httpx.Request] = []

    def nominatim(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(200, json={"address": {"road": "Taalstraat", "house_number": "1",
                                                     "postcode": "5261 BD", "town": "Vught"}})

    async def go():
        node: Node = app.state.node
        node.http = httpx.AsyncClient(transport=httpx.MockTransport(nominatim))
        node.settings.values["email"] = "zoeken@vught.example"
        async with c:
            for _ in range(2):
                r = (await c.get("/geo/reverse", params={"lat": 51.6553, "lon": 5.2934})).json()
                assert r["address"] == "Taalstraat 1, 5261 BD Vught"
        assert len(asked) == 1 and "zoeken@vught.example" in asked[0].headers["user-agent"]
        db = node.geocoder.db
        assert db is not None
        await db.flush_async()
        rows = db.run(lambda db: db.execute("SELECT key, value FROM geocache").fetchall())
        assert [(k, json.loads(v)) for k, v in rows] == [("51.65530,5.29340", "Taalstraat 1, 5261 BD Vught")]

    asyncio.run(go())


def test_address_search_returns_spots_in_this_region(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEOFED_GEOCODER", "nominatim")  # only Nominatim, as before PDOK
    app, c = make(tmp_path, monkeypatch)
    asked: list[httpx.Request] = []

    def nominatim(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(200, json=[
            {"lat": "51.6553", "lon": "5.2934", "address": {"road": "Taalstraat", "house_number": "1", "postcode": "5261 BD", "town": "Vught"}},
            {"lat": "52.3700", "lon": "4.9000", "address": {"road": "Taalstraat", "house_number": "1", "city": "Amsterdam"}}])

    async def go():
        app.state.node.http = httpx.AsyncClient(transport=httpx.MockTransport(nominatim))
        async with c:
            for _ in range(2):
                r = (await c.get("/geo/search", params={"q": "Taalstraat 1"})).json()
                assert r["results"] == [{"address": "Taalstraat 1, 5261 BD Vught", "lat": 51.6553, "lon": 5.2934, "inside": True}]
                assert r["elsewhere"] == 1
            assert (await c.get("/geo/search", params={"q": "x"})).status_code == 422
        assert len(asked) == 1 and asked[0].url.path == "/search" and asked[0].url.params["bounded"] == "1"

    asyncio.run(go())


def pdok_doc(street: str = "Taalstraat", nr: str = "1", pc: str = "5261BD", town: str = "Vught",
             lat: float = 51.6553, lon: float = 5.2934, **kw: Any) -> dict[str, Any]:
    return {"type": "adres", "straatnaam": street, "huis_nlt": nr, "postcode": pc, "woonplaatsnaam": town,
            "weergavenaam": f"{street} {nr}, {pc} {town}", "centroide_ll": f"POINT({lon} {lat})", **kw}


def test_a_dutch_address_is_found_in_the_bag_through_pdok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, c = make(tmp_path, monkeypatch)
    asked: list[httpx.Request] = []

    def services(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        assert request.url.host == "api.pdok.nl", "Nominatim should not be asked"
        if request.url.path.endswith("/free"):
            return httpx.Response(200, json={"response": {"docs": [
                pdok_doc(), pdok_doc(town="Amsterdam", pc="1011AB", lat=52.37, lon=4.9)]}})
        return httpx.Response(200, json={"response": {"docs": [pdok_doc(afstand=3.2)]}})

    async def go():
        node: Node = app.state.node
        node.http = httpx.AsyncClient(transport=httpx.MockTransport(services))
        async with c:
            for _ in range(2):
                r = (await c.get("/geo/search", params={"q": "5261 BD 1"})).json()
                assert r["results"] == [{"address": "Taalstraat 1, 5261 BD Vught", "lat": 51.6553, "lon": 5.2934, "inside": True}]
                assert r["elsewhere"] == 1
                r = (await c.get("/geo/reverse", params={"lat": 51.6553, "lon": 5.2934})).json()
                assert r["address"] == "Taalstraat 1, 5261 BD Vught"
        assert await node.geocoder.locate("Taalstraat 1, 5261 BD Vught", node.cfg.region) is not None
        free = [r for r in asked if r.url.path.endswith("/free")]
        assert len(free) == 2 and len(asked) == 3  # each asked once (and the crawler's form once more)
        assert free[0].url.params["q"] == "5261 BD 1" and "lat" in free[0].url.params
        assert "geofed" in free[0].headers["user-agent"].lower()

    asyncio.run(go())


def test_what_pdok_does_not_find_goes_to_nominatim_a_second_apart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, _ = make(tmp_path, monkeypatch)
    nominatim: list[tuple[float, httpx.Request]] = []
    pdok: list[httpx.Request] = []

    def services(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.pdok.nl":
            pdok.append(request)
            if "kapot" in request.url.params.get("q", ""):
                return httpx.Response(503)                       # PDOK down
            return httpx.Response(200, json={"response": {"docs": []}})  # not found
        nominatim.append((time.monotonic(), request))
        if request.url.path == "/reverse":
            return httpx.Response(200, json={"address": {"road": "Rue de Rivoli", "city": "Paris"}})
        return httpx.Response(200, json=[{"lat": "51.65", "lon": "5.29", "address": {"road": "Kasteel", "town": "Vught"}}])

    async def go():
        node: Node = app.state.node
        node.http = httpx.AsyncClient(transport=httpx.MockTransport(services))
        hits = [await node.geocoder.search(q, node.cfg.region) for q in ("Kasteel Maurick", "kapot adres")]
        assert all(h and h[0]["address"] == "Kasteel, Vught" for h in hits)
        return await node.geocoder.address(48.85, 2.35)              # Paris: not for PDOK

    assert asyncio.run(go()) == "Rue de Rivoli, Paris"
    assert len(pdok) == 2 and len(nominatim) == 3
    assert [r.url.path for _, r in nominatim] == ["/search", "/search", "/reverse"]
    times = [t for t, _ in nominatim]
    assert all(b - a >= 0.99 for a, b in zip(times, times[1:]))      # Nominatim's usage policy


def test_an_unknown_geocoder_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEOFED_GEOCODER", "google")
    with pytest.raises(ValueError, match="GEOFED_GEOCODER"):
        make(tmp_path, monkeypatch)


def test_the_operator_sets_the_map_colours(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, c = make(tmp_path, monkeypatch)

    async def go():
        async with c:
            s = (await c.get("/settings")).json()
            assert s["region_color"] == "" and s["hit_color"] == ""  # the theme's
            assert 'id="node-colors"' not in (await c.get("/")).text
            for bad in ({"region_color": "green"}, {"hit_color": "#12345"}, {"hit_color": "#12345g"}):
                assert (await c.put("/settings", json=bad)).status_code == 400, bad
            r = await c.put("/settings", json={"email": "zoeken@vught.example", "region_color": "#1A2B3C"})
            assert r.status_code == 200 and r.json()["region_color"] == "#1a2b3c" and r.json()["hit_color"] == ""
            # every page carries them, after the stylesheet so they win over the theme's; the contact page too
            for path in ("/", "/contact"):
                html = (await c.get(path)).text
                assert '<style id="node-colors">:root{--region:#1a2b3c}</style>' in html
                assert html.index("/static/app.css") < html.index('id="node-colors"') < html.index("</head>")
            await c.put("/settings", json={"region_color": "#1a2b3c", "hit_color": "#ff0000"})
            assert ":root{--region:#1a2b3c;--hit:#ff0000}" in (await c.get("/")).text
            # not part of the contact details
            assert "region_color" not in (await c.get("/federation/status")).json()["contact"]
            # back to the theme's
            await c.put("/settings", json={})
            assert 'id="node-colors"' not in (await c.get("/")).text
        assert Node(Config()).settings.colors_css() == ""

    asyncio.run(go())


def test_the_map_colours_are_plain_colours() -> None:
    """MapLibre wants a colour for fill-color and the like; a list of colour strings it refuses
    (the bug: the per-region palette as ["at", …, ["literal", [...]]])."""
    js = (ROOT / "geofed" / "static" / "app.js").read_text(encoding="utf-8")
    assert '["literal"' not in js and "PALETTE" not in js
    css = (ROOT / "geofed" / "static" / "app.css").read_text(encoding="utf-8")
    assert "--region:" in css and "--hit:" in css and "#map-colors" in css


def test_a_nodes_colours_travel_with_gossip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An aggregator draws each region and its results in the colours that region's own node
    set: they go with gossip, as plain #rrggbb only (they end up in the page)."""
    app, c = make(tmp_path, monkeypatch)
    node: Node = app.state.node

    async def go():
        async with c:
            me = next(p for p in (await c.get("/federation/peers?outlines=false")).json()["peers"] if p["id"] == "vught")
            assert me["colors"] == {}  # the theme's
            await c.put("/settings", json={"region_color": "#1A2B3C", "hit_color": "#ff0000"})
            me = next(p for p in (await c.get("/federation/peers?outlines=false")).json()["peers"] if p["id"] == "vught")
            assert me["colors"] == {"region": "#1a2b3c", "hit": "#ff0000"}
            assert node.registry.snapshot()[0]["colors"] == {"region": "#1a2b3c", "hit": "#ff0000"}

    asyncio.run(go())
    # what another node says: only the two colours, only as #rrggbb
    other = {"id": "boxtel", "url": "http://boxtel.example", "heartbeat": 1, "bbox": [5.2, 51.5, 5.4, 51.6],
             "region_v": "x", "colors": {"region": "#00FF00", "hit": "red; background:url(x)", "extra": "#000000"}}
    node.registry.merge([other])
    assert node.registry.peers["boxtel"].colors == {"region": "#00ff00"}
    node.registry.merge([{**other, "heartbeat": 2, "colors": "nonsense"}])
    assert node.registry.peers["boxtel"].colors == {}
