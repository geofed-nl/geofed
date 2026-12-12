"""Websites described as OpenStreetMap does (object and tags); crawl profiles set by hand or
following from the tags steer the crawl, schedule re-crawls and show with search results."""
import asyncio
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from geofed.crawler import discover
from geofed.crawler.discover import SiteSeed, merge_seeds
from geofed.node import Config, InternalQuery, Node
from geofed.sites import SiteEdit, SiteError, SiteIn, SiteManager
from geofed.sitetypes import (PROFILES, TypeError_, clean, clean_osm, clean_tags, crawl_profiles, from_tags, known,
                              profile)


class AskedNode(Node):
    asked: list[str]  # the paths the crawl fetched


ROOT = Path(__file__).resolve().parent.parent
DEFAULTS = {"max_pages_per_site": 50, "max_depth": 3}


def test_combined_profiles_take_the_most_generous_setting() -> None:
    p = profile(["business", "news"], DEFAULTS)
    assert p["max_pages"] == 300 and p["max_depth"] == 3 and p["every_h"] == 24
    assert p["revisit"]["news_fresh"] == 3 and p["revisit"]["page"] == 7 * 24
    assert p["focus"].search("https://x.nl/nieuws/2026/kerst") and p["focus"].search("https://x.nl/openingstijden")
    assert not p["focus"].search("https://x.nl/producten/fietsen")
    website = profile(["website"], DEFAULTS)
    assert website["revisit"]["page"] == 14 * 24 and website["every_h"] == 14 * 24
    assert website["focus"].search("https://x.nl/agenda") and not website["focus"].search("https://x.nl/contact")
    business = profile(["business"], DEFAULTS)  # a few pages, its contact pages first, every week
    assert business["max_pages"] == 30 and business["every_h"] == 7 * 24 and business["focus"].search("https://x.nl/contact")
    none = profile([], DEFAULTS)
    assert none["every_h"] is None and none["max_pages"] == 50 and none["focus"] is None
    assert clean(["news", "website", "news"]) == ["website", "news"]  # fixed order, once
    assert clean(["nieuws", "vereniging"]) == ["website", "news"]     # the old Dutch keys
    assert clean(["government", "association", "personal"]) == ["website"]  # the profiles that became website
    assert known(["overheid", "winkel", "events"]) == ["website", "events"]  # leniently: unknown left out
    with pytest.raises(ValueError):
        clean(["winkel"])
    assert set(PROFILES) == {"website", "business", "news", "events"}


def test_osm_tags_and_objects_are_read_as_osm_writes_them() -> None:
    both = {"amenity": "doctors", "healthcare": "doctor"}
    assert clean_tags("amenity=doctors; healthcare=doctor") == both
    assert clean_tags("amenity = doctors\nhealthcare=doctor\n") == both
    assert clean_tags("amenity=doctors, healthcare=doctor") == both
    assert clean_tags("opening_hours=Mo-Fr 08:00-12:00, 13:00-17:00") == {"opening_hours": "Mo-Fr 08:00-12:00, 13:00-17:00"}
    assert clean_tags({"Amenity": "doctors", "shop": ""}) == {"amenity": "doctors"}  # keys lowercase, empty left out
    assert clean_tags("") == {} and clean_tags(None) == {}
    for bad in ("amenity", "1st=x", "=doctors"):
        with pytest.raises(TypeError_):
            clean_tags(bad)
    assert clean_osm("node/123") == "node/123"
    assert clean_osm("https://www.openstreetmap.org/way/4567") == "way/4567"
    assert clean_osm("Relation 89") == "relation/89"
    assert clean_osm("") is None and clean_osm(None) is None
    with pytest.raises(TypeError_):
        clean_osm("point/1")


def test_crawl_profiles_follow_from_the_tags_unless_set_by_hand() -> None:
    assert from_tags({"amenity": "doctors", "healthcare": "doctor"}) == ["business"]  # a huisarts
    assert from_tags({"amenity": "townhall"}) == ["website"]
    assert from_tags({"amenity": "fire_station"}) == ["website"]
    assert from_tags({"amenity": "school"}) == ["website"]
    assert from_tags({"club": "sport", "sport": "tennis"}) == ["website"]
    assert from_tags({"amenity": "restaurant", "cuisine": "french"}) == ["business"]
    assert from_tags({"amenity": "theatre"}) == ["events"]
    assert from_tags({"tourism": "museum"}) == ["events"]
    assert from_tags({"office": "newspaper"}) == ["news"]
    assert from_tags({"amenity": "library"}) == ["website"]
    assert from_tags({"shop": "bakery"}) == ["business"]
    assert from_tags({"name": "Bakkerij Jansen", "opening_hours": "Mo-Sa"}) == []  # no main tag: no profile
    assert crawl_profiles({"tags": {"shop": "bakery"}}) == ["business"]
    assert crawl_profiles({"tags": {"shop": "bakery"}, "profiles": ["news"]}) == ["news"]
    assert crawl_profiles({"tags": {"shop": "bakery"}, "profiles": ["association"]}) == ["website"]  # an older key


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


