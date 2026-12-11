"""What the crawler remembers between runs, so a recrawl only does new work.

Per URL: validators (ETag, Last-Modified), a hash of the extracted content, when it
was fetched, what kind of page it was, the documents it produced and its links.

* Conditional requests: an unchanged page answers 304 and costs almost nothing.
* Unchanged content is not re-indexed; changed pages replace their old documents,
  and documents a page no longer produces (a removed event) are deleted.
* Pages that are gone (404/410) have their documents deleted.
* Revisit policy: hubs, feeds and fresh news are checked every run; old news
  articles and past events rarely; other pages weekly. Skipped pages still pass
  on their stored links, so the crawl reaches the same pages as before.

Stored in SQLite (CrawlStore, in the node database: one row per page, per website, with its
fields as columns, and the documents each page produced in their own table), and saved
incrementally: only the pages that changed since the last save are written.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import time
from collections import defaultdict
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .dates import to_date

if TYPE_CHECKING:
    import sqlite3

    from ..nodedb import NodeDB

HOUR = 3600.0
ROBOTS_TTL_H = 24  # robots.txt is used this long before it is asked again (RFC 9309: at most 24 h)
# Bump when extraction changes what a page becomes (content, kind, events, dates): pages
# processed by an older version are fetched and processed again, not answered with a 304.
EXTRACTOR_VERSION = 8  # 8: a website's phone, e-mail and opening hours; 7: event dates from eventSchedule
DEFAULT_REVISIT_HOURS = {
    "hub": 0,          # overview pages and homepages: this is where new content appears
    "feed": 0,
    "news_fresh": 6,   # published in the last 14 days
    "news_old": 24 * 90,
    "event_upcoming": 24,
    "event_past": 24 * 365,
    "page": 24 * 7,
    "error": 24,
}


# what CrawlStore.write_rows stores: pages dropped, pages changed (with their documents), the rest
Rows = tuple[list[tuple[str, str]], list[tuple[str, str, tuple[Any, ...], list[str]]], list[tuple[str, str, Any]]]
PAGE_COLUMNS = ("v", "fetched", "status", "etag", "lm", "kind", "published", "hash", "last_event", "sim")
_SIGN = 1 << 63


def entry_row(entry: dict[str, Any], next_due: float | None) -> tuple[tuple[Any, ...], list[str]]:
    """A page's entry → its columns in the pages table (after scope and url: PAGE_COLUMNS,
    next_due, and anything else as JSON in extra) and the documents it produced."""
    e = dict(entry)
    docs: list[str] = list(e.pop("docs", None) or [])
    cols = [e.pop(c, None) for c in PAGE_COLUMNS]
    sim = cols[-1]
    if isinstance(sim, int) and sim >= _SIGN:  # a 64-bit simhash in SQLite's signed integer
        cols[-1] = sim - (1 << 64)
    return (*cols, next_due, json.dumps(e, ensure_ascii=False) if e else None), docs


def row_entry(row: Sequence[Any], docs: list[str] | None) -> dict[str, Any]:
    """entry_row the other way: the columns (PAGE_COLUMNS, then extra) → the page's entry."""
    entry: dict[str, Any] = {c: v for c, v in zip(PAGE_COLUMNS, row) if v is not None}
    if entry.get("sim") is not None and entry["sim"] < 0:
        entry["sim"] += 1 << 64
    extra = row[len(PAGE_COLUMNS)]
    if extra:
        entry.update(json.loads(extra))
    if docs:
        entry["docs"] = docs
    return entry


