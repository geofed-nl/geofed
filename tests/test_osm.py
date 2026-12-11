"""OpenStreetMap as a source: the region from an OSM boundary, and the places in it that link to a
website, with their tags, opening hours and contact details, as suggestions and on the list."""
import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from geofed import osm
from geofed.geo import Region
from geofed.node import Config, Node, create_app
from geofed.sites import SiteEdit, SiteIn, SiteManager, contact_of

ROOT = Path(__file__).resolve().parent.parent
REGION = Region(json.loads((ROOT / "regions" / "vught.geojson").read_text()))

# inside Vught, and in its bounding box but outside it (Den Bosch)
IN, OUT = (51.6534, 5.2925), (51.6978, 5.3037)


def element(i: int, at: tuple[float, float], **tags: str) -> dict[str, Any]:
    return {"type": "node", "id": i, "lat": at[0], "lon": at[1], "tags": tags}


def way(i: int, at: tuple[float, float], **tags: str) -> dict[str, Any]:
    return {"type": "way", "id": i, "center": {"lat": at[0], "lon": at[1]}, "tags": tags}


ELEMENTS = [
    element(1, IN, name="Huisartsenpraktijk Vught", amenity="doctors", healthcare="doctor",
            website="https://www.huisarts-vught.example/", opening_hours="Mo-Fr 08:00-17:00",
            phone="+31 73 123 4567", **{"addr:street": "Markt", "addr:housenumber": "1",
                                        "addr:postcode": "5261 AA", "addr:city": "Vught"}),
    way(2, IN, name="Bibliotheek", amenity="library", **{"contact:website": "https://bieb.example/vught",
                                                         "contact:email": "info@bieb.example"}),
    element(3, IN, name="Bakker", shop="bakery", website="https://bakker.example/;https://elders.example/"),
    element(4, OUT, name="In Den Bosch", shop="books", website="https://boeken.example/"),
    element(5, IN, name="Geen website", website="www.zonder-schema.example"),   # no http(s): not a link
    element(6, IN, name="Geen plek", website="https://geenplek.example/") | {"lat": None},
]


def test_a_place_is_read_from_its_osm_tags() -> None:
    p = osm.place_of(ELEMENTS[0])
    assert p is not None
    assert p["osm"] == "node/1" and p["name"] == "Huisartsenpraktijk Vught"
    assert p["url"].startswith("https://www.huisarts-vught.example")
    # all its tags, as in OSM, the main ones first
    assert list(p["tags"])[:2] == ["amenity", "healthcare"] and p["tags"]["opening_hours"] == "Mo-Fr 08:00-17:00"
    assert p["tags"]["addr:street"] == "Markt" and p["tags"]["name"] == "Huisartsenpraktijk Vught"
    odd = osm.place_of(element(9, IN, website="https://x.example/", **{"my key": "x", "note": "y" * 300, "shop": "bakery"}))
    assert odd and odd["tags"] == {"shop": "bakery", "website": "https://x.example/"}  # what can't be kept: left out
    assert p["opening_hours"] == "Mo-Fr 08:00-17:00"
    assert p["contact"] == {"phone": "+31 73 123 4567", "address": "Markt 1, 5261 AA Vught"}
    lib = osm.place_of(ELEMENTS[1])
    assert lib and lib["osm"] == "way/2" and (lib["lat"], lib["lon"]) == IN    # a way: its centre
    assert lib["contact"] == {"email": "info@bieb.example"} and lib["opening_hours"] is None
    bakker = osm.place_of(ELEMENTS[2])
    assert bakker and "bakker.example" in bakker["url"] and "elders" not in bakker["url"]  # the first of several
    assert osm.place_of(ELEMENTS[4]) is None and osm.place_of(ELEMENTS[5]) is None


def overpass(answers: list[httpx.Response], asked: list[str]) -> httpx.AsyncClient:
    def handle(r: httpx.Request) -> httpx.Response:
        asked.append(str(r.url))
        return answers.pop(0)
    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