def test_profiles_and_tags_steer_the_crawl_and_show_with_results(node: AskedNode) -> None:
    async def go() -> None:
        node.http = httpx.AsyncClient()
        with pytest.raises(SiteError):
            node.sites.add(SiteIn(url="club.example", profiles=["winkel"]))
        with pytest.raises(SiteError):
            node.sites.add(SiteIn(url="club.example", tags="amenity"))
        # a community centre (OSM) with an agenda: a regular website, at most 2 pages, the agenda first
        s = node.sites.add(SiteIn(url="club.example", tags="amenity=community_centre", osm="node/42", max_pages=2))
        assert s["profiles"] == [] and s["crawl_profiles"] == ["website"] and s["profile"]["every_h"] == 14 * 24
        assert s["tags"] == {"amenity": "community_centre"} and s["osm"] == "node/42"
        await node.sites.tasks[s["id"]]
        assert [p for p in node.asked if p not in ("/robots.txt", "/sitemap.xml")] == ["/", "/agenda"]
        # its results carry what the place is (the tags), not how it is crawled
        res = await node.tree_search(InternalQuery(terms=["activiteiten"], k=5))
        assert res["hits"] and res["hits"][0]["site_tags"] == {"amenity": "community_centre"}
        assert "site_profiles" not in res["hits"][0]
        # a profile set by hand wins over the tags, at once, without crawling again
        e = node.sites.edit(s["id"], SiteEdit(profiles=["website", "events"]))
        assert e["crawl_profiles"] == ["website", "events"] and e["profile"]["every_h"] == 24
        # visitors see the list without the crawl profiles
        seen = next(x for x in node.sites.list(operator=False) if x["id"] == s["id"])
        assert seen["tags"] == {"amenity": "community_centre"}
        assert not {"profiles", "crawl_profiles", "tag_profiles"} & set(seen)
        assert next(x for x in node.sites.list() if x["id"] == s["id"])["crawl_profiles"] == ["website", "events"]
        # new tags and object; tags left out stay, empty text clears them
        e = node.sites.edit(s["id"], SiteEdit(profiles=[], tags="amenity=theatre", osm="https://www.openstreetmap.org/way/7"))
        assert e["crawl_profiles"] == ["events"] and e["osm"] == "way/7"
        assert node.sites.edit(s["id"], SiteEdit(name="Club"))["tags"] == {"amenity": "theatre"}
        e = node.sites.edit(s["id"], SiteEdit(tags="", osm=None))
        assert e["tags"] == {} and e["osm"] is None and e["crawl_profiles"] == []

    asyncio.run(go())


def test_the_old_name_types_is_still_understood() -> None:
    body = SiteIn.model_validate({"url": "a.example", "types": ["bedrijf"]})
    assert body.profiles == ["bedrijf"]  # translated when the site is stored (clean)
    assert clean(body.profiles) == ["business"]
    assert SiteEdit.model_validate({"types": ["nieuws"]}).profiles == ["nieuws"]


def test_sites_with_a_profile_are_crawled_again_when_due(node: AskedNode) -> None:
    plain = node.sites.add(SiteIn(url="a.example", crawl=False))
    daily = node.sites.add(SiteIn(url="b.example", profiles=["news"], crawl=False))
    monthly = node.sites.add(SiteIn(url="c.example", tags={"amenity": "doctors"}, crawl=False))  # from its tags
    now = time.time()
    for s, ago_h in ((plain, 1000), (daily, 25), (monthly, 25)):
        node.sites.get(s["id"])["last_crawl"] = now - ago_h * 3600
    assert node.sites.due(now) == [daily["id"]]          # no profile: only by hand
    node.sites.get(monthly["id"])["last_crawl"] = now - 31 * 24 * 3600
    assert set(node.sites.due(now)) == {daily["id"], monthly["id"]}
    # a crawl a restart cut off is taken up again, also before the site's first crawl and without a profile
    for s in (plain, monthly):
        node.sites.get(s["id"])["state"] = "interrupted"
    node.sites.get(plain["id"]).pop("last_crawl")
    assert set(node.sites.due(now)) == {plain["id"], daily["id"], monthly["id"]}
    node.sites.get(plain["id"])["state"] = node.sites.get(monthly["id"])["state"] = "done"
    # removed and put back: the profiles, tags and object come back too
    asyncio.run(node.sites.remove(daily["id"]))
    back = node.sites.include("https://b.example/")["site"]
    assert back["profiles"] == ["news"]
    asyncio.run(node.sites.remove(monthly["id"]))
    back = node.sites.include("https://c.example/")["site"]
    assert back["tags"] == {"amenity": "doctors"} and back["crawl_profiles"] == ["business"]


