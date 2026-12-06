"""Main content, news and events, feeds, deduplication and incremental recrawls,
against fictitious websites served from memory (no network)."""
import asyncio
import datetime as dt
import json
import time
from pathlib import Path
from typing import Any

import httpx

from geofed.crawler.crawl import Crawler, CrawlStats
from geofed.crawler.dates import find_dates, norm_iso
from geofed.crawler.discover import SiteSeed
from geofed.crawler.extract import extract
from geofed.crawler.feeds import parse_feed
from geofed.crawler.geoparse import Gazetteer
from geofed.crawler.state import CrawlState, Rows
from geofed.geo import Region
from geofed.index import open_index

ROOT = Path(__file__).resolve().parent.parent
CFG: dict[str, Any] = json.loads((ROOT / "crawl" / "vught.json").read_text())
VUGHT = Region(json.loads((ROOT / "regions" / "vught.geojson").read_text()))
TODAY = dt.date(2026, 12, 4)

NAV = '<header class="site-header"><nav><a href="/">Home</a><a href="/nieuws/">Nieuws</a><a href="/agenda/">Agenda</a>' \
      '<a href="/over/">Over ons</a><a href="/contact/">Contact</a></nav></header>'
SIDEBAR = ('<aside class="sidebar"><div class="widget"><h3>Recente berichten</h3><ul>'
           '<li><a href="/nieuws/a/">Ander bericht</a> <span class="post-date">1 december 2026</span></li>'
           '<li><a href="/nieuws/b/">Nog een bericht</a> <span class="post-date">28 november 2026</span></li>'
           '</ul></div></aside>')
FOOTER = '<footer>Dorpsblad Vught · Taalstraat 1, 5261 BA Vught · <a href="/privacy/">Privacy</a></footer>'
TEMPLATE = "<p>Steun de lokale journalistiek en word vandaag nog lid van onze vereniging.</p>"


def page(title: str, body: str, head: str = "", body_class: str = "") -> str:
    return (f"<html lang='nl'><head><title>{title}</title>{head}</head><body class='{body_class}'>"
            f"{NAV}<div class='content-wrap'>{body}</div>{SIDEBAR}{FOOTER}</body></html>")


def article(title: str, date_text: str, paragraphs: list[str], teaser: bool = True) -> str:
    t = ('<div class="teaser"><span class="meta">7 december 2021</span><a href="/familieberichten/">'
         'Familieberichten</a></div>') if teaser else ""
    ps = "".join(f"<p>{p}</p>" for p in paragraphs)
    return page(title, f'<article class="post type-post hentry">{t}<h1>{title}</h1>'
                       f'<span class="updated">{date_text}</span>{ps}{TEMPLATE}</article>',
                head='<link rel="alternate" type="application/rss+xml" href="/feed/">')


EVENTS_JSONLD = json.dumps([
    {"@context": "http://schema.org", "@type": "Event", "name": "Kerstconcert Oude Kerk",
     "startDate": "2026-12-12T19:00:00+01:00", "url": "https://agenda.example/agenda/kerstconcert/",
     "description": "&lt;p&gt;Meditatief kerstconcert met koor.&lt;/p&gt;",
     "location": {"@type": "Place", "name": "Oude kerk", "address": {
         "@type": "PostalAddress", "streetAddress": "Van Grevenbroeckstraat", "postalCode": "5268 AB",
         "addressLocality": "Helvoirt"}}},
    {"@context": "http://schema.org", "@type": "Event", "name": "Winterglow Oisterwijk",
     "startDate": "2026-12-11T16:00:00+01:00", "url": "https://agenda.example/agenda/winterglow/",
     "location": {"@type": "Place", "name": "de Lind", "address": {
         "@type": "PostalAddress", "postalCode": "5061 HV", "addressLocality": "Oisterwijk"}}},
    {"@context": "http://schema.org", "@type": "MusicEvent", "name": "Sinterklaasavond",
     "startDate": "2026-12-05", "url": "https://agenda.example/agenda/sinterklaas/"},
])

CARDS = "".join(
    f'<div class="agenda-item"><h3><a href="/activiteiten/{slug}/">{name}</a></h3>'
    f'<p>{date} · Wijkcentrum De Wolfskamer</p></div>'
    for slug, name, date in [("bingo", "Bingo-avond", "za 12 december 20:00"),
                             ("repair", "Repair Café", "15 december 2026 10:00"),
                             ("koor", "Open repetitie koor", "18-12-2026 19:30")])


