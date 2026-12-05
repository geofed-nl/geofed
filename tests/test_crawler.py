"""Crawler tests against fictitious websites served from memory (no network)."""
import asyncio
import json
import time
from pathlib import Path

import httpx

from geofed.crawler.crawl import Crawler
from geofed.crawler.discover import SiteSeed, merge_seeds
from geofed.crawler.extract import extract, normalize_url
from geofed.crawler.geoparse import Gazetteer
from geofed.federation import Peer, Registry
from geofed.geo import Region

ROOT = Path(__file__).resolve().parent.parent
CFG = json.loads((ROOT / "crawl" / "vught.json").read_text())
VUGHT = Region(json.loads((ROOT / "regions" / "vught.geojson").read_text()))
BOSCH = Region(json.loads((ROOT / "regions" / "s-hertogenbosch.geojson").read_text()))


def html(title, body, links=(), extra_head=""):
    a = "".join(f'<a href="{l}">{l}</a>' for l in links)
    return f"<html lang='nl'><head><title>{title}</title>{extra_head}</head><body><p>{body}</p>{a}</body></html>"


JSONLD = ('<script type="application/ld+json">{"@type":"LocalBusiness","geo":'
          '{"latitude":51.632,"longitude":5.231},"address":{"postalCode":"5268 AA"}}</script>')

SITES = {
    # a local site from OpenStreetMap: everything gets indexed
    "gemeente.example": {
        "/": html("Gemeente Test", "Welkom", ["/afval", "/contact", "/private/x", "https://voetbal.example/",
                                              "https://facebook.com/gemeente"]),
        "/afval": html("Afvalkalender", "Wanneer wordt het afval opgehaald?", ["/"]),
        "/contact": html("Contact", "Raadhuis, Leeuwensteinplein 5, 5261 AA Vught"),
        "/private/x": html("secret", "should be blocked by robots"),
        "/robots.txt": "User-agent: *\nDisallow: /private/",
    },
    # unknown site, discovered through a link; promoted because of its Vught postcode
    "voetbal.example": {
        "/": html("VV Voetbal", "Sportpark De Loonsebaan, 5263 CD Vught. Teams en uitslagen.", ["/teams"]),
        "/teams": html("Teams", "Senioren en jeugd"),
    },
    # a regional news site with a Vught section (scoped seed)
    "nieuws.example": {
        "/lokaal/vught": html("Nieuws uit Vught", "Laatste berichten",
                              ["/nieuws/1", "/nieuws/2", "/lokaal/eindhoven"]),
        "/nieuws/1": html("Brug bij Fort Isabella in Vught open", "De nieuwe brug in Vught is geopend.",
                          ["https://winkel-denbosch.example/"]),
        "/nieuws/2": html("File in Eindhoven", "Druk op de ring"),
        "/lokaal/eindhoven": html("Nieuws uit Eindhoven", "Berichten", ["/nieuws/3"]),
        "/nieuws/3": html("Eindhoven nieuws", "niet relevant"),
    },
    # mentions Vught once, no local evidence → not indexed, not promoted
    "winkel-denbosch.example": {
        "/": html("Winkel Den Bosch", "Wij bezorgen ook in Vught.", ["/assortiment"]),
        "/assortiment": html("Assortiment", "Fietsen"),
    },
    # local business with schema.org coordinates in Helvoirt
    "bakker.example": {
        "/": html("Bakkerij", "Vers brood", [], JSONLD),
    },
}


def handler(request: httpx.Request) -> httpx.Response:
    site = SITES.get(request.url.host.removeprefix("www."), {})
    body = site.get(request.url.path)
    if body is None:
        return httpx.Response(404, text="not found")
    ctype = "text/plain" if request.url.path == "/robots.txt" else "text/html; charset=utf-8"
    return httpx.Response(200, text=body, headers={"content-type": ctype})


