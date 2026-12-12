"""Place names, and general websites that only give their articles about the region."""
import asyncio
import math
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from geofed.node import Config, Node
from geofed.places import Matcher, PlacesError, clean_names
from geofed.sites import SiteError, SiteIn, SiteManager


class AskedNode(Node):
    asked: list[str]  # the URLs the crawl fetched


ROOT = Path(__file__).resolve().parent.parent
NAMES = [{"name": "Vught", "strength": "strong"}, {"name": "Helvoirt", "strength": "strong"},
         {"name": "Cromvoirt", "strength": "strong"}, {"name": "Laar", "strength": "weak"},
         {"name": "Centrum", "strength": "off"}]


def test_cbs_wording_becomes_place_names() -> None:
    assert clean_names("Verspr huizen Brokkenbroek en Laar") == ["Brokkenbroek", "Laar"]
    assert clean_names("Taalstraat en omgeving") == ["Taalstraat"]
    assert clean_names("Vughtse Heide en Lunetten") == ["Vughtse Heide", "Lunetten"]
    assert clean_names("Wijk 01 Vught-Zuid") == ["Vught-Zuid"]
    assert clean_names("Verspr huizen Gijzel Raam en Molenstr") == ["Gijzel Raam"]   # "Molenstr": abbreviated
    assert clean_names("Centrum") == [] and clean_names("Villapark") == []


def test_when_a_page_is_about_the_region() -> None:
    m = Matcher(NAMES, ["5261", "5268"])
    assert m.about("Brand in woning Helvoirt", "De brandweer rukte uit.")[0]
    assert m.about("Nieuwe bakker", "In het centrum van Vught opent een bakker.")[0]            # in the opening
    assert m.about("Vughtse kermis", "")[0] and m.about("Vughtenaren protesteren", "")[0]        # word forms
    assert not m.about("Vughterstraat afgesloten", "In Den Bosch is de Vughterstraat dicht.")[0]  # not Vught
    passing = "Bakkerij verhuist. " + "x " * 400 + "Een collega uit Vught. Ook in Vught. En Vught."
    assert not m.about("Worstenbroodjes naar Den Bosch", passing)[0]                             # three passing mentions
    assert m.about("Worstenbroodjes", passing + " Vught.")[0]                                    # four: it is about Vught
    assert m.about("Feest", "Aan de Kerkstraat.", ["5268AB"])[0]                                 # a postcode of the region
    assert not m.about("Laar viert feest", "")[0]                                                # weak alone: Laar is elsewhere too
    assert m.about("Laar viert feest", "x " * 400 + "Het buurtschap bij Helvoirt.")[0]           # weak + strong
    assert not m.about("Centrum", "")[0]
    assert m.candidate("Brand in Helvoirt") and m.candidate("", "https://nos.nl/artikel/123-brand-in-vught")
    assert not m.candidate("Vughterstraat afgesloten", "https://x.nl/vughterstraat-afgesloten")


SITEMAP = """<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"
 xmlns:news="http://www.google.com/schemas/sitemap-news/0.9">
 <url><loc>https://nieuws.example/artikel/1-brand-helvoirt</loc><news:news><news:publication_date>2099-01-01</news:publication_date>
   <news:title>Grote brand in Helvoirt</news:title></news:news></url>
 <url><loc>https://nieuws.example/artikel/2-kabinet</loc><news:news><news:title>Kabinet valt</news:title></news:news></url>
 <url><loc>https://nieuws.example/artikel/3-vughterstraat</loc><news:news><news:title>Vughterstraat dicht</news:title></news:news></url>
 <url><loc>https://nieuws.example/artikel/4-vught-noemt</loc><news:news><news:title>Vught in het nieuws</news:title></news:news></url>
</urlset>"""
FEED = """<?xml version="1.0"?><rss><channel><item><title>Cromvoirt krijgt glasvezel</title>
 <link>https://nieuws.example/artikel/5-cromvoirt</link></item></channel></rss>"""


def article(title: str, body: str) -> str:
    return f"<html><head><title>{title}</title></head><body><article><h1>{title}</h1><p>{body}</p></article></body></html>"


NEWS = {
    "/robots.txt": "User-agent: *\nDisallow: /zoeken\nSitemap: https://nieuws.example/sitemap-news.xml\n",
    "/sitemap-news.xml": SITEMAP,
    "/": '<html><head><title>Nieuws</title><link rel="alternate" type="application/rss+xml" href="/feed"></head>'
         '<body><a href="/artikel/2-kabinet">kabinet</a></body></html>',
    "/feed": FEED,
    "/lokaal/vught": '<html><head><title>Vught</title></head><body><a href="/artikel/6-markt">markt</a>'
                     '<a href="/artikel/7-eindhoven">eindhoven</a></body></html>',
    "/artikel/1-brand-helvoirt": article("Grote brand in Helvoirt", "Een boerderij brandde af."),
    "/artikel/2-kabinet": article("Kabinet valt", "Den Haag. Vught wordt niet genoemd."),
    "/artikel/4-vught-noemt": article("Vught in het nieuws", "Een stuk over Vught."),
    "/artikel/5-cromvoirt": article("Cromvoirt krijgt glasvezel", "Snel internet."),
    "/artikel/6-markt": article("Weekmarkt", "De weekmarkt in Vught verhuist naar de Markt."),
    "/artikel/7-eindhoven": article("Lichtjesroute", "In Eindhoven is een lichtjesroute."),
}