def feed_xml(items: list[tuple[str, str, str]]) -> str:
    return ('<?xml version="1.0"?><rss version="2.0"><channel><title>Dorpsblad</title>' +
            "".join(f"<item><title>{t}</title><link>https://dorpsblad.example{u}</link>"
                    f"<pubDate>{d}</pubDate></item>" for t, u, d in items) + "</channel></rss>")


def make_sites() -> dict[str, dict[str, tuple[str, dict[str, str]]]]:
    long_text = ["Zondag 6 december is het de tweede adventszondag, een moment van bezinning en "
                 "voorbereiding op het kerstfeest, met muziek van het koor.",
                 "Voorganger is dominee Van Alphen uit Zaltbommel, de organist is Nico Olie, en na afloop "
                 "is er koffie in de consistoriekamer voor iedereen die wil blijven."]
    home_links = "".join(f'<li><a href="/nieuws/{i}/">Bericht nummer {i}</a></li>' for i in range(25))
    return {
        "dorpsblad.example": {
            "/": (page("Dorpsblad Vught", f"<p>Welkom bij het dorpsblad.</p><ul>{home_links}</ul>"
                                          '<a href="/nieuws/advent/">advent</a><a href="/homepage/">home</a>'
                                          '<a href="/nieuws/oud/">oud</a><a href="/agenda/">agenda</a>',
                       head='<link rel="alternate" type="application/rss+xml" href="/feed/">'), {}),
            "/homepage/": (article("Over het dorpsblad", "1 januari 2026",
                                   ["Het dorpsblad is de krant voor Vught, Cromvoirt en Helvoirt, al sinds 1950, "
                                    "en wordt gemaakt door vrijwilligers uit alle kernen van de gemeente."] * 3,
                                   teaser=False), {}),
            "/over/": (article("Over het dorpsblad", "1 januari 2026",
                               ["Het dorpsblad is de krant voor Vught, Cromvoirt en Helvoirt, al sinds 1950, "
                                "en wordt gemaakt door vrijwilligers uit alle kernen van de gemeente."] * 3,
                               teaser=False), {}),
            "/nieuws/advent/": (article("2e adventszondag in Helvoirt", "4 december 2026", long_text),
                                {"etag": '"advent-v1"'}),
            "/nieuws/oud/": (article("Oud bericht", "3 maart 2025", ["Een oud bericht over de Taalstraat "
                                                                     "in Vught, met veel tekst erbij."] * 2), {}),
            "/nieuws/alleen-in-feed/": (article("Nieuw: markt verhuist", "4 december 2026",
                                                ["De weekmarkt verhuist naar het Marktveld in Vught, "
                                                 "zo besloot de gemeenteraad."] * 2), {}),
            "/agenda/": (page("Agenda", f"<h1>Agenda</h1><div class='list'>{CARDS}</div>"
                                        '<iframe src="https://agenda.example/"></iframe>'), {}),
            "/feed/": (feed_xml([("2e adventszondag", "/nieuws/advent/", "Fri, 04 Dec 2026 09:00:00 +0100"),
                                 ("Markt verhuist", "/nieuws/alleen-in-feed/", "Fri, 04 Dec 2026 11:00:00 +0100")]),
                       {"content-type": "application/rss+xml"}),
            **{f"/nieuws/{i}/": (article(f"Bericht {i}", "2 december 2026",
                                         [f"Dit is bericht {i} uit Vught over onderwerp {i * 7} met genoeg tekst "
                                          f"om als echte inhoud te tellen, nummer {i}."]), {}) for i in range(6)},
        },
        "agenda.example": {
            "/": (page("Regio-agenda", "<h1>Agenda</h1><p>Alle activiteiten in de regio Helvoirt.</p>",
                       head=f'<script type="application/ld+json">{EVENTS_JSONLD}</script>'), {}),
        },
    }


SITES = make_sites()
REQUESTS: list[tuple[str, dict[str, str]]] = []