def test_only_the_places_inside_the_region_and_the_next_instance_when_one_fails() -> None:
    asked: list[str] = []
    answers = [httpx.Response(504), httpx.Response(200, text="<html>busy</html>"),
               httpx.Response(200, json={"error": "Your queries are permanently banned"}),          # a ban, as a 200
               httpx.Response(200, json={"elements": [], "remark": "runtime error: Query timed out"}),  # partial
               httpx.Response(200, json={"elements": ELEMENTS})]

    async def go() -> tuple[list[osm.Place], int]:
        async with overpass(answers, asked) as c:
            return await osm.places(c, "geofed-test", REGION, [f"https://{x}.example/api" for x in "abcde"])
    found, outside = asyncio.run(go())
    assert [p["osm"] for p in found] == ["node/1", "way/2", "node/3"] and outside == 1
    assert len(asked) == 5                  # an error, an HTML page, a ban, a timeout: the next one
    assert "website|contact:website|url" in osm.overpass_query(REGION)

    async def banned() -> None:
        page = "<html><body><p>Error: runtime error: open64: 2 No such file or directory</p></body></html>"
        async with overpass([httpx.Response(200, json={"error": "banned"}),
                             httpx.Response(200, text=page, headers={"content-type": "text/html"})], []) as c:
            await osm.places(c, "geofed-test", REGION, ["https://a.example/api", "https://b.example/api"])
    # every instance failed: said, not "0 places", with what each said
    with pytest.raises(osm.OsmError, match="banned.*open64: 2 No such file"):
        asyncio.run(banned())


class FakeGeocoder:
    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers, self.asked = answers, list[tuple[str, dict[str, Any]]]()

    async def nominatim(self, endpoint: str, params: dict[str, Any]) -> Any:
        self.asked.append((endpoint, params))
        return self.answers[endpoint]


SQUARE = {"type": "Polygon", "coordinates": [[[5.25, 51.62], [5.33, 51.62], [5.33, 51.68], [5.25, 51.68], [5.25, 51.62]]]}
SEARCH = [
    {"osm_type": "relation", "osm_id": 2716, "category": "boundary", "type": "administrative",
     "name": "Vught", "display_name": "Vught, Noord-Brabant, Nederland", "place_rank": 16},
    {"osm_type": "node", "osm_id": 9, "category": "place", "type": "town", "name": "Vught", "display_name": "Vught"},
    {"osm_type": "relation", "osm_id": 77, "category": "boundary", "type": "postal_code", "name": "5261"},
]
LOOKUP = [{"osm_type": "relation", "osm_id": 2716, "name": "Vught", "geojson": SQUARE}]


def test_the_boundaries_to_pick_from_and_the_outline_of_one() -> None:
    g = FakeGeocoder({"search": SEARCH, "lookup": LOOKUP})
    found = asyncio.run(osm.boundaries(g, "  Vught "))  # type: ignore[arg-type]
    assert found == [{"osm": "relation/2716", "name": "Vught", "description": "Vught, Noord-Brabant, Nederland", "rank": 16}]
    assert g.asked[0] == ("search", {"q": "Vught", "limit": 15})
    f = asyncio.run(osm.boundary(g, "relation/2716"))  # type: ignore[arg-type]
    assert f["properties"] == {"name": "Vught", "osm": "relation/2716"} and f["geometry"] == SQUARE
    assert g.asked[1] == ("lookup", {"osm_ids": "R2716", "polygon_geojson": 1})
    with pytest.raises(osm.OsmError):
        asyncio.run(osm.boundary(g, "node/1"))  # type: ignore[arg-type]
    with pytest.raises(osm.OsmError):
        asyncio.run(osm.boundary(FakeGeocoder({"lookup": []}), "relation/1"))  # type: ignore[arg-type]


