"""A website's own phone, e-mail, address and opening hours, from the crawl: first class next to
what OpenStreetMap says (sites.contact_of: the crawl wins, OSM fills the gaps)."""
import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from geofed import osm
from geofed.crawler.extract import extract, opening_hours
from geofed.node import Config, Node
from geofed.sites import SiteIn, SiteManager, same

ROOT = Path(__file__).resolve().parent.parent


def ld(*objects: dict[str, Any]) -> str:
    return f'<script type="application/ld+json">{json.dumps({"@context": "https://schema.org", "@graph": list(objects)})}</script>'


def test_schema_org_first_then_the_links() -> None:
    html = ('<a href="tel:+31%2073%20999%209999">bel</a><a href="mailto:Info@Bakker.example?subject=hoi">mail</a>' +
            ld({"@type": "Event", "name": "Markt", "telephone": "06 12345678", "email": "markt@x.example"},
               {"@type": "Bakery", "name": "Bakker", "telephone": "073-1234567",
                "openingHours": ["Mo-Fr 08:00-17:00", "Sa 09:00-12:00"]}))
    c = extract(html, "https://bakker.example/").contact
    # the bakery's, not the event's; its e-mail from the link, in lower case
    assert c == {"phone": "073-1234567", "opening_hours": "Mo-Fr 08:00-17:00; Sa 09:00-12:00",
                 "email": "info@bakker.example"}
    # nested (a website's publisher), and only links: the first that is a number
    nested = ld({"@type": "WebSite", "publisher": {"@type": "Organization", "email": "mailto:post@club.example"}})
    assert extract(nested, "https://club.example/").contact == {"email": "post@club.example"}
    links = '<a href="tel:112">x</a><a href="tel:+31 (0)73 - 612 34 56">y</a><a href="mailto:geen-adres">z</a>'
    assert extract(links, "https://x.example/").contact == {"phone": "+31 (0)73 - 612 34 56"}
    assert extract("<p>niets</p>", "https://x.example/").contact == {}


def test_schema_org_lists_give_their_first_valid_value() -> None:
    # schema.org allows several values: "telephone": ["+31…"] (derouw.nl) is a number, not "['+31…']"
    listed = ld({"@type": "Bakery", "name": "Patisserie", "telephone": ["geen", "+31736561463", "+31730000000"],
                 "email": ["Info@Patisserie.example"]})
    assert extract(listed, "https://patisserie.example/").contact == {
        "phone": "+31736561463", "email": "info@patisserie.example"}
    # written out as text it is no number; the next crawl's value is no change from it
    assert extract(ld({"@type": "Bakery", "telephone": "['+31736561463']"}), "https://p.example/").contact == {}
    assert same("phone", "['+31736561463']", "+31736561463")


