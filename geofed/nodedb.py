"""A node's own database: what it knows about its websites, their pages and addresses.

One SQLite file (node.sqlite in the data dir, next to sites.json when GEOFED_SITES_FILE says
where that goes), with real columns instead of JSON blobs, so it can be asked things:

  sites        the websites of this crawl node (their settings and crawl status as JSON in
               value, the fields lists and lookups need as columns)
  site_docs    which documents each website produced (was a list per website in sites.json)
  excluded     removed websites, in order
  suggestions  websites local sites link to; dismissed: the ones the operator turned down
               (and why, as JSON in value)
  pages        per website (scope) one row per page: validators, hash, kind, dates, and
               next_due, when the revisit policy wants it again (indexed)
  page_docs    which documents each page produced: "is this document still produced
               anywhere?" is an indexed lookup
  feeds, hosts, robots   per website: its feeds, the hosts it met, robots.txt files
  geocache     addresses looked up (PDOK, Nominatim), with when: answers expire
  missed, missed_next   searches that found nothing or little, per day, and what was searched
               next (missed.py)
  meta         small settings (config_imported, area_version)

The search index stays in its own file (index.sqlite): it can always be built again from
the pages, and is written in a different rhythm.

Taken over once, when the node starts: crawl.sqlite (the crawl states of before, in the same
place; converted in place), sites.json and geocache.json (renamed to *.imported).

Threads: reading and writing go through one connection, one call at a time (the lock).
Writes made on the event loop go to one writer thread, in order (write()), so a slow disk
never holds up the loop; a read first waits for the writes before it (flush()).
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

FILE = "node.sqlite"
VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS sites (id TEXT NOT NULL UNIQUE, url TEXT NOT NULL, host TEXT, name TEXT,
    local INTEGER, state TEXT, last_crawl REAL, value TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS sites_host ON sites (host);
CREATE TABLE IF NOT EXISTS site_docs (site TEXT NOT NULL, doc TEXT NOT NULL, UNIQUE (site, doc));
CREATE INDEX IF NOT EXISTS site_docs_doc ON site_docs (doc);
CREATE TABLE IF NOT EXISTS excluded (pos INTEGER PRIMARY KEY, host TEXT, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS suggestions (host TEXT NOT NULL UNIQUE, n INTEGER, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS dismissed (host TEXT PRIMARY KEY, value TEXT) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS pages (scope TEXT NOT NULL, url TEXT NOT NULL,
    v INTEGER, fetched REAL, status INTEGER, etag TEXT, lm TEXT, kind TEXT, published TEXT,
    hash TEXT, last_event TEXT, sim INTEGER, next_due REAL, extra TEXT,
    PRIMARY KEY (scope, url)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS pages_due ON pages (scope, next_due);
CREATE TABLE IF NOT EXISTS page_docs (scope TEXT NOT NULL, url TEXT NOT NULL, doc TEXT NOT NULL,
    pos INTEGER NOT NULL, PRIMARY KEY (scope, url, doc)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS page_docs_doc ON page_docs (scope, doc);
CREATE TABLE IF NOT EXISTS feeds (scope TEXT NOT NULL, url TEXT NOT NULL, value TEXT NOT NULL,
    PRIMARY KEY (scope, url)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS hosts (scope TEXT NOT NULL, host TEXT NOT NULL, value TEXT NOT NULL,
    PRIMARY KEY (scope, host)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS robots (scope TEXT NOT NULL, origin TEXT NOT NULL, text TEXT, fetched REAL,
    etag TEXT, lm TEXT, value TEXT, PRIMARY KEY (scope, origin)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS geocache (key TEXT PRIMARY KEY, value TEXT, fetched REAL) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS missed (day TEXT NOT NULL, query TEXT NOT NULL, n INTEGER NOT NULL,
    zero INTEGER NOT NULL, PRIMARY KEY (day, query)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS missed_next (day TEXT NOT NULL, query TEXT NOT NULL, next TEXT NOT NULL,
    n INTEGER NOT NULL, PRIMARY KEY (day, query, next)) WITHOUT ROWID;
"""

_open: dict[str, "NodeDB"] = {}
_open_lock = threading.Lock()


def create(db: sqlite3.Connection) -> None:
    """The tables, one statement at a time (executescript would end a transaction)."""
    for stmt in SCHEMA.split(";"):
        if stmt.strip():
            db.execute(stmt)


def dumps(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))