@pytest.fixture
def node(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Node:
    monkeypatch.setenv("GEOFED_NODE_ID", "vught")
    monkeypatch.setenv("GEOFED_REGION", str(ROOT / "regions" / "vught.geojson"))
    monkeypatch.setenv("GEOFED_DATA_DIR", str(tmp_path))
    n = Node(Config())
    n.sites = SiteManager(n, n.cfg.sites_file, {"per_host_delay_s": 0, "concurrency": 2},
                          client_factory=lambda: httpx.AsyncClient(
                              transport=httpx.MockTransport(lambda r: httpx.Response(404))))
    return n


def places() -> list[osm.Place]:
    return [p for el in ELEMENTS[:3] if (p := osm.place_of(el))]


def test_an_import_attaches_places_to_the_list_and_suggests_the_rest(node: Node) -> None:
    sm = node.sites
    doc = sm.add(SiteIn(url="huisarts-vught.example", crawl=False))       # www. or not: one website
    sm.dismiss("bakker.example")
    r = sm.import_osm(places(), outside=1)
    assert (r["places"], r["websites"], r["outside"], r["sites"], r["suggested_new"], r["skipped"]) == (3, 3, 1, 1, 1, 1)
    s = sm.get(doc["id"])
    # one place and nothing set by hand: its object, tags and name, and its position (no pin)
    assert s["osm"] == "node/1" and s["tags"]["amenity"] == "doctors" and s["tags"]["healthcare"] == "doctor"
    assert s["tags"]["phone"] == "+31 73 123 4567"                     # all of the object's tags
    assert s["name"] == "Huisartsenpraktijk Vught" and (s["lat"], s["lon"]) == IN
    assert [p["osm"] for p in s["osm_places"]] == ["node/1"]
    assert sm.public(s)["contact"]["opening_hours"] == {"value": "Mo-Fr 08:00-17:00", "source": "osm"}
    sugg = {x["host"]: x for x in sm.suggestion_list()}
    # the library links to a page of its website: a suggestion of its own, to add with that path
    assert set(sugg) == {"bieb.example/vught"} and sugg["bieb.example/vught"]["osm"][0]["name"] == "Bibliotheek"
    assert sugg["bieb.example/vught"]["scope"] == "/vught"
    assert sm.osm_import and sm.osm_import["at"] == r["at"]

    # a name set by hand stays; a re-import without the library drops it from the suggestions
    sm.edit(doc["id"], SiteEdit(name="Dokter"))
    r = sm.import_osm(places()[:1])
    assert sm.get(doc["id"])["name"] == "Dokter" and r["gone"] == 1 and not sm.suggestion_list()

    # added from a suggestion: its places come along
    sm.import_osm(places())
    lib = sm.add(SiteIn(url="https://bieb.example/vught", crawl=False))
    assert [p["osm"] for p in sm.get(lib["id"])["osm_places"]] == ["way/2"]

    # it survives a restart
    again = SiteManager(node, node.cfg.sites_file)
    assert again.osm_import and again.osm_import["places"] == 3 and again.get(lib["id"])["osm_places"][0]["name"] == "Bibliotheek"


def test_the_crawl_wins_and_osm_shows_where_it_differs() -> None:
    place = places()[0]
    s: dict[str, Any] = {"osm_places": [dict(place)], "address": "Markt 1, 5261 AA Vught",
                         "crawled": {"phone": "073 999 9999"}}
    c = contact_of(s)
    assert c["phone"] == {"value": "073 999 9999", "source": "crawl", "osm": "+31 73 123 4567"}
    assert c["address"] == {"value": "Markt 1, 5261 AA Vught", "source": "crawl"}    # the same: no second value
    assert c["opening_hours"] == {"value": "Mo-Fr 08:00-17:00", "source": "osm"}
    assert "email" not in c and contact_of({}) == {}


def test_the_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in {"GEOFED_NODE_ID": "vught", "GEOFED_URL": "http://vught",
                 "GEOFED_REGION": str(ROOT / "regions" / "vught.geojson"), "GEOFED_DATA_DIR": str(tmp_path)}.items():
        monkeypatch.setenv(k, v)
    app = create_app(Config())
    node: Node = app.state.node
    node.sites.client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(404)))

    def world(r: httpx.Request) -> httpx.Response:
        if r.url.path.endswith("/search"):
            return httpx.Response(200, json=SEARCH)
        if r.url.path.endswith("/lookup"):
            return httpx.Response(200, json=LOOKUP)
        if "interpreter" in r.url.path:
            return httpx.Response(200, json={"elements": ELEMENTS})
        return httpx.Response(404)

    async def go() -> dict[str, Any]:
        node.http = httpx.AsyncClient(transport=httpx.MockTransport(world))
        out: dict[str, Any] = {}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://vught") as c:
            node.admin.set_password("geheim wachtwoord")
            op = {"Authorization": "Bearer geheim wachtwoord"}
            out["anon"] = (await c.get("/region/osm", params={"q": "Vught"})).status_code
            out["found"] = (await c.get("/region/osm", params={"q": "Vught"}, headers=op)).json()
            out["bad"] = (await c.put("/region/osm", json={"osm": "node/1"}, headers=op)).status_code
            out["region"] = (await c.put("/region/osm", json={"osm": "relation/2716"}, headers=op)).json()
            out["import"] = (await c.post("/regions/vught/sites/osm-import", headers=op)).json()
            out["list"] = (await c.get("/regions/vught/sites", headers=op)).json()
        return out

    out = asyncio.run(go())
    assert out["anon"] in (401, 403)
    assert [b["osm"] for b in out["found"]["boundaries"]] == ["relation/2716"]
    assert out["bad"] == 422 and out["region"]["osm"] == "relation/2716"
    # the region is the square now: the places in it, and the ones in Den Bosch outside
    assert out["import"]["places"] == 3 and out["import"]["suggested_new"] == 3
    assert out["list"]["osm_import"]["places"] == 3
    assert {x["host"] for x in out["list"]["suggestions"]} >= {"bieb.example/vught", "bakker.example"}