class CrawlStore:
    """Crawl states on disk, in the node database (nodedb.py): per scope (a website's id on a
    node, "default" on the command line) one row per page with its columns, which documents
    each page produced, and the feeds, hosts and robots.txt files it knows. path None: in
    memory only.

    A node reads and writes it from worker threads (load_async, CrawlState.save_async), so a
    slow disk never holds up the event loop."""

    def __init__(self, path: str | Path | None = None, db: "NodeDB | None" = None):
        from ..nodedb import NodeDB
        self.nodedb = db or NodeDB.at(path)
        self.path = self.nodedb.path

    def load(self, scope: str) -> dict[str, Any]:
        def read(db: sqlite3.Connection) -> dict[str, Any]:
            docs: defaultdict[str, list[str]] = defaultdict(list)
            for url, doc in db.execute("SELECT url, doc FROM page_docs WHERE scope = ? ORDER BY url, pos", (scope,)):
                docs[url].append(doc)
            cols = ", ".join(PAGE_COLUMNS)
            out: dict[str, Any] = {"pages": {u: row_entry(r, docs.get(u)) for u, *r in
                             db.execute(f"SELECT url, {cols}, extra FROM pages WHERE scope = ?", (scope,))},
                   "feeds": {u: json.loads(v) for u, v in
                             db.execute("SELECT url, value FROM feeds WHERE scope = ?", (scope,))},
                   "sites": {h: json.loads(v) for h, v in
                             db.execute("SELECT host, value FROM hosts WHERE scope = ?", (scope,))},
                   "robots": {}}
            for origin, text, fetched, etag, lm, value in db.execute(
                    "SELECT origin, text, fetched, etag, lm, value FROM robots WHERE scope = ?", (scope,)):
                r: dict[str, Any] = json.loads(value) if value else {}
                r.update({k: v for k, v in (("text", text), ("fetched", fetched), ("etag", etag), ("lm", lm))
                          if v is not None})
                out["robots"][origin] = r
            return out
        return self.nodedb.run(read)

    async def load_async(self, scope: str) -> dict[str, Any]:
        return await asyncio.to_thread(self.load, scope)

    def has(self, scope: str) -> bool:
        return self.nodedb.run(lambda db: db.execute(
            "SELECT 1 FROM pages WHERE scope = ? UNION ALL SELECT 1 FROM feeds WHERE scope = ? "
            "UNION ALL SELECT 1 FROM hosts WHERE scope = ? LIMIT 1", (scope, scope, scope)).fetchone() is not None)

    def due(self, scope: str, now: float, limit: int = 1000) -> list[str]:
        """The pages of scope the revisit policy wants again by now (as last saved), soonest
        first, without loading the state: the index on next_due answers it."""
        rows: list[tuple[str]] = self.nodedb.run(lambda db: db.execute(
            "SELECT url FROM pages WHERE scope = ? AND next_due <= ? ORDER BY next_due LIMIT ?",
            (scope, now, limit)).fetchall())
        return [r[0] for r in rows]

    @staticmethod
    def rows(scope: str, pages: dict[str, dict[str, Any]], gone: set[str], feeds: dict[str, Any],
             sites: dict[str, Any], robots: dict[str, Any] | None = None,
             next_due: dict[str, float] | None = None) -> Rows:
        """What write() stores, as rows: made where the state is changed (the event loop), so
        a worker thread writes a snapshot and never reads entries the crawl is changing."""
        next_due = next_due or {}
        return ([(scope, u) for u in gone],
                [(scope, u, *entry_row(e, next_due.get(u))) for u, e in pages.items()],
                [(kind, k, json.loads(json.dumps(v)))
                 for kind, d in (("feeds", feeds), ("sites", sites), ("robots", robots or {})) for k, v in d.items()])

    def write_rows(self, scope: str, rows: Rows) -> None:
        """One transaction: the pages that changed, those dropped, and all feeds, hosts and
        robots.txt files (few)."""
        from ..nodedb import insert_extra
        gone, pages, extra = rows
        n = len(PAGE_COLUMNS) + 2

        def write(db: sqlite3.Connection) -> None:
            changed = gone + [(s, u) for s, u, _, _ in pages]
            db.executemany("DELETE FROM pages WHERE scope = ? AND url = ?", gone)
            db.executemany("DELETE FROM page_docs WHERE scope = ? AND url = ?", changed)
            db.executemany(f"INSERT OR REPLACE INTO pages VALUES (?, ?, {', '.join('?' * n)})",
                           [(s, u, *row) for s, u, row, _ in pages])
            db.executemany("INSERT OR IGNORE INTO page_docs VALUES (?, ?, ?, ?)",
                           [(s, u, d, i) for s, u, _, docs in pages for i, d in enumerate(docs)])
            for table in ("feeds", "hosts", "robots"):
                db.execute(f"DELETE FROM {table} WHERE scope = ?", (scope,))
            for kind, key, value in extra:
                insert_extra(db, scope, kind, key, value)
        self.nodedb.flush()
        self.nodedb.transaction(write)

    def write(self, scope: str, pages: dict[str, dict[str, Any]], gone: set[str], feeds: dict[str, Any],
              sites: dict[str, Any], robots: dict[str, Any] | None = None) -> None:
        self.write_rows(scope, self.rows(scope, pages, gone, feeds, sites, robots))

    def clear(self, scope: str) -> None:
        def clear(db: sqlite3.Connection) -> None:
            for table in ("pages", "page_docs", "feeds", "hosts", "robots"):
                db.execute(f"DELETE FROM {table} WHERE scope = ?", (scope,))
        self.nodedb.flush()
        self.nodedb.transaction(clear)

    async def clear_async(self, scope: str) -> None:
        await asyncio.to_thread(self.clear, scope)


