"""The node's owner: contact details, the contact page, and the crawler's User-Agent."""
import asyncio
import json
from pathlib import Path

import httpx

from geofed.node import Config, Node, create_app
from geofed.settings import PRODUCT
from geofed.sites import SiteIn

ROOT = Path(__file__).resolve().parent.parent


def make(tmp_path, monkeypatch, nid="vught", children=""):
    for k, v in {"GEOFED_NODE_ID": nid, "GEOFED_URL": f"http://{nid}.example", "GEOFED_CHILDREN": children,
                 "GEOFED_REGION": str(ROOT / "regions" / f"{nid}.geojson"),
                 "GEOFED_DATA_DIR": str(tmp_path / nid)}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("GEOFED_CRAWL_CONFIG", raising=False)
    app = create_app(Config())
    return app, httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=f"http://{nid}")


def test_contact_details_make_the_user_agent(tmp_path, monkeypatch):
    app, c = make(tmp_path, monkeypatch)
    seen = []

    def site(request):
        seen.append(request.headers["user-agent"])
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, text="<html><head><title>Vught</title></head><body><p>Nieuws uit Vught</p></body></html>",
                              headers={"content-type": "text/html"})

    async def go():
        node = app.state.node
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


def test_aggregators_have_contact_details_but_no_crawler(tmp_path, monkeypatch):
    app, c = make(tmp_path, monkeypatch, "noord-brabant", children="vught")

    async def go():
        async with c:
            r = await c.put("/settings", json={"organisation": "Provincie Noord-Brabant", "email": "geo@brabant.example"})
            assert r.status_code == 200 and r.json()["crawls"] is False
            assert (await c.get("/contact")).status_code == 200

    asyncio.run(go())


def test_address_lookup_is_cached_and_sends_the_node_user_agent(tmp_path, monkeypatch):
    app, c = make(tmp_path, monkeypatch)
    asked = []

    def nominatim(request):
        asked.append(request)
        return httpx.Response(200, json={"address": {"road": "Taalstraat", "house_number": "1",
                                                     "postcode": "5261 BD", "town": "Vught"}})

    async def go():
        node = app.state.node
        node.http = httpx.AsyncClient(transport=httpx.MockTransport(nominatim))
        node.settings.values["email"] = "zoeken@vught.example"
        async with c:
            for _ in range(2):
                r = (await c.get("/geo/reverse", params={"lat": 51.6553, "lon": 5.2934})).json()
                assert r["address"] == "Taalstraat 1, 5261 BD Vught"
        assert len(asked) == 1 and "zoeken@vught.example" in asked[0].headers["user-agent"]
        assert json.loads((tmp_path / "vught" / "geocache.json").read_text()) == {"51.65530,5.29340": "Taalstraat 1, 5261 BD Vught"}

    asyncio.run(go())


def test_address_search_returns_spots_in_this_gemeente(tmp_path, monkeypatch):
    app, c = make(tmp_path, monkeypatch)
    asked = []

    def nominatim(request):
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