@pytest.fixture
def node(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AskedNode:
    for k, v in {"GEOFED_NODE_ID": "vught", "GEOFED_REGION": str(ROOT / "regions" / "vught.geojson"),
                 "GEOFED_DATA_DIR": str(tmp_path)}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("GEOFED_CRAWL_CONFIG", raising=False)
    n = AskedNode(Config())
    n.asked = []

    def handler(request: httpx.Request) -> httpx.Response:
        n.asked.append(str(request.url))
        if request.url.host == "nieuws.example":
            body = NEWS.get(request.url.path)
        elif request.url.host == "club.example":
            body = {"/": '<html><head><title>Club</title></head><body><p>Club in Vught</p>'
                         '<a href="https://www.sponsor.example/">sponsor</a><a href="https://facebook.com/club">fb</a>'
                         '<a href="/leden">leden</a></body></html>',
                    "/leden": "<html><head><title>Leden</title></head><body><p>Lid worden</p></body></html>"}.get(request.url.path)
        else:
            return httpx.Response(500, text="the crawl left the website")
        if body is None:
            return httpx.Response(404)
        kind = "application/xml" if request.url.path.endswith((".xml", "/feed")) else "text/html"
        return httpx.Response(200, text=body, headers={"content-type": kind})

    n.sites = SiteManager(n, n.cfg.sites_file, {"per_host_delay_s": 0, "concurrency": 1},
                          client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return n


def test_a_general_website_gives_only_its_articles_about_the_region(node: AskedNode) -> None:
    node.places.update(NAMES, ["5261"])

    async def go() -> dict[str, Any]:
        node.http = httpx.AsyncClient()
        s = node.sites.add(SiteIn(url="nieuws.example", local=False, scope="/lokaal/vught"))
        await node.sites.tasks[s["id"]]
        return node.sites.get(s["id"])

    s = asyncio.run(go())
    docs = {node.index.docs[i].data["url"]: node.index.docs[i] for i in s["doc_ids"]}
    assert set(docs) == {"https://nieuws.example/artikel/1-brand-helvoirt", "https://nieuws.example/artikel/4-vught-noemt",
                         "https://nieuws.example/artikel/5-cromvoirt", "https://nieuws.example/artikel/6-markt"}
    assert all(d.data.get("location") is None for d in docs.values())   # region level: about the whole area
    fetched = {u for u in node.asked}
    assert "https://nieuws.example/artikel/2-kabinet" not in fetched      # not a candidate: never fetched
    assert "https://nieuws.example/artikel/3-vughterstraat" not in fetched
    assert "https://nieuws.example/artikel/7-eindhoven" in fetched        # on the section page, but not about Vught
    assert s["state"] == "done" and s["last_stats"]["lookup"]["candidates"] == 5


def test_links_to_other_websites_become_suggestions(node: AskedNode) -> None:
    async def go() -> None:
        node.http = httpx.AsyncClient()
        s = node.sites.add(SiteIn(url="club.example"))
        await node.sites.tasks[s["id"]]

    asyncio.run(go())   # the handler fails the test if the crawl leaves club.example
    sugg = node.sites.suggestion_list()
    assert [x["host"] for x in sugg] == ["sponsor.example"]              # facebook is never suggested
    assert sugg[0]["from"] == ["club.example"] and sugg[0]["url"] == "https://www.sponsor.example/"
    node.sites.dismiss("sponsor.example", "brand")
    assert node.sites.suggestion_list() == []
    # a dismissed suggestion is kept, listed apart with why, and can be put back
    [dis] = node.sites.dismissed_list()
    assert {k: v for k, v in dis.items() if k != "at"} == {**sugg[0], "reason": "brand"}
    node.sites.undismiss("sponsor.example")
    assert node.sites.suggestion_list() == sugg and node.sites.dismissed_list() == []
    with pytest.raises(KeyError):
        node.sites.undismiss("sponsor.example")


def test_links_to_a_dismissed_website_are_still_counted(node: AskedNode) -> None:
    """Dismissed before its links were kept (an older version threw them away): the next crawl
    of a site linking to it fills them in again, and it is still not suggested."""
    node.sites.dismissed["sponsor.example"] = {}
    assert node.sites.dismissed_list() == [{"host": "sponsor.example", "url": "https://sponsor.example",
                                            "links": 0, "from": []}]
    s = node.sites.add(SiteIn(url="club.example", crawl=False))
    node.sites._collect(node.sites.get(s["id"]), {"sponsor.example": {"url": "https://www.sponsor.example/", "n": 2}})
    assert node.sites.dismissed_list() == [{"host": "sponsor.example", "url": "https://www.sponsor.example/",
                                            "links": 2, "from": ["club.example"]}]
    assert node.sites.suggestion_list() == []


def test_every_suggestion_is_listed(node: AskedNode) -> None:
    """Not only the first 100: the page shows them in pages, and its count is the real one."""
    for i in range(150):
        node.sites.suggestions[f"site{i}.example"] = {"url": f"https://site{i}.example/", "n": 1, "from": []}
    assert len(node.sites.suggestion_list()) == 150
    node.sites.dismiss("site7.example")
    assert len(node.sites.suggestion_list()) == 149
    assert [x["host"] for x in node.sites.dismissed_list()] == ["site7.example"]


def test_the_place_list_needs_a_strong_name(node: AskedNode) -> None:
    assert node.places.public()["names"] == [{"name": "Vught", "strength": "strong", "source": "gemeente"}]
    with pytest.raises(PlacesError):
        node.places.update([{"name": "Laar", "strength": "weak"}])


def test_street_names_come_from_the_locatieserver_page_by_page() -> None:
    import asyncio
    from types import SimpleNamespace

    from geofed.places import PlaceList

    asked: list[tuple[str, list[str], int]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params["start"])
        asked.append((request.url.path, request.url.params.get_list("fq"), start))
        docs = [{"straatnaam": f"Straat {i}"} for i in range(start, min(start + 100, 150))] + [{"straatnaam": "Straat 1"}]
        return httpx.Response(200, json={"response": {"numFound": 150, "docs": docs}})

    async def go() -> list[str] | None:
        node = SimpleNamespace(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
                               geocoder=SimpleNamespace(pdok="http://pdok.test/ls"))
        return await PlaceList(cast(Node, node), None)._streets("GM0865")

    streets = asyncio.run(go())
    assert streets is not None
    assert len(streets) == 150 and "Straat 149" in streets
    assert asked == [("/ls/free", ["type:weg", "gemeentecode:0865"], 0), ("/ls/free", ["type:weg", "gemeentecode:0865"], 100)]


@pytest.mark.parametrize("reply", [
    httpx.Response(200, text="<ows:ExceptionReport>overbelast</ows:ExceptionReport>"),  # a count asked, no count given
    httpx.Response(200, text="<html>onderhoud</html>", headers={"content-type": "text/html"}),  # JSON asked
])
def test_an_odd_answer_from_pdok_is_a_message_not_a_crash(reply: httpx.Response) -> None:
    from types import SimpleNamespace

    from geofed.places import BAG, PlaceList

    async def go() -> None:
        node = SimpleNamespace(client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _: reply)))
        places = PlaceList(cast(Node, node), None)
        if reply.text.startswith("<html>"):
            await places._wfs(BAG, {"typeName": "bag:woonplaats", "outputFormat": "application/json"})
        else:
            await places._count(BAG, "bag:woonplaats", "woonplaats", "Vught")

    with pytest.raises(PlacesError, match="onverwacht antwoord"):
        asyncio.run(go())