def run_crawl():
    cfg = json.loads(json.dumps(CFG))
    cfg["crawl"].update(per_host_delay_s=0, concurrency=4)
    docs = []

    async def sink(batch):
        docs.extend(batch)

    async def go():
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)
        crawler = Crawler(cfg, Gazetteer(cfg["gazetteer"], VUGHT), sink, client)
        seeds = [
            SiteSeed("https://gemeente.example/", "Gemeente", 51.6535, 5.29, "osm", True),
            SiteSeed("https://nieuws.example/lokaal/vught", source="config", local=False,
                     scope="/lokaal/vught"),
            SiteSeed("https://bakker.example/", source="config", local=True),
        ]
        stats = await crawler.run(seeds)
        return crawler, stats

    crawler, stats = asyncio.run(go())
    return {d["url"]: d for d in docs}, crawler, stats


def test_focused_crawl():
    docs, crawler, stats = run_crawl()
    urls = set(docs)
    # local site: all pages, robots respected, social media skipped
    assert {"https://gemeente.example/", "https://gemeente.example/afval",
            "https://gemeente.example/contact"} <= urls
    assert "https://gemeente.example/private/x" not in urls
    assert stats.robots_blocked == 1
    assert "facebook.com" not in crawler.sites
    # a crawl never leaves its website: other websites are only suggested, never crawled
    assert "voetbal.example" not in crawler.sites and not any("voetbal" in u for u in urls)
    assert "voetbal.example" in crawler.suggested
    # scoped news: Vught article in, Eindhoven article out, not expanded outside scope
    assert "https://nieuws.example/nieuws/1" in urls
    assert "https://nieuws.example/nieuws/2" not in urls
    assert "https://nieuws.example/nieuws/3" not in crawler.seen
    assert not any("winkel-denbosch" in u for u in urls)


def test_placement():
    docs, _, _ = run_crawl()
    bakker = docs["https://bakker.example/"]
    assert "geo:jsonld" in bakker["tags"] and "Helvoirt" in bakker["tags"]
    assert bakker["location"] == {"lat": 51.632, "lon": 5.231}
    assert "geo:site" in docs["https://gemeente.example/afval"]["tags"]
    for d in docs.values():  # every document lands inside the Vught region
        assert VUGHT.contains(d["location"]["lat"], d["location"]["lon"]), d["url"]


def test_extract_and_normalize():
    p = extract(html("T", "Adres: 5268AB Helvoirt", ["/a#x", "/b?utm_source=x&id=1", "/c.pdf"],
                     '<meta name="geo.position" content="51.65;5.29">'), "https://x.example/")
    assert p.links == ["https://x.example/a", "https://x.example/b?id=1"]
    assert p.postal_codes == ["5268AB"] and p.geo_points == [(51.65, 5.29)]
    assert normalize_url("HTTPS://WWW.X.EXAMPLE:443/") == "https://www.x.example/"


def test_merge_seeds_prefers_coordinates():
    m = merge_seeds([SiteSeed("https://a.example", source="wikidata"),
                     SiteSeed("a.example/", lat=51.65, lon=5.29, source="osm", categories=["shop=bakery"])])
    assert len(m) == 1 and m[0].point == (51.65, 5.29) and m[0].categories == ["shop=bakery"]


def test_writes_go_to_gemeente_nodes_only():
    nb = Peer("noord-brabant", "http://nb", Region(json.loads((ROOT / "regions" / "noord-brabant.geojson").read_text())),
              children=["vught", "s-hertogenbosch"])
    reg = Registry(nb, fail_after=0.3)
    reg.merge([Peer("vught", "http://v", VUGHT, heartbeat=1).to_dict(),
               Peer("s-hertogenbosch", "http://b", BOSCH, heartbeat=1).to_dict()])
    assert reg.owner_for_point(51.65, 5.29).id == "vught"
    assert reg.owner_for_point(51.70, 5.31).id == "s-hertogenbosch"
    assert reg.owner_for_point(51.44, 5.47) is None              # Eindhoven: no gemeente node, the province never stores
    assert reg.leaves_under(nb) == ["vught", "s-hertogenbosch"]
    time.sleep(0.35)
    assert reg.owner_for_point(51.65, 5.29).id == "vught"       # a gemeente that is down still owns its area