class NodeDB:
    """path None: in memory (tests, a node without a data dir). Use NodeDB.at(path): every
    part of a node that opens the same file shares one NodeDB."""

    def __init__(self, path: str | Path | None):
        self.path = str(path) if path else ":memory:"
        if path:
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
            _take_over_crawl_sqlite(Path(self.path))
        self.db = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self.lock = threading.RLock()
        self._writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="nodedb")
        self._last: Future[Any] | None = None
        with self.lock:
            self.db.execute("PRAGMA busy_timeout = 10000")
            if path:
                self.db.execute("PRAGMA journal_mode = WAL")
            self.db.execute("PRAGMA synchronous = NORMAL")
            _convert_old_crawl_tables(self.db)
            self.transaction(create)
            if "value" not in _columns(self.db, "dismissed"):  # from before the reasons
                self.db.execute("ALTER TABLE dismissed ADD COLUMN value TEXT")
            self.db.execute("INSERT OR IGNORE INTO meta VALUES ('version', ?)", (str(VERSION),))

    @classmethod
    def at(cls, path: str | Path | None) -> "NodeDB":
        if not path:
            return cls(None)
        key = os.path.abspath(str(path))
        with _open_lock:
            db = _open.get(key)
            if db is None or not os.path.exists(key):
                db = _open[key] = cls(key)
            return db

    @classmethod
    def beside(cls, file: str | Path | None) -> "NodeDB":
        """The node database in the same folder as this file (sites.json, geocache.json)."""
        return cls.at(Path(file).with_name(FILE) if file else None)

    # ---- running things ---------------------------------------------------
    def run[T](self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """fn(connection), now, in this thread, after the writes before it."""
        self.flush()
        with self.lock:
            return fn(self.db)

    def transaction[T](self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """fn(connection) in one transaction, now, in this thread."""
        with self.lock:
            self.db.execute("BEGIN")
            try:
                out = fn(self.db)
                self.db.execute("COMMIT")
                return out
            except BaseException:
                self.db.execute("ROLLBACK")
                raise

    def write(self, fn: Callable[[sqlite3.Connection], object]) -> None:
        """fn(connection) in one transaction: on the event loop it goes to the writer thread
        (in order, after the writes before it); elsewhere it is done now."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            self.flush()
            self.transaction(fn)
            return
        self._last = self._writer.submit(self.transaction, fn)

    def flush(self) -> None:
        """Wait for the writes handed to the writer thread so far."""
        last = self._last
        if last is not None and threading.current_thread().name.split("_")[0] != "nodedb":
            last.result()

    async def flush_async(self) -> None:
        last = self._last
        if last is not None:
            await asyncio.wrap_future(last)

    # ---- meta -------------------------------------------------------------
    def get_meta(self, key: str, default: Any = None) -> Any:
        row: tuple[str] | None = self.run(
            lambda db: db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone())
        return json.loads(row[0]) if row else default

    @staticmethod
    def set_meta(db: sqlite3.Connection, key: str, value: Any) -> None:
        db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, dumps(value)))


# ---- taking over the files of before ----------------------------------------
OLD_CRAWL = "crawl.sqlite"


def _take_over_crawl_sqlite(path: Path) -> None:
    """crawl.sqlite next to a node.sqlite that does not exist yet becomes it (converted when
    opened, see _convert_old_crawl_tables)."""
    old = path.with_name(OLD_CRAWL)
    if path.name != FILE or path.exists() or not old.exists():
        return
    db = sqlite3.connect(str(old))
    try:
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # everything into the main file
    finally:
        db.close()
    for suffix in ("-wal", "-shm"):
        side = old.with_name(old.name + suffix)
        if side.exists():
            side.unlink()
    old.replace(path)


def _columns(db: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in db.execute(f"PRAGMA table_info({table})")]


def _convert_old_crawl_tables(db: sqlite3.Connection) -> None:
    """The crawl store of before (pages with the entry as JSON, and feeds, hosts and robots.txt
    as JSON in extra) → the tables with columns. In place, in one transaction."""
    if "entry" not in _columns(db, "pages"):
        return
    from .crawler.state import entry_row  # the one place that knows a page's columns
    db.execute("BEGIN")
    try:
        db.execute("ALTER TABLE pages RENAME TO pages_old")
        create(db)
        for scope, url, entry in db.execute("SELECT scope, url, entry FROM pages_old").fetchall():
            row, docs = entry_row(json.loads(entry), next_due=None)
            db.execute(f"INSERT OR REPLACE INTO pages VALUES (?, ?, {', '.join('?' * len(row))})", (scope, url, *row))
            db.executemany("INSERT OR IGNORE INTO page_docs VALUES (?, ?, ?, ?)",
                           [(scope, url, d, i) for i, d in enumerate(docs)])
        if "extra" in [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]:
            for scope, kind, key, value in db.execute("SELECT scope, kind, key, value FROM extra").fetchall():
                insert_extra(db, scope, kind, key, json.loads(value))
            db.execute("DROP TABLE extra")
        db.execute("DROP TABLE pages_old")
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise


def insert_extra(db: sqlite3.Connection, scope: str, kind: str, key: str, value: Any) -> None:
    """One of a crawl state's feeds, hosts or robots.txt files."""
    if kind == "feeds":
        db.execute("INSERT OR REPLACE INTO feeds VALUES (?, ?, ?)", (scope, key, dumps(value)))
    elif kind == "sites":
        db.execute("INSERT OR REPLACE INTO hosts VALUES (?, ?, ?)", (scope, key, dumps(value)))
    elif kind == "robots":
        v: dict[str, Any] = dict(value or {})
        db.execute("INSERT OR REPLACE INTO robots VALUES (?, ?, ?, ?, ?, ?, ?)",
                   (scope, key, v.pop("text", None), v.pop("fetched", None), v.pop("etag", None),
                    v.pop("lm", None), dumps(v) if v else None))


def imported(path: Path) -> None:
    """A file taken over: kept beside, renamed, so nothing is lost and it is not read again."""
    path.replace(path.with_name(path.name + ".imported"))