def handler(request: httpx.Request) -> httpx.Response:
    REQUESTS.append((str(request.url), dict(request.headers)))
    site = SITES.get(request.url.host, {})
    if request.url.path == "/robots.txt":
        return httpx.Response(404)
    entry = site.get(request.url.path)
    if entry is None:
        return httpx.Response(404, text="not found")
    body, headers = entry
    etag = headers.get("etag")
    if etag and request.headers.get("if-none-match") == etag:
        return httpx.Response(304, headers={"etag": etag})
    h = {"content-type": headers.get("content-type", "text/html; charset=utf-8")}
    if etag:
        h["etag"] = etag
    return httpx.Response(200, text=body, headers=h)


def crawl(state: CrawlState | None = None, force: bool = False, news_only: bool = False,
          seeds: list[SiteSeed] | None = None, **crawl_cfg: Any
          ) -> tuple[dict[str, dict[str, Any]], list[str], Crawler, CrawlStats]:
    cfg: dict[str, Any] = json.loads(json.dumps(CFG))
    cfg["crawl"].update(per_host_delay_s=0, concurrency=4, **crawl_cfg)
    out: dict[str, dict[str, Any]] = {}
    deleted: list[str] = []

    async def sink(batch: list[dict[str, Any]]) -> None:
        out.update({d["id"]: d for d in batch})

    async def deleter(ids: list[str]) -> None:
        deleted.extend(ids)

    async def go() -> tuple[Crawler, CrawlStats]:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)
        c = Crawler(cfg, Gazetteer(cfg["gazetteer"], VUGHT), sink, client, deleter=deleter,
                    state=state, today=TODAY, force=force, news_only=news_only)
        stats = await c.run(seeds if seeds is not None else [
            SiteSeed("https://dorpsblad.example/", "Dorpsblad", 51.6535, 5.29, "osm", True),
            SiteSeed("https://agenda.example/", source="config", local=False)])
        return c, stats

    c, stats = asyncio.run(go())
    return out, deleted, c, stats