def test_your_own_overpass_server_gets_the_key_the_public_ones_never(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, str | None]] = []

    def handle(r: httpx.Request) -> httpx.Response:
        seen.append((str(r.url), r.headers.get("authorization")))
        return httpx.Response(200, json={"elements": ELEMENTS[:1]})

    async def ask() -> list[osm.Place]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as c:
            return (await osm.places(c, "geofed-test", REGION))[0]

    monkeypatch.setenv("GEOFED_OVERPASS_KEY", "geheim")
    assert len(asyncio.run(ask())) == 1        # no GEOFED_OVERPASS: the public instances, no key
    assert seen[-1] == ("https://overpass-api.de/api/interpreter", None)
    monkeypatch.setenv("GEOFED_OVERPASS", " https://overpass.geofed.example/api/interpreter , ")
    asyncio.run(ask())
    assert seen[-1] == ("https://overpass.geofed.example/api/interpreter", "Bearer geheim")
    monkeypatch.delenv("GEOFED_OVERPASS_KEY")
    asyncio.run(ask())
    assert seen[-1] == ("https://overpass.geofed.example/api/interpreter", None)


def test_a_link_to_a_page_is_that_page_not_the_whole_website(node: Node) -> None:
    from geofed.sites import page_scope, suggestion_key
    # the paths that still mean the whole website
    for url in ("https://ah.example/", "https://ah.example", "https://ah.example/index.html",
                "https://ah.example/nl/", "https://ah.example/Home"):
        assert page_scope(url) is None and suggestion_key(url) == "ah.example"
    assert page_scope("https://www.ah.example/winkel/8648") == "/winkel/8648"
    assert suggestion_key("https://www.ah.example/winkel/8648") == "ah.example/winkel/8648"

    def place(i: int, name: str, url: str) -> osm.Place:
        p = osm.place_of(element(i, IN, name=name, shop="supermarket", website=url))
        assert p
        return p
    ah1, ah2 = place(1, "AH Markt", "https://www.ah.example/winkel/8648"), place(2, "AH Oost", "https://www.ah.example/winkel/1234")
    hema = place(3, "HEMA", "https://www.hema.example/winkels/Vught/")
    hema_site = place(4, "HEMA kantoor", "https://www.hema.example/")
    sm = node.sites
    whole = sm.add(SiteIn(url="hema.example", crawl=False))     # HEMA's whole website is in the list
    r = sm.import_osm([ah1, ah2, hema, hema_site])
    assert (r["websites"], r["sites"], r["suggested_new"]) == (4, 2, 2)
    sugg = {x["host"]: x for x in sm.suggestion_list()}
    # each AH branch page its own suggestion, with its own place and its path
    assert set(sugg) == {"ah.example/winkel/8648", "ah.example/winkel/1234"}
    assert sugg["ah.example/winkel/8648"]["scope"] == "/winkel/8648"
    assert [p["name"] for p in sugg["ah.example/winkel/8648"]["osm"]] == ["AH Markt"]
    # the whole website in the list covers its page too: both places on the one entry
    assert sorted(p["name"] for p in sm.get(whole["id"])["osm_places"]) == ["HEMA", "HEMA kantoor"]

    # added with its path (as Toevoegen… does): only that page and below, with its place
    added = sm.add(SiteIn(url="https://www.ah.example/winkel/8648", scope="/winkel/8648", crawl=False))
    s = sm.get(added["id"])
    assert s["scope"] == "/winkel/8648" and s["name"] == "AH Markt" and [p["osm"] for p in s["osm_places"]] == ["node/1"]
    assert set(x["host"] for x in sm.suggestion_list()) == {"ah.example/winkel/1234"}  # the other branch stays
    # the next import: the page goes to its entry, not to a suggestion
    r = sm.import_osm([ah1, ah2, hema, hema_site])
    assert r["sites"] == 3 and r["suggested_new"] == 0 and sm.get(added["id"])["osm_places"][0]["name"] == "AH Markt"

    # dismissing a page keeps its path as written; that page only
    sm.import_osm([ah1, ah2, place(5, "Jumbo", "https://jumbo.example/Winkel/Vught")])
    sm.dismiss("Jumbo.example/Winkel/Vught")
    assert "jumbo.example/Winkel/Vught" in sm.dismissed
    assert set(x["host"] for x in sm.suggestion_list()) == {"ah.example/winkel/1234"}
    sm.undismiss("jumbo.example/Winkel/Vught")
    assert "jumbo.example/Winkel/Vught" in {x["host"] for x in sm.suggestion_list()}