def test_sites_stored_with_types_are_converted_once(node: AskedNode) -> None:
    s = node.sites.add(SiteIn(url="a.example", crawl=False))
    gone = node.sites.add(SiteIn(url="b.example", crawl=False))
    asyncio.run(node.sites.remove(gone["id"]))
    node.sites.db.flush()
    # as a node from before OSM tags wrote them
    path = Path(node.cfg.sites_file or "").parent / "node.sqlite"
    with sqlite3.connect(path) as db:
        value = json.loads(db.execute("SELECT value FROM sites WHERE id = ?", (s["id"],)).fetchone()[0])
        for k in ("profiles", "tags", "osm"):
            value.pop(k, None)
        value["types"] = ["vereniging", "nieuws"]
        db.execute("UPDATE sites SET value = ? WHERE id = ?", (json.dumps(value), s["id"]))
        ex = json.loads(db.execute("SELECT value FROM excluded").fetchone()[0])
        for k in ("profiles", "tags", "osm"):
            ex.pop(k, None)
        ex["types"] = ["bedrijf"]
        db.execute("UPDATE excluded SET value = ?", (json.dumps(ex),))
    again = SiteManager(node, node.cfg.sites_file, {"per_host_delay_s": 0})
    site = again.public(again.get(s["id"]))
    assert site["profiles"] == ["website", "news"] and site["tags"] == {} and "types" not in site
    assert again.excluded[0]["profiles"] == ["business"] and "types" not in again.excluded[0]
    again.db.flush()
    stored = again.stored()  # written back in the new shape
    assert all("types" not in x for x in stored["sites"]) and all("types" not in e for e in stored["excluded"])
    assert next(x for x in stored["sites"] if x["id"] == s["id"])["profiles"] == ["website", "news"]


def test_discovery_keeps_the_osm_object_and_its_tags(monkeypatch: pytest.MonkeyPatch) -> None:
    answer = {"elements": [
        {"type": "node", "id": 123, "lat": 51.66, "lon": 5.29,
         "tags": {"name": "Huisartsenpraktijk Vught", "amenity": "doctors", "healthcare": "doctor",
                  "website": "https://huisarts-vught.example/", "opening_hours": "Mo-Fr 08:00-17:00"}},
        {"type": "way", "id": 9, "center": {"lat": 51.65, "lon": 5.3},
         "tags": {"name": "Tennisclub", "club": "sport", "sport": "tennis", "website": "https://tc.example"}}]}

    def post(url: str, **kw: Any) -> httpx.Response:
        return httpx.Response(200, json=answer, request=httpx.Request("POST", url))

    monkeypatch.setattr(discover.httpx, "post", post)
    cfg: dict[str, Any] = {"boundary": {"osm_admin_level": 8, "osm_name": "Vught"}, "discovery": {}}
    doctor, club = discover.from_osm(cfg, "test")
    assert doctor.osm == "node/123" and doctor.tags == {"amenity": "doctors", "healthcare": "doctor"}
    assert doctor.categories == ["amenity=doctors", "healthcare=doctor"]  # on its documents, as before
    assert club.osm == "way/9" and club.tags == {"club": "sport", "sport": "tennis"}
    # the same website found twice: the first object is kept, the tags combined
    merged = merge_seeds([SiteSeed("https://tc.example/", tags={"club": "sport"}, osm="way/9"),
                          SiteSeed("https://tc.example/", tags={"leisure": "pitch"}, osm="node/1")])
    assert len(merged) == 1 and merged[0].osm == "way/9" and merged[0].tags == {"club": "sport", "leisure": "pitch"}


def test_tags_one_per_line_keep_the_semicolons_of_their_values() -> None:
    from geofed.sitetypes import clean_tags
    assert clean_tags("amenity=doctors; healthcare=doctor") == {"amenity": "doctors", "healthcare": "doctor"}
    # one per line (the tag editor's text): ";" separates values within a tag, as in OSM
    assert clean_tags("amenity=restaurant\ncuisine=french;wine_bar\nopening_hours=Mo-Fr 09:00-17:00; Sa 10:00-12:00\n") == {
        "amenity": "restaurant", "cuisine": "french;wine_bar", "opening_hours": "Mo-Fr 09:00-17:00; Sa 10:00-12:00"}
    assert clean_tags("cuisine=french;wine_bar\n") == {"cuisine": "french;wine_bar"}
    with pytest.raises(TypeError_):
        clean_tags("amenity=restaurant\nkapotte regel\n")
