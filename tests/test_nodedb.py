"""The node database (nodedb.py): one SQLite file with real columns for the websites, their
pages and the addresses looked up, taking over the files of before once."""
import asyncio
import json
import sqlite3
import time
from pathlib import Path
from typing import cast

from geofed.crawler.state import EXTRACTOR_VERSION, CrawlState, CrawlStore
from geofed.geocode import EMPTY_TTL_S, ReverseGeocoder
from geofed.node import Node
from geofed.nodedb import FILE, NodeDB

BIG = (1 << 64) - 5  # a simhash above SQLite's largest signed integer


def old_crawl_sqlite(path: Path) -> None:
    """crawl.sqlite as nodes wrote it before: each page's entry as JSON, the rest in extra."""
    db = sqlite3.connect(str(path))
    db.executescript("""
        PRAGMA journal_mode = WAL;
        CREATE TABLE pages (scope TEXT NOT NULL, url TEXT NOT NULL, entry TEXT NOT NULL,
                            PRIMARY KEY (scope, url)) WITHOUT ROWID;
        CREATE TABLE extra (scope TEXT NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL,
                            value TEXT NOT NULL, PRIMARY KEY (scope, kind, key)) WITHOUT ROWID;
    """)
    entry = {"v": EXTRACTOR_VERSION, "fetched": 10.0, "status": 200, "etag": '"e"', "lm": None,
             "kind": "event", "published": None, "hash": "h", "last_event": "2026-12-24",
             "docs": ["z", "a", "m"], "sim": BIG, "note": "kept"}
    db.execute("INSERT INTO pages VALUES ('s1', 'https://v.example/x', ?)", (json.dumps(entry),))
    db.executemany("INSERT INTO extra VALUES ('s1', ?, ?, ?)", [
        ("feeds", "https://v.example/rss", json.dumps({"host": "v.example", "etag": "f"})),
        ("sites", "v.example", json.dumps({"local": True})),
        ("robots", "https://v.example", json.dumps({"text": "User-agent: *", "fetched": 5.0, "etag": '"r"'}))])
    db.commit()
    db.close()


def test_crawl_sqlite_of_before_becomes_the_node_database_with_columns(tmp_path: Path) -> None:
    old_crawl_sqlite(tmp_path / "crawl.sqlite")
    store = CrawlStore(db=NodeDB.at(tmp_path / FILE))
    assert not (tmp_path / "crawl.sqlite").exists() and (tmp_path / FILE).exists()
    state = store.load("s1")
    e = state["pages"]["https://v.example/x"]
    assert e["docs"] == ["z", "a", "m"] and e["sim"] == BIG and e["note"] == "kept" and e["kind"] == "event"
    assert state["feeds"]["https://v.example/rss"]["etag"] == "f" and state["sites"]["v.example"] == {"local": True}
    assert state["robots"]["https://v.example"] == {"text": "User-agent: *", "fetched": 5.0, "etag": '"r"'}
    cols = [r[1] for r in sqlite3.connect(str(tmp_path / FILE)).execute("PRAGMA table_info(pages)")]
    assert "entry" not in cols and {"etag", "kind", "next_due"} <= set(cols)


def test_a_document_still_produced_is_a_lookup_and_due_pages_come_from_the_index(tmp_path: Path) -> None:
    db = NodeDB.at(tmp_path / FILE)
    state = CrawlState(store=CrawlStore(db=db), scope="s1")
    now = time.time()
    state.put_page("https://v.example/", {"v": EXTRACTOR_VERSION, "fetched": now, "kind": "hub", "docs": ["a"]})
    state.put_page("https://v.example/p", {"v": EXTRACTOR_VERSION, "fetched": now, "kind": "page", "docs": ["b"]})
    state.put_page("https://v.example/old", {"v": EXTRACTOR_VERSION - 1, "fetched": now, "docs": ["c"]})
    state.save()
    assert state.store is not None
    due = state.store.due("s1", now + 3600)
    assert due[:2] == ["https://v.example/old", "https://v.example/"] and "https://v.example/p" not in due
    assert "https://v.example/p" in state.store.due("s1", now + 8 * 24 * 3600)
    who = db.run(lambda c: c.execute("SELECT url FROM page_docs WHERE scope = 's1' AND doc = 'b'").fetchall())
    assert who == [("https://v.example/p",)]