def test_the_kept_junk_verdicts_match_working_them_out_afresh():
    """is_junk and _in_junk are worked out once per element; they must say what the plain
    definitions say, for every element (nested junk, a header inside an article, hidden parts)."""
    from geofed.crawler import content as C
    html = """<html><body><header class="site">Logo <nav><a href="/">Home</a></nav></header>
      <main><article><header><h1>Titel</h1><time>1 dec</time></header>
        <div class="content"><p>Tekst <span class="share">delen</span></p>
          <div class="sidebar widget"><ul><li><a href="/x">x</a></li></ul>
            <div class="content-related"><p>dieper</p></div></div>
          <p hidden>verborgen <b>vet</b></p><p style="display: none">weg</p>
          <div role="navigation"><p>menu</p></div></div></article></main>
      <footer><p>adres <a href="/c">contact</a></p></footer></body></html>"""
    root = C.parse(html)
    plain_junk = C._is_junk
    for e in root.iter():
        plain = plain_junk(e) or any(plain_junk(p) for p in e.ancestors())
        assert C._in_junk(e) == plain and C.is_junk(e) == plain_junk(e), e
    assert C.main_content(C.parse(html)).text.startswith("Titel")


def test_websites_are_crawled_side_by_side_each_at_its_own_pace():
    """Mercator-style frontier: with N websites and N workers, about N pages per delay, while
    each website still gets one request at a time, spaced by its delay or its Crawl-delay."""
    delay, pages = 0.15, 6
    hosts = [f"site{i}.example" for i in range(4)]
    started: dict[str, list[float]] = {h: [] for h in hosts}
    active: dict[str, int] = {h: 0 for h in hosts}
    overlap = []

    async def handler(request: httpx.Request) -> httpx.Response:
        h = request.url.host
        if request.url.path == "/robots.txt":
            slow = "User-agent: *\nCrawl-delay: 0.4\n" if h == "site3.example" else ""
            return httpx.Response(200, text=slow, headers={"content-type": "text/plain"})
        started[h].append(time.monotonic())
        active[h] += 1
        overlap.append(active[h] > 1)
        await asyncio.sleep(0.02)  # the server takes a moment
        active[h] -= 1
        links = [f"/p{j}" for j in range(pages)]  # every page links to all pages of its website
        return httpx.Response(200, text=html(f"{h} {request.url.path}", "Vught " * 20, links),
                              headers={"content-type": "text/html"})

    cfg = json.loads(json.dumps(CFG))
    cfg["crawl"].update(per_host_delay_s=delay, concurrency=len(hosts), max_sites=len(hosts))

    async def go():
        async def sink(batch):
            pass
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        crawler = Crawler(cfg, Gazetteer(cfg["gazetteer"], VUGHT), sink, client)
        t0 = time.monotonic()
        await crawler.run([SiteSeed(f"https://{h}/", source="config", local=True) for h in hosts])
        return time.monotonic() - t0

    took = asyncio.run(go())
    assert not any(overlap)                                  # one request at a time per website
    for h, times in started.items():
        gaps = [b - a for a, b in zip(times, times[1:])]
        assert len(times) == pages + 1 and min(gaps) >= (0.4 if h == "site3.example" else delay) - 0.01, h
    # the three plain websites side by side: about pages x delay, not 3 x pages x delay;
    # the one with Crawl-delay 0.4 sets the end
    assert took < pages * 0.4 + 0.6
    fast = max(started[h][-1] for h in hosts[:3]) - min(started[h][0] for h in hosts[:3])
    assert fast < pages * delay + 0.35, fast


def test_a_crawl_delay_with_a_fraction_is_read():
    from geofed.crawler.crawl import _decimal_crawl_delay
    robots = """# example
User-agent: Googlebot
Crawl-delay: 5

User-agent: geofed-crawler
User-agent: other
Disallow: /tmp/
Crawl-delay: 2.5

User-agent: *
Crawl-delay: 0.5
"""
    assert _decimal_crawl_delay(robots, "geofed-crawler/0.1 (+https://geofed.nl)") == 2.5
    assert _decimal_crawl_delay(robots, "someone-else/1.0") == 0.5
    assert _decimal_crawl_delay("User-agent: *\nDisallow: /x\n", "geofed-crawler/0.1") is None
    assert _decimal_crawl_delay("User-agent: *\nCrawl-delay: soon\n", "geofed-crawler/0.1") is None