def test_opening_hours_specification_becomes_osm_syntax() -> None:
    spec = [{"@type": "OpeningHoursSpecification", "dayOfWeek": [f"https://schema.org/{d}" for d in
             ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")], "opens": "08:00:00", "closes": "17:00:00"},
            {"dayOfWeek": "Saturday", "opens": "09:00", "closes": "12:00"},
            {"dayOfWeek": "Saturday", "opens": "13:00", "closes": "16:00"},
            {"dayOfWeek": "Monday", "opens": "10:00", "closes": "12:00",
             "validFrom": "2026-12-24", "validThrough": "2026-12-24"}]          # Christmas: not the usual week
    assert opening_hours({"openingHoursSpecification": spec}) == "Mo-Fr 08:00-17:00; Sa 09:00-12:00,13:00-16:00"
    two = [{"dayOfWeek": d, "opens": "09:00", "closes": "17:00"} for d in ("Monday", "Wednesday", "Thursday")]
    assert opening_hours({"openingHoursSpecification": two}) == "Mo 09:00-17:00; We,Th 09:00-17:00"
    assert opening_hours({"openingHoursSpecification": {"dayOfWeek": "Sunday", "opens": "x"}}) is None


def test_the_same_written_differently_is_no_difference() -> None:
    assert same("phone", "+31 73 123 4567", "073-1234567") and same("phone", "+31 (0)73 1234567", "0031731234567")
    assert not same("phone", "073 123 4567", "073 123 4568")
    assert same("address", "Markt 1, 5261 AA Vught", "Markt 1, 5261AA Vught") and same("email", "Info@x.nl", "info@x.nl")


PAGES = {
    "/": '<html><body><h1>Bakker Vught</h1><p>Brood en banket.</p><a href="/contact">Contact</a>'
         '<a href="/brood">Brood</a><a href="tel:0739999999">Bel ons</a></body></html>',
    "/contact": '<html><body><h1>Contact</h1><p>Markt 1, 5261 AA Vught</p>' +
                ld({"@type": "Bakery", "email": "info@bakker.example", "telephone": "073 111 1111",
                    "openingHoursSpecification": [{"dayOfWeek": d, "opens": "08:00", "closes": "18:00"} for d in
                                                  ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")]}) +
                '</body></html>',
    "/brood": '<html><body><h1>Brood</h1><p>Vers.</p><a href="tel:0612345678">bestel</a></body></html>',
}


CONTACT = PAGES["/contact"]


@pytest.fixture
def node(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Node:
    monkeypatch.setenv("GEOFED_NODE_ID", "vught")
    monkeypatch.setenv("GEOFED_REGION", str(ROOT / "regions" / "vught.geojson"))
    monkeypatch.setenv("GEOFED_DATA_DIR", str(tmp_path))

    def handler(r: httpx.Request) -> httpx.Response:
        body = PAGES.get(r.url.path) if r.url.host == "bakker.example" else None
        return httpx.Response(200, text=body, headers={"content-type": "text/html"}) if body else httpx.Response(404)
    n = Node(Config())
    n.sites = SiteManager(n, n.cfg.sites_file, {"per_host_delay_s": 0, "concurrency": 2},
                          client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return n


def test_the_crawl_finds_them_and_wins_over_openstreetmap(node: Node) -> None:
    async def go() -> dict[str, Any]:
        node.http = httpx.AsyncClient()
        s = node.sites.add(SiteIn(url="bakker.example", name="Bakker"))
        await node.sites.tasks[s["id"]]
        return node.sites.get(s["id"])

    site = asyncio.run(go())
    # the homepage's number first; the contact page adds the rest; a product page's number not
    assert site["crawled"] == {"phone": "0739999999", "email": "info@bakker.example",
                               "opening_hours": "Mo-Fr 08:00-18:00", "address": "Markt 1, 5261 AA Vught"}
    place = osm.place_of({"type": "node", "id": 7, "lat": 51.6534, "lon": 5.2925, "tags": {
        "name": "Bakker", "shop": "bakery", "website": "https://bakker.example/", "phone": "+31 73 999 9999",
        "email": "bakker@elders.example", "opening_hours": "Mo-Sa 08:00-18:00"}})
    assert place
    node.sites.import_osm([place])
    c = node.sites.public(node.sites.get(site["id"]))["contact"]
    assert c["phone"] == {"value": "0739999999", "source": "crawl"}            # the same number: no difference
    assert c["email"] == {"value": "info@bakker.example", "source": "crawl", "osm": "bakker@elders.example"}
    assert c["opening_hours"] == {"value": "Mo-Fr 08:00-18:00", "source": "crawl", "osm": "Mo-Sa 08:00-18:00"}

    # a later crawl: what it finds again wins, what it no longer finds (an unchanged page answers
    # 304 and isn't read) stays
    node.sites.sites[site["id"]]["crawled"]["phone"] = "0730000000"
    PAGES["/contact"] = "<html><body><h1>Contact</h1><p>Bel of mail ons.</p></body></html>"
    try:
        async def again() -> None:
            node.sites.start(site["id"])
            await node.sites.tasks[site["id"]]
        asyncio.run(again())
    finally:
        PAGES["/contact"] = CONTACT
    crawled = node.sites.get(site["id"])["crawled"]
    assert crawled["phone"] == "0739999999" and crawled["email"] == "info@bakker.example"


def test_a_change_on_the_website_is_remembered_and_shown_to_the_operator(node: Node) -> None:
    """A business is crawled weekly to catch changes: a new value wins, and when it changed and
    what it was are kept (only for the operator)."""
    async def crawl(sid: str = "") -> str:
        if not sid:
            sid = str(node.sites.add(SiteIn(url="bakker.example", name="Bakker", tags="shop=bakery"))["id"])
        else:
            node.sites.start(sid, force=True)
        await node.sites.tasks[sid]
        return sid

    async def go() -> None:
        node.http = httpx.AsyncClient()
        sid = await crawl()
        first = node.sites.public(node.sites.get(sid))
        assert first["crawl_profiles"] == ["business"] and first["profile"]["every_h"] == 7 * 24
        assert "contact_changes" not in first and "changed" not in first["contact"]["opening_hours"]
        PAGES["/contact"] = ('<html><body><h1>Contact</h1><p>Markt 1, 5261 AA Vught</p>' +  # open on Saturdays now
                             ld({"@type": "Bakery", "email": "Info@Bakker.example", "telephone": "073 111 1111",
                                 "openingHoursSpecification": [{"dayOfWeek": d, "opens": "08:00", "closes": "18:00"} for d in
                                                               ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday",
                                                                "Saturday")]}) + '</body></html>')
        try:
            await crawl(sid)
        finally:
            PAGES["/contact"] = CONTACT
        s = node.sites.public(node.sites.get(sid))
        # the opening hours changed; the e-mail is only written differently: no change
        assert [(x["field"], x["old"], x["new"]) for x in s["contact_changes"]] == [
            ("opening_hours", "Mo-Fr 08:00-18:00", "Mo-Sa 08:00-18:00")]
        oh = s["contact"]["opening_hours"]
        assert oh["value"] == "Mo-Sa 08:00-18:00" and oh["was"] == "Mo-Fr 08:00-18:00" and oh["changed"] > 0
        # visitors see the opening hours, not their history or how the site is crawled
        seen = next(x for x in node.sites.list(operator=False) if x["id"] == sid)
        assert seen["contact"]["opening_hours"]["value"] == "Mo-Sa 08:00-18:00"
        assert "contact_changes" not in seen and "crawl_profiles" not in seen

    asyncio.run(go())


def test_only_the_newest_changes_are_kept() -> None:
    from geofed.sites import MAX_CHANGES, contact_changed
    s: dict[str, Any] = {"crawled": {"phone": "0730000000"}}
    for i in range(MAX_CHANGES + 5):
        new = f"07300000{i + 10:02d}"
        contact_changed(s, {"phone": new}, now=float(i + 1))
        s["crawled"]["phone"] = new
    assert len(s["contact_changes"]) == MAX_CHANGES and s["contact_changes"][-1]["at"] == MAX_CHANGES + 5
    contact_changed(s := {"crawled": {}}, {"phone": "0731234567"})  # given for the first time: no change
    assert "contact_changes" not in s


def test_a_business_result_carries_the_place(node: Node) -> None:
    """A result from a business brings the place: name, website, OSM object and contact details
    with opening hours, the website's own first, then the tags the operator set."""
    from geofed.node import InternalQuery

    async def go() -> dict[str, Any]:
        node.http = httpx.AsyncClient()
        s = node.sites.add(SiteIn(url="bakker.example", name="Bakker", osm="node/7",
                                  tags="shop=bakery\nwheelchair=yes\nopening_hours=Mo-Sa 07:00-17:00\ncontact:email=winkel@bakker.example\n"))
        await node.sites.tasks[s["id"]]
        res = await node.tree_search(InternalQuery(terms=["brood"], k=5))
        return res["hits"][0]

    hit = asyncio.run(go())
    place = hit["site_place"]
    assert place["name"] == "Bakker" and place["url"] == "https://bakker.example/" and place["osm"] == "node/7"
    # the website's own opening hours and e-mail win over the tags; the tags are shown with it
    assert place["contact"]["opening_hours"] == "Mo-Fr 08:00-18:00" and place["contact"]["email"] == "info@bakker.example"
    assert hit["site_tags"]["wheelchair"] == "yes"
    assert "location" in place  # its address, found on the website


def test_the_operators_tags_fill_what_the_website_does_not_say(node: Node) -> None:
    from geofed.sites import contact_of, place_card
    s = node.sites.add(SiteIn(url="raadhuis.example", name="Raadhuis", crawl=False,
                              tags="amenity=townhall\nphone=073 123 4567\nopening_hours=Mo-Fr 09:00-12:00\n"))
    c = contact_of(node.sites.get(s["id"]))
    assert c["phone"] == {"value": "073 123 4567", "source": "tags"}
    assert c["opening_hours"]["source"] == "tags"
    assert place_card(node.sites.get(s["id"]))["contact"]["phone"] == "073 123 4567"
    # a town hall is a place too: its results carry it, with what its tags say
    node.sites.doc_site["doc-1"] = s["id"]
    assert node.sites.site_of_doc("doc-1")["site_place"]["contact"]["opening_hours"] == "Mo-Fr 09:00-12:00"
    # a news site without a place, and a general website, don't
    news = node.sites.add(SiteIn(url="nieuws.example", profiles=["news"], crawl=False))
    general = node.sites.add(SiteIn(url="landelijk.example", local=False, tags="office=newspaper", crawl=False))
    node.sites.doc_site.update({"doc-2": news["id"], "doc-3": general["id"]})
    assert "site_place" not in node.sites.site_of_doc("doc-2") and "site_place" not in node.sites.site_of_doc("doc-3")
    library = node.sites.add(SiteIn(url="bieb.example", osm="way/5", crawl=False))  # an OSM object, no tags yet
    node.sites.doc_site["doc-4"] = library["id"]
    assert node.sites.site_of_doc("doc-4")["site_place"]["osm"] == "way/5"


def test_a_page_of_a_place_without_a_spot_of_its_own_is_at_the_place(node: Node) -> None:
    """A page of a place that has no position of its own (webshop.derouw.nl/) is shown at the
    place, not as being about the whole area; one with its own position, or a news item, keeps that."""
    from geofed.node import InternalQuery
    s = node.sites.add(SiteIn(url="patisserie.example", name="Patisserie", tags="shop=pastry", crawl=False,
                              lat=51.6582, lon=5.2970))
    docs: list[dict[str, Any]] = [{"id": "p-home", "title": "Taart", "body": "taart", "url": "https://patisserie.example/"},
            {"id": "p-own", "title": "Taart", "body": "taart", "url": "https://patisserie.example/winkel2",
             "location": {"lat": 51.66, "lon": 5.31}},
            {"id": "p-news", "title": "Taart", "body": "taart", "url": "https://patisserie.example/nieuws",
             "kind": "news", "date": "2026-12-01"}]
    for d in docs:
        node.index.put(d, node.id)
        node.sites.doc_site[d["id"]] = s["id"]

    async def go() -> dict[str, dict[str, Any]]:
        node.http = httpx.AsyncClient()
        res = await node.tree_search(InternalQuery(terms=["taart"], k=5))
        return {h["id"]: h for h in res["hits"]}
    hits = asyncio.run(go())
    assert hits["p-home"]["location"] == {"lat": 51.6582, "lon": 5.297} and "area" not in hits["p-home"]
    assert hits["p-own"]["location"] == {"lat": 51.66, "lon": 5.31}
    assert not hits["p-news"].get("location")