def test_sites_json_is_taken_over_and_saves_write_only_what_changed(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from geofed.sites import SiteManager
    node = cast(Node, SimpleNamespace())  # SiteManager only keeps it here
    path = tmp_path / "sites.json"
    path.write_text(json.dumps({"sites": [
        {"id": "s1", "url": "https://a.example/", "host": "a.example", "state": "done", "doc_ids": ["d1", "d2"]},
        {"id": "s2", "url": "https://b.example/", "host": "b.example", "state": "crawling", "doc_ids": []}],
        "excluded": [{"url": "https://x.example/", "host": "x.example"}], "config_imported": True,
        "suggestions": {"c.example": {"url": "https://c.example/", "n": 3}}, "dismissed": ["d.example"]}))
    m = SiteManager(node, str(path))
    assert not path.exists() and path.with_name("sites.json.imported").exists()
    assert m.get("s2")["state"] == "interrupted" and m.doc_site["d2"] == "s1"

    traced: list[str] = []
    m.db.db.set_trace_callback(traced.append)
    m.sites["s1"]["doc_ids"] += ["d3"]
    m._save()
    writes = [q for q in traced if q.split()[0] in ("INSERT", "DELETE")]
    assert writes == ["INSERT OR IGNORE INTO site_docs VALUES ('s1', 'd3')"]  # one row, not the whole list
    m.db.db.set_trace_callback(None)

    m.dismissed.pop("d.example")
    m.suggestions.pop("c.example")
    del m.sites["s2"]
    m._save()
    again = SiteManager(node, str(path)).stored()
    assert [s["id"] for s in again["sites"]] == ["s1"] and again["sites"][0]["doc_ids"] == ["d1", "d2", "d3"]
    assert again["suggestions"] == {} and again["dismissed"] == {} and again["config_imported"] is True
    assert [e["host"] for e in again["excluded"]] == ["x.example"]


def test_saves_on_the_event_loop_are_written_by_the_writer_thread(tmp_path: Path) -> None:
    db = NodeDB.at(tmp_path / FILE)

    async def go() -> None:
        db.write(lambda c: NodeDB.set_meta(c, "k", 1))
        await db.flush_async()
    asyncio.run(go())
    assert db.get_meta("k") == 1


def test_the_geocache_is_taken_over_and_not_found_expires(tmp_path: Path) -> None:
    (tmp_path / "geocache.json").write_text(json.dumps({"1.00000,2.00000": "Straat 1", "?nergens": []}))
    g = ReverseGeocoder(cast(Node, None), str(tmp_path / "geocache.json"))
    assert g.cache == {"1.00000,2.00000": "Straat 1", "?nergens": []}
    assert (tmp_path / "geocache.json.imported").exists()
    assert g.db is not None
    g.db.transaction(lambda c: c.execute("UPDATE geocache SET fetched = ?", (time.time() - EMPTY_TTL_S - 1,)))
    g = ReverseGeocoder(cast(Node, None), str(tmp_path / "geocache.json"))
    assert g.cache == {"1.00000,2.00000": "Straat 1"}  # a week-old "not found" is asked again


def test_dismissed_suggestions_of_before_the_reasons_are_kept(tmp_path: Path) -> None:
    """A node.sqlite whose dismissed table has only hosts: the column for why is added, the
    hosts stay dismissed (without a reason), and a reason given now is stored."""
    from types import SimpleNamespace
    from geofed.sites import SiteManager
    path = tmp_path / "node.sqlite"
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE dismissed (host TEXT PRIMARY KEY) WITHOUT ROWID")
    old.execute("INSERT INTO dismissed VALUES ('oud.example')")
    old.commit(); old.close()
    node = cast(Node, SimpleNamespace())
    m = SiteManager(node, str(tmp_path / "sites.json"))
    assert m.dismissed == {"oud.example": {}}
    m.dismiss("nieuw.example", "webmaker")
    m.db.flush()
    again = SiteManager(node, str(tmp_path / "sites.json")).stored()["dismissed"]
    assert again["oud.example"] == {} and again["nieuw.example"]["reason"] == "webmaker"