def test_street_and_site_names_are_known_words(node: AskedNode) -> None:
    node.places.data["streets"] = ["Taalstraat", "Van Miertstraat"]
    node.places._known = (-math.inf, frozenset())
    words = node.places.known_words()
    assert {"taalstraat", "miertstraat"} <= words and "van" not in words


def test_a_dismissed_suggestion_keeps_why(node: AskedNode) -> None:
    """The operator picks a reason (and with "other" writes one); it is kept, can be changed,
    and goes when the suggestion is put back."""
    node.sites.suggestions["cdn.example"] = {"url": "https://cdn.example/", "n": 4, "from": []}
    with pytest.raises(SiteError):
        node.sites.dismiss("cdn.example", "nonsense")
    with pytest.raises(SiteError):
        node.sites.dismiss("cdn.example", "other", "  ")  # "other" without a note
    assert node.sites.dismissed == {}
    node.sites.dismiss("cdn.example", "cdn")
    assert node.sites.dismissed_list()[0]["reason"] == "cdn"
    node.sites.dismiss("cdn.example", "other", " lettertypen van de gemeente ")  # changed
    [dis] = node.sites.dismissed_list()
    assert (dis["reason"], dis["note"]) == ("other", "lettertypen van de gemeente")
    node.sites.undismiss("cdn.example")
    assert node.sites.dismissed == {} and node.sites.suggestion_list()[0]["host"] == "cdn.example"