def by_url(docs: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {d["url"]: d for d in docs.values()}


# ---------------------------------------------------------------- extraction
def test_article_main_content_and_date() -> None:
    p = extract(SITES["dorpsblad.example"]["/nieuws/advent/"][0],
                "https://dorpsblad.example/nieuws/advent/", TODAY)
    assert p.kind == "news" and p.published == "2026-12-04"  # not the 2021 teaser date
    assert "tweede adventszondag" in p.main_text
    for junk in ("Over ons", "Recente berichten", "Privacy", "Ander bericht"):
        assert junk not in p.main_text, junk
    assert "5261 BA" in p.text  # the footer still counts as location evidence
    assert p.feeds == ["https://dorpsblad.example/feed/"]


def test_jsonld_events_and_listing_events() -> None:
    p = extract(SITES["agenda.example"]["/"][0], "https://agenda.example/", TODAY)
    assert [e.name for e in p.events] == ["Kerstconcert Oude Kerk", "Winterglow Oisterwijk", "Sinterklaasavond"]
    e = p.events[0]
    assert e.start == "2026-12-12T19:00" and e.postal_code == "5268 AB" and e.description == "Meditatief kerstconcert met koor."
    q = extract(SITES["dorpsblad.example"]["/agenda/"][0], "https://dorpsblad.example/agenda/", TODAY)
    assert [(e.name, e.start) for e in q.events] == [("Bingo-avond", "2026-12-12T20:00"),
                                                     ("Repair Café", "2026-12-15T10:00"),
                                                     ("Open repetitie koor", "2026-12-18T19:30")]
    assert q.events[0].url == "https://dorpsblad.example/activiteiten/bingo/"


def test_hub_page_keeps_only_intro() -> None:
    p = extract(SITES["dorpsblad.example"]["/"][0], "https://dorpsblad.example/", TODAY)
    assert p.kind == "hub"


def test_dates_and_feeds() -> None:
    assert find_dates("za 12 dec 19:30", TODAY, future=True) == [(3, "2026-12-12T19:30")]
    assert find_dates("6 januari", TODAY, future=True)[0][1] == "2027-01-06"
    assert find_dates("6 januari", TODAY)[0][1] == "2026-01-06"
    assert norm_iso("Fri, 04 Dec 2026 09:00:00 +0100") == "2026-12-04T09:00"
    items = parse_feed('<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>A</title>'
                       '<link rel="alternate" href="/a"/><published>2026-12-01T10:00:00Z</published></entry></feed>',
                       "https://x.example/feed")
    assert [(i.url, i.published) for i in items] == [("https://x.example/a", "2026-12-01T10:00")]


# ---------------------------------------------------------------- crawling
def test_smart_crawl_documents() -> None:
    docs, _, _, stats = crawl(CrawlState())
    urls = by_url(docs)
    # events: one document each, filtered by their own venue
    events = {d["title"]: d for d in docs.values() if d["kind"] == "event"}
    assert "Kerstconcert Oude Kerk" in events and "Winterglow Oisterwijk" not in events
    assert events["Kerstconcert Oude Kerk"]["date"] == "2026-12-12T19:00"
    assert events["Kerstconcert Oude Kerk"]["url"] == "https://agenda.example/agenda/kerstconcert/"
    assert "geo:postcode" in events["Kerstconcert Oude Kerk"]["tags"]
    assert {"Bingo-avond", "Repair Café", "Open repetitie koor"} <= set(events)
    assert stats.events_elsewhere >= 1
    # news with its date; the article that only the feed links to was found too
    advent = urls["https://dorpsblad.example/nieuws/advent/"]
    assert advent["kind"] == "news" and advent["date"] == "2026-12-04"
    feed_only = urls["https://dorpsblad.example/nieuws/alleen-in-feed/"]
    assert feed_only["kind"] == "news" and feed_only["date"] == "2026-12-04"
    # template line repeated on every article is gone; near-duplicate page indexed once
    assert "word vandaag nog lid" not in advent["body"]
    assert ("https://dorpsblad.example/homepage/" in urls) != ("https://dorpsblad.example/over/" in urls)
    assert stats.duplicates >= 1
    # the homepage is a hub: its intro, not its list of links
    assert len(urls["https://dorpsblad.example/"]["body"]) < 200


def test_incremental_recrawl(tmp_path: Path) -> None:
    state = CrawlState(tmp_path / "state.json")
    first, _, _, _ = crawl(state)
    advent_id = by_url(first)["https://dorpsblad.example/nieuws/advent/"]["id"]
    bingo_id = next(d["id"] for d in first.values() if d["title"] == "Bingo-avond")

    # the site changes: an article is removed, an agenda item cancelled
    site = SITES["dorpsblad.example"]
    saved = dict(site)
    try:
        del site["/nieuws/oud/"]
        site["/agenda/"] = (site["/agenda/"][0].replace(
            '<div class="agenda-item"><h3><a href="/activiteiten/bingo/">Bingo-avond</a></h3>'
            '<p>za 12 december 20:00 · Wijkcentrum De Wolfskamer</p></div>', ""), {})
        REQUESTS.clear()
        state = CrawlState(tmp_path / "state.json")  # reloaded from disk
        second, deleted, _, stats = crawl(state, force=True)
    finally:
        site.clear()
        site.update(saved)

    advent_requests = [h for u, h in REQUESTS if u.endswith("/nieuws/advent/")]
    assert advent_requests and advent_requests[0].get("if-none-match") == '"advent-v1"'
    assert advent_id not in second            # 304: not downloaded, not re-indexed
    assert stats.not_modified >= 1 and stats.unchanged >= 5
    assert by_url(first)["https://dorpsblad.example/nieuws/oud/"]["id"] in deleted  # page gone
    assert bingo_id in deleted                 # event no longer listed
    assert advent_id not in deleted


def test_revisit_policy_skips_old_news(tmp_path: Path) -> None:
    state = CrawlState(tmp_path / "state.json")
    crawl(state)
    REQUESTS.clear()
    crawl(CrawlState(tmp_path / "state.json"))  # not forced: an hour later, nothing old is due
    fetched = {u for u, _ in REQUESTS}
    assert "https://dorpsblad.example/nieuws/oud/" not in fetched      # old news: 90 days
    assert "https://dorpsblad.example/" in fetched                     # hubs: every run


def test_news_only_reads_feeds(tmp_path: Path) -> None:
    state = CrawlState(tmp_path / "state.json")
    crawl(state)
    REQUESTS.clear()
    _, _, _, stats = crawl(CrawlState(tmp_path / "state.json"), news_only=True, seeds=[])
    fetched = {u.split("dorpsblad.example")[-1] for u, _ in REQUESTS if "dorpsblad" in u}
    assert "/feed/" in fetched and "/agenda/" not in fetched and stats.feeds == 1


# ---------------------------------------------------------------- index
def test_index_kinds_dates_and_freshness() -> None:
    idx = open_index()
    idx.put({"id": "old", "title": "Markt nieuws", "body": "markt", "kind": "news", "date": "2026-01-10"}, "v")
    idx.put({"id": "new", "title": "Markt nieuws", "body": "markt", "kind": "news", "date": "2026-12-03"}, "v")
    idx.put({"id": "past", "title": "Markt", "body": "markt", "kind": "event", "date": "2026-11-01"}, "v")
    idx.put({"id": "soon", "title": "Markt", "body": "markt", "kind": "event", "date": "2026-12-06"}, "v")
    idx.put({"id": "later", "title": "Markt", "body": "markt", "kind": "event", "date": "2027-02-01"}, "v")
    idx.put({"id": "page", "title": "Markt", "body": "markt"}, "v")
    def ids(**kw: Any) -> list[str]:
        return [h["id"] for h in idx.search(["markt"], None, today=TODAY, **kw)]
    assert ids(kind="news")[0] == "new"                                   # fresher news ranks higher
    assert ids(kind="event", date_from="2026-12-04", sort="soonest") == ["soon", "later"]
    assert ids(kind="news", sort="newest") == ["new", "old"]
    assert "past" not in ids() and "soon" in ids()                        # past events are hidden
    assert ids(past_events=True).index("past") > ids(past_events=True).index("page")  # and sink when asked for


def test_embedded_agenda_is_crawled_without_following_external_links() -> None:
    docs, _, crawler, _ = crawl(CrawlState(), follow_external=False, max_sites=1, seeds=[
        SiteSeed("https://dorpsblad.example/", "Dorpsblad", 51.6535, 5.29, "osm", True)])
    titles = {d["title"] for d in docs.values() if d["kind"] == "event"}
    assert "Kerstconcert Oude Kerk" in titles and "Winterglow Oisterwijk" not in titles
    assert crawler.sites["agenda.example"].seed.source == "embedded"


def test_event_listed_on_two_pages_survives_when_one_drops_it(tmp_path: Path) -> None:
    site = SITES["dorpsblad.example"]
    saved = dict(site)
    detail = page("Bingo-avond", "<h1>Bingo-avond</h1><p>za 12 december 20:00 · Wijkcentrum De Wolfskamer, "
                                 "Vught. Kom gezellig meespelen, er zijn mooie prijzen te winnen.</p>")
    try:
        site["/activiteiten/bingo/"] = (detail, {})
        first, *_ = crawl(CrawlState(tmp_path / "s.json"))
        bingo = [d["id"] for d in first.values() if d["title"] == "Bingo-avond"]
        assert len(bingo) == 1  # one event, though two pages list it
        site["/agenda/"] = (site["/agenda/"][0].replace("Bingo-avond", "Bingo"), {})  # agenda drops it
        _, deleted, _, _ = crawl(CrawlState(tmp_path / "s.json"), force=True)
        assert bingo[0] not in deleted   # the detail page still has it
    finally:
        site.clear()
        site.update(saved)


def test_embedded_site_stays_local_when_embedding_page_is_not_modified(tmp_path: Path) -> None:
    site = SITES["dorpsblad.example"]
    saved = dict(site)
    try:
        site["/agenda/"] = (site["/agenda/"][0], {"etag": '"agenda-v1"'})
        seeds = [SiteSeed("https://dorpsblad.example/agenda/", "Dorpsblad", 51.6535, 5.29, "osm", True)]
        crawl(CrawlState(tmp_path / "s.json"), follow_external=False, max_sites=1, seeds=seeds)
        state = CrawlState(tmp_path / "s.json")
        assert state.sites["agenda.example"]["local"]
        _, deleted, crawler, stats = crawl(state, force=True, follow_external=False, max_sites=1, seeds=seeds)
        assert stats.not_modified >= 1                # the embedding page answered 304
        assert crawler.sites["agenda.example"].local  # yet the agenda is still a local site
        assert not deleted
    finally:
        site.clear()
        site.update(saved)


def test_frame_makes_existing_site_local(tmp_path: Path) -> None:
    seeds = [SiteSeed("https://dorpsblad.example/agenda/", "Dorpsblad", 51.6535, 5.29, "osm", True)]
    state = CrawlState(tmp_path / "s.json")
    state.pages["https://agenda.example/"] = {"docs": ["x"], "fetched": 1, "v": 0}  # known, not local yet
    _, _, crawler, _ = crawl(state, follow_external=False, max_sites=1, seeds=seeds)
    assert crawler.sites["agenda.example"].local and state.sites["agenda.example"]["local"]


def test_which_pages_produce_a_document_stays_right_without_walking_all_pages() -> None:
    import random
    rnd = random.Random(2)
    state = CrawlState(data={"pages": {f"u{i}": {"docs": [f"d{i}"]} for i in range(50)}})

    def scan(doc: str) -> bool:  # what _orphans used to do for every document
        return any(doc in e.get("docs", ()) for e in state.pages.values())

    assert state.claimed("d3") and not state.claimed("nergens")  # built from what was there
    for step in range(3000):
        url, docs = f"u{rnd.randrange(80)}", [f"d{rnd.randrange(120)}" for _ in range(rnd.randrange(0, 4))]
        op = rnd.random()
        if op < 0.4:
            state.put_page(url, {"docs": docs, "fetched": step})
        elif op < 0.6:
            state.drop_page(url)
        elif url in state.pages:
            state.set_docs(url, docs)
        if step % 50 == 0:
            assert all(state.claimed(f"d{i}") == scan(f"d{i}") for i in range(120)), step

    def per_check(n: int) -> float:
        big = CrawlState(data={"pages": {f"u{i}": {"docs": [f"d{i}", "agenda"]} for i in range(n)}})
        big.claimed("x")  # the map is built once
        t0 = time.perf_counter()
        for i in range(2000):
            big.set_docs(f"u{i}", [f"d{i}"])
            big.claimed(f"d{i}")
        return (time.perf_counter() - t0) / 2000

    small, large = per_check(2_000), per_check(50_000)
    assert large < 3 * small + 0.00005  # 25 times the pages; scanning them was 25 times the time


def test_the_crawl_state_is_stored_in_sqlite_and_saved_incrementally(tmp_path: Path) -> None:
    old = tmp_path / "vught.state.json"
    old.write_text(json.dumps({"pages": {f"https://v.example/{i}": {"v": 7, "fetched": 1.0, "docs": [f"d{i}"]}
                                         for i in range(100)},
                               "feeds": {"https://v.example/feed": {"local": True}},
                               "sites": {"v.example": {"local": True, "lat": 51.6, "lon": 5.3}}}))
    state = CrawlState(old)                                  # a state from before: taken over once
    assert state.path == tmp_path / "vught.state.sqlite" and (tmp_path / "vught.state.json.imported").exists()
    assert len(state.pages) == 100 and state.claimed("d7") and state.sites["v.example"]["lat"] == 51.6

    written: list[tuple[set[str], set[str]]] = []
    assert state.store is not None
    real = state.store.write_rows

    def spy(scope: str, rows: Rows) -> None:
        written.append(({r[1] for r in rows[1]}, {r[1] for r in rows[0]}))
        real(scope, rows)
    state.store.write_rows = spy
    state.save()
    assert written[-1] == (set(), set())                     # nothing changed: nothing written
    state.put_page("https://v.example/new", {"v": 7, "fetched": 2.0, "docs": ["dn"]})
    state.pages["https://v.example/3"]["fetched"] = 3.0
    state.touch("https://v.example/3")
    state.set_docs("https://v.example/4", ["d4", "agenda"])
    state.drop_page("https://v.example/5")
    state.feeds["https://v.example/feed"]["fetched"] = 9.0
    state.save()
    assert written[-1] == ({"https://v.example/new", "https://v.example/3", "https://v.example/4"},
                           {"https://v.example/5"})              # only what changed

    again = CrawlState(tmp_path / "vught.state.json")        # the same path: now the SQLite file
    assert len(again.pages) == 100 and "https://v.example/5" not in again.pages
    assert again.pages["https://v.example/3"]["fetched"] == 3.0 and again.pages["https://v.example/4"]["docs"] == ["d4", "agenda"]
    assert again.feeds["https://v.example/feed"]["fetched"] == 9.0 and again.claimed("dn") and not again.claimed("d5")
    again.robots["https://v.example"] = {"text": "User-agent: *\n", "fetched": 5.0, "etag": '"x"', "lm": None}
    again.save()                                              # robots.txt is kept with the state too
    assert CrawlState(tmp_path / "vught.state.sqlite").robots["https://v.example"]["etag"] == '"x"'
    assert CrawlState().save() is None                        # without a store: nothing to save