class _Pages(dict[str, dict[str, Any]]):
    """state.pages: a dict that notes which pages were set or removed, so save() writes only
    those. A change inside an entry is noted with state.touch(url)."""

    def __init__(self, data: dict[str, dict[str, Any]], changed: Callable[[str], None],
                 removed: Callable[[str], None]):
        super().__init__(data)
        self._changed = changed
        self._removed = removed

    def __setitem__(self, url: str, entry: dict[str, Any]) -> None:
        super().__setitem__(url, entry)
        self._changed(url)

    def __delitem__(self, url: str) -> None:
        super().__delitem__(url)
        self._removed(url)

    def pop(self, url: str, *default: Any) -> Any:
        had = url in self
        out = super().pop(url, *default)
        if had:
            self._removed(url)
        return out


class CrawlState:
    """path: a SQLite file (the command line; a .json file of before is taken over once).
    store + scope: a website's state in the node's store. data: a state as a dict (taken into
    the store, if any: a state from before it was stored there). stored: what the store holds
    for scope, already loaded (CrawlStore.load_async: not on the event loop)."""

    def __init__(self, path: str | Path | None = None, data: dict[str, Any] | None = None,
                 revisit_hours: dict[str, float] | None = None, store: CrawlStore | None = None,
                 scope: str = "default", stored: dict[str, Any] | None = None):
        self.revisit: dict[str, float] = {**DEFAULT_REVISIT_HOURS, **(revisit_hours or {})}
        self._claims: dict[str, set[str]] | None = None  # doc id -> pages that produce it (built when asked)
        self._dirty: set[str] = set()
        self._gone: set[str] = set()
        self._writing: asyncio.Future[None] | None = None  # the last save_async's write
        self.scope = scope
        self.store = store
        if path:
            path = Path(path)
            legacy = path if path.suffix == ".json" else None
            path = path.with_suffix(".sqlite") if legacy else path
            self.store = CrawlStore(path)
            if legacy and legacy.exists() and not self.store.has(scope) and data is None:
                data = json.loads(legacy.read_text(encoding="utf-8"))  # taken over once
                legacy.replace(legacy.with_name(legacy.name + ".imported"))
        self.path = Path(self.store.path) if self.store and self.store.path != ":memory:" else None
        imported = data is not None and self.store is not None
        if data is None:
            data = stored if stored is not None else self.store.load(scope) if self.store else {}
        self.pages: dict[str, dict[str, Any]] = _Pages(data.get("pages", {}), self._changed, self._removed)
        self.feeds: dict[str, dict[str, Any]] = data.get("feeds", {})   # feed url -> {host, local, fetched, etag, lm}
        self.sites: dict[str, dict[str, Any]] = data.get("sites", {})   # host -> {local, lat, lon}
        # scheme://host -> {text, fetched, etag, lm}: robots.txt, asked again after ROBOTS_TTL_H
        self.robots: dict[str, dict[str, Any]] = data.get("robots", {})
        if imported and self.store:  # everything in it is new to the store
            self.store.clear(scope)
            self._dirty = set(self.pages)
            self.save()

    def _changed(self, url: str) -> None:
        self._dirty.add(url)
        self._gone.discard(url)

    def _removed(self, url: str) -> None:
        self._gone.add(url)
        self._dirty.discard(url)

    def touch(self, url: str) -> None:
        """A page's entry was changed in place: save it too."""
        if url in self.pages:
            self._changed(url)

    def to_dict(self) -> dict[str, Any]:
        return {"pages": self.pages, "feeds": self.feeds, "sites": self.sites, "robots": self.robots}

    def _rows(self) -> Rows:
        dirty, gone = self._dirty, self._gone
        self._dirty, self._gone = set(), set()
        pages = {u: self.pages[u] for u in dirty if u in self.pages}
        today = dt.date.today()
        return CrawlStore.rows(self.scope, pages, gone, self.feeds, self.sites, self.robots,
                               {u: self.next_due(e, today) for u, e in pages.items()})

    def save(self) -> None:
        """Write what changed since the last save (nothing to do without a store)."""
        if self.store:
            self.store.write_rows(self.scope, self._rows())

    async def save_async(self) -> None:
        """save(), with the writing in a worker thread: what changed is taken now, on the loop.
        Writes go in order (each waits for the one before), and a cancelled caller does not
        stop a write halfway."""
        store = self.store
        if not store:
            return
        rows, before = self._rows(), self._writing

        async def write() -> None:
            if before is not None:
                await asyncio.gather(before, return_exceptions=True)
            await asyncio.to_thread(store.write_rows, self.scope, rows)

        self._writing = asyncio.ensure_future(write())
        await asyncio.shield(self._writing)

    # ---- which pages produce a document ---------------------------------
    # The crawler changes pages through these, so the reverse map stays right and asking
    # whether a document is still produced anywhere is a lookup, not a walk over all pages.
    def _index(self) -> dict[str, set[str]]:
        if self._claims is None:
            self._claims = defaultdict(set)
            for url, e in self.pages.items():
                for d in e.get("docs", ()):
                    self._claims[d].add(url)
        return self._claims

    def _claim(self, url: str, entry: dict[str, Any] | None, on: bool) -> None:
        if self._claims is None or not entry:
            return
        for d in entry.get("docs", ()):
            if on:
                self._claims[d].add(url)
            else:
                urls = self._claims.get(d)
                if urls is not None:
                    urls.discard(url)
                    if not urls:
                        del self._claims[d]

    def put_page(self, url: str, entry: dict[str, Any]) -> None:
        self._claim(url, self.pages.get(url), False)
        self.pages[url] = entry
        self._claim(url, entry, True)

    def drop_page(self, url: str) -> dict[str, Any] | None:
        entry: dict[str, Any] | None = self.pages.pop(url, None)
        self._claim(url, entry, False)
        return entry

    def set_docs(self, url: str, ids: list[str]) -> None:
        entry = self.pages[url]
        self._claim(url, entry, False)
        entry["docs"] = ids
        self.touch(url)
        self._claim(url, entry, True)

    def claimed(self, doc_id: str) -> bool:
        """Does any page still produce this document?"""
        return bool(self._index().get(doc_id))

    def doc_ids(self) -> set[str]:
        return {d for p in self.pages.values() for d in p.get("docs", [])}

    # ---- revisit policy -------------------------------------------------
    def category(self, entry: dict[str, Any], today: dt.date) -> str:
        kind = entry.get("kind", "page")
        if entry.get("status", 200) >= 400:
            return "error"
        if kind == "news":
            pub = to_date(entry.get("published"))
            return "news_fresh" if pub and (today - pub).days <= 14 else "news_old"
        if kind == "event":
            end = to_date(entry.get("last_event"))
            return "event_upcoming" if not end or end >= today else "event_past"
        return kind if kind in self.revisit else "page"

    def next_due(self, entry: dict[str, Any] | None, today: dt.date | None = None) -> float:
        """When the revisit policy wants this page again (0: now). Stored with the page, so
        the store can list what is due without loading the state (CrawlStore.due); due()
        decides, since a page's category moves with the date (fresh news gets old)."""
        if not entry or not entry.get("fetched") or entry.get("v") != EXTRACTOR_VERSION:
            return 0.0
        return entry["fetched"] + self.revisit[self.category(entry, today or dt.date.today())] * HOUR

    def due(self, entry: dict[str, Any] | None, now: float | None = None, today: dt.date | None = None) -> bool:
        if not entry or not entry.get("fetched") or entry.get("v") != EXTRACTOR_VERSION:
            return True
        now = now or time.time()
        hours = self.revisit[self.category(entry, today or dt.date.today())]
        return now - entry["fetched"] >= hours * HOUR
