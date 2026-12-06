"""The index in SQLite: the same interface and the same results as LocalIndex, but on disk.

Memory no longer grows with the number of documents and nothing is replayed at startup. It
uses Python's own sqlite3, so there is nothing extra to install or run, and our own tokens
(not FTS5's), so a document is found and scored exactly as in the in-memory index: candidates
come from SQL, rank() in index.py scores them.

Tables (words, buckets and documents are referred to by integer ids, so a posting is small):
  docs      one row per document (rid: its integer id; id: the document's own), with the fields
            the filters need as columns, and its words as (term id, tf) pairs (terms: a blob),
            so its postings are deleted by key and a search by place reads its words here
  data      per document (rid) its JSON, compressed (see _compress): apart, so docs stays small
  postings  one row per word in a document: (term, bucket, impact, doc), all of it the key.
            The key orders a word's postings by freshness bucket and impact() key, for top-k
            pruning (pruned_rank); a search that scores every candidate reads the word's range
  terms     every indexed word with its document frequency and the word reversed (suffixes)
  deletes   every word filed under each of its one-letter deletions and its sound key (spelling variants)
  owners    per owner the number of documents and their total length
  buckets   per freshness bucket (see bucket_of) the number of documents
  meta      ref_len: the average length the impact keys were computed with
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import math
import os
import shutil
import sqlite3
import tempfile
import threading
import weakref
import zlib
from array import array
from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager
from typing import Any, Literal, cast

from .geo import BBox
from .index import (COMPOUND_EXTRA, PRUNE_MIN, SOUND, Doc, Filters, Group, Ranked, RWLock, Stats, Stream, as_hit,
                    derived, filing_keys, grid_cell, index_terms, sound_key,
                    bucket_of, close_to, compound_range, date_low, dated_rank, doc_tokens, impact,
                    near_keys, pick_variants, pruned_rank, query_groups, rank)

log = logging.getLogger(__name__)

VERSION = 2  # PRAGMA user_version: 2 = integer ids, one copy of each posting
SCHEMA = """
PRAGMA journal_mode = WAL;
CREATE TABLE IF NOT EXISTS docs (
    rid INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, owner TEXT NOT NULL, length INTEGER NOT NULL, lat REAL, lon REAL, cell_lat INTEGER, cell_lon INTEGER,
    kind TEXT NOT NULL, date TEXT, ends TEXT, bucket INTEGER NOT NULL, terms BLOB NOT NULL);
CREATE INDEX IF NOT EXISTS docs_cell ON docs (cell_lat, cell_lon);
CREATE INDEX IF NOT EXISTS docs_owner_lat ON docs (owner, lat);
CREATE INDEX IF NOT EXISTS docs_owner_lon ON docs (owner, lon);
CREATE INDEX IF NOT EXISTS docs_unlocated ON docs (rid) WHERE lat IS NULL;
CREATE INDEX IF NOT EXISTS docs_kind_date ON docs (kind, date);
CREATE INDEX IF NOT EXISTS docs_kind_ends ON docs (kind, ends) WHERE ends IS NOT NULL;
CREATE TABLE IF NOT EXISTS data (rid INTEGER PRIMARY KEY, data BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS postings (
    term INTEGER NOT NULL, bucket INTEGER NOT NULL, impact INTEGER NOT NULL, doc INTEGER NOT NULL,
    PRIMARY KEY (term, bucket, impact DESC, doc)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS terms (id INTEGER PRIMARY KEY, term TEXT NOT NULL UNIQUE, df INTEGER NOT NULL,
                                  rev TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS terms_rev ON terms (rev);
CREATE TABLE IF NOT EXISTS deletes (key TEXT NOT NULL, term INTEGER NOT NULL, PRIMARY KEY (key, term)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS alphabet (c TEXT PRIMARY KEY) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS owners (owner TEXT PRIMARY KEY, n INTEGER NOT NULL, total_len INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS buckets (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, n INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value) WITHOUT ROWID;
"""
REKEY = 1.5  # the average length moved this factor away from the keys' ref_len: compute them again
FILE = "index.sqlite"
CHUNK = 900  # parameters per IN (...): well below SQLite's limit
KEY_SCALE = 10_000  # postings.impact: impact() in ten-thousandths (see _key)
DOC_COLS = "d.id, d.owner, d.length, d.lat, d.lon, d.kind, d.date, d.ends, d.terms"


def _chunks[T](items: list[T], n: int = CHUNK) -> Iterator[list[T]]:
    for i in range(0, len(items), n):
        yield items[i:i + n]


def _marks(n: int) -> str:
    return ",".join("?" * n)


_WIDTH: dict[int, Literal["B", "H", "I"]] = {1: "B", 2: "H", 4: "I"}


def _width(top: int) -> int:
    return 1 if top < 1 << 8 else 2 if top < 1 << 16 else 4


def _pack(pairs: Iterable[tuple[int, int]]) -> bytes:
    """A document's words as (term id, tf) pairs, for docs.terms: one byte with the widths,
    the term ids in order, then their tf's, each array as narrow as its largest value allows.
    Read back in C (array), and a word's tf found by bisection: no loop over the words."""
    pairs = sorted(pairs)
    if not pairs:
        return b"\x11"
    ids, tfs = array(_WIDTH[wi := _width(pairs[-1][0])], [t for t, _ in pairs]), \
        array(_WIDTH[wt := _width(max(n for _, n in pairs))], [n for _, n in pairs])
    return bytes([wi << 4 | wt]) + ids.tobytes() + tfs.tobytes()


def _arrays(blob: bytes) -> tuple[array[int], array[int]]:
    wi, wt = blob[0] >> 4, blob[0] & 15
    n = (len(blob) - 1) // (wi + wt)
    ids, tfs = array(_WIDTH[wi]), array(_WIDTH[wt])
    ids.frombytes(blob[1:1 + n * wi])
    tfs.frombytes(blob[1 + n * wi:])
    return ids, tfs


def _unpack(blob: bytes) -> list[tuple[int, int]]:
    return list(zip(*_arrays(blob)))


def _tf(blob: bytes, wanted: dict[int, str]) -> dict[str, int]:
    """The tf's of these words (term id -> word) in a document's blob (read in place)."""
    wi, wt = blob[0] >> 4, blob[0] & 15
    n = (len(blob) - 1) // (wi + wt)
    mv = memoryview(blob)
    ids = mv[1:1 + n * wi].cast(_WIDTH[wi])
    out: dict[str, int] = {}
    for t, w in wanted.items():
        i = bisect_left(ids, t)
        if i < n and ids[i] == t:
            out[w] = mv[1 + n * wi:].cast(_WIDTH[wt])[i]
    return out


def _key(tf: int, length: int, ref: float) -> int:
    """A posting's impact() key as stored: in ten-thousandths, rounded up (so it still bounds
    what the word adds; two bytes instead of eight)."""
    return math.ceil(impact(tf, length, ref) * KEY_SCALE + 1e-6)


ZDICT_AFTER = 500  # documents: then a zlib dictionary is made from a sample of them (see _compress)


def _compress(data: dict[str, Any], zdict: bytes | None) -> bytes:
    """docs.data: the document as JSON, compressed. A first byte says how: 0 plain zlib, 1 with
    the index's dictionary (meta 'zdict', made once from its first documents: small documents
    share their field names and common words, which plain zlib cannot use)."""
    raw = json.dumps(data).encode()
    if zdict:
        c = zlib.compressobj(9, zdict=zdict)
        return b"\x01" + c.compress(raw) + c.flush()
    return b"\x00" + zlib.compress(raw, 9)


class _DocsView:
    """index.docs for code outside the index: read-only, a Doc per id, loaded when asked."""

    def __init__(self, ix: "SqliteIndex", db: Callable[[], sqlite3.Connection],
                 load: Callable[[list[str], bool], list[Doc]]) -> None:
        self.ix, self._conn, self._load = ix, db, load

    def get(self, doc_id: str, default: Doc | None = None) -> Doc | None:
        rows = self._load([doc_id], True)
        return rows[0] if rows else default

    def __getitem__(self, doc_id: str) -> Doc:
        d = self.get(doc_id)
        if d is None:
            raise KeyError(doc_id)
        return d

    def __contains__(self, doc_id: object) -> bool:
        return self._conn().execute("SELECT 1 FROM docs WHERE id = ?", (doc_id,)).fetchone() is not None

    def __len__(self) -> int:
        return self.ix.count()

    def __iter__(self) -> Iterator[str]:
        return iter([r[0] for r in self._conn().execute("SELECT id FROM docs")])

    def keys(self) -> list[str]:
        return list(self)

    def values(self) -> list[Doc]:
        return [d for ids in _chunks(list(self)) for d in self._load(ids, True)]

    def items(self) -> list[tuple[str, Doc]]:
        return [(d.id, d) for d in self.values()]


class _Postings(Stream[int]):
    """A word's postings in one bucket, highest key first, read from SQL as they are needed
    (the order of the postings table's key: no sorting)."""

    def __init__(self, db: sqlite3.Connection, term: int, bucket: int, ref: float):
        super().__init__([], [], ref)
        self.cur = db.execute("SELECT impact, doc FROM postings WHERE term = ? AND bucket = ? "
                              "ORDER BY impact DESC", (term, bucket))
        self.done = False

    def _fill(self, n: int) -> None:
        while not self.done and len(self.keys) < n:
            rows = self.cur.fetchmany(max(n - len(self.keys), 64))
            if not rows:
                self.done = True
                self.cur.close()
            for key, doc in rows:
                self.keys.append(key / KEY_SCALE)  # at least impact(): rounded up when stored
                self.ids.append(doc)

    def close(self) -> None:
        if not self.done:
            self.done = True
            self.cur.close()


class SqliteIndex:
    """LocalIndex's interface on SQLite. Thread-safe the same way: the read/write lock, and a
    connection per thread."""

    def __init__(self, data_dir: str | None = None):
        if data_dir is None:  # tests and throwaway use: a temporary file, removed with the index
            data_dir = tempfile.mkdtemp(prefix="geofed-index-")
            weakref.finalize(self, shutil.rmtree, data_dir, True)
        os.makedirs(data_dir, exist_ok=True)
        self.path = os.path.join(data_dir, FILE)
        self._local = threading.local()
        self._lock = RWLock()
        self.docs = _DocsView(self, self._db, self._load)
        self.prune = True  # top-k shortcuts (pruned_rank, dated_rank); off: score every candidate
        self.version = 0  # goes up with every write (see LocalIndex._changed)
        self.on_change: Callable[[int], object] | None = None  # called with the new version after a write, in the writer's thread
        old = self._older_file()
        db = self._db()
        db.executescript(SCHEMA)
        db.execute(f"PRAGMA user_version = {VERSION}")
        self._ref = self._stored_ref(db)
        self._file_sounds(db)
        row = db.execute("SELECT value FROM meta WHERE key = 'zdict'").fetchone()
        self._zdict: bytes | None = row[0] if row else None
        self._index_word_forms(db)
        if old:
            self._import_older(old)
        log_file = os.path.join(data_dir, "docs.jsonl")
        if os.path.exists(log_file):  # coming from the in-memory index: take its documents over once
            self._import_log(log_file)
            os.replace(log_file, log_file + ".imported")

    # ---- connection ---------------------------------------------------
    def _db(self) -> sqlite3.Connection:
        db: sqlite3.Connection | None = getattr(self._local, "db", None)
        if db is None:
            db = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
            db.execute("PRAGMA synchronous = NORMAL")
            db.execute("PRAGMA busy_timeout = 10000")
            self._local.db = db
        return db

    def close(self) -> None:
        """Close this thread's connection."""
        self._db().close()

    def _data(self, blob: bytes) -> dict[str, Any]:
        """A document's data from docs.data (see _compress)."""
        if blob[0] == 1:
            d = zlib.decompressobj(zdict=cast(bytes, self._zdict))  # made with it: there is one
            return json.loads(d.decompress(blob[1:]) + d.flush())
        return json.loads(zlib.decompress(blob[1:]))

    def _make_zdict(self, db: sqlite3.Connection) -> None:
        """The dictionary for compressing documents, once there are enough of them: the end of
        a sample of their JSON (zlib uses at most 32 KB, the end most)."""
        rows = db.execute("SELECT data FROM data ORDER BY rid LIMIT 400").fetchall()
        if len(rows) < ZDICT_AFTER * 0.8:
            return
        zdict = b"".join(json.dumps(self._data(r[0])).encode() for r in rows)[-32768:]
        db.execute("INSERT INTO meta VALUES ('zdict', ?)", (zdict,))
        self._zdict = zdict

    def _index_word_forms(self, db: sqlite3.Connection) -> None:
        """An index made before stems and compound parts (see index.index_terms): indexed again, once."""
        if db.execute("SELECT 1 FROM meta WHERE key = 'word_forms'").fetchone():
            return
        rows = db.execute("SELECT d.owner, x.data FROM docs d JOIN data x ON x.rid = d.rid ORDER BY d.rid").fetchall()
        if rows:
            log.info("indexing %d documents again, with stems and compound parts", len(rows))
            db.execute("BEGIN IMMEDIATE")
            for table in ("docs", "data", "postings", "terms", "deletes", "alphabet", "owners", "buckets"):
                db.execute(f"DELETE FROM {table}")
            db.execute("COMMIT")
            by_owner: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for owner, blob in rows:
                by_owner[owner].append(self._data(blob))
            for owner, docs in by_owner.items():
                for i in range(0, len(docs), 2000):
                    self.put_many(docs[i:i + 2000], owner)
        db.execute("INSERT OR REPLACE INTO meta VALUES ('word_forms', 1)")

    @staticmethod
    def _file_sounds(db: sqlite3.Connection) -> None:
        """An index made before sound keys (see index.sound_key): its words filed under them, once."""
        if db.execute("SELECT 1 FROM meta WHERE key = 'sounds'").fetchone():
            return
        db.execute("BEGIN IMMEDIATE")
        db.executemany("INSERT OR IGNORE INTO deletes VALUES (?,?)",
                       ((SOUND + sound_key(t), i) for i, t in db.execute("SELECT id, term FROM terms").fetchall()))
        db.execute("INSERT INTO meta VALUES ('sounds', 1)")
        db.execute("COMMIT")

    @staticmethod
    def _stored_ref(db: sqlite3.Connection) -> float | None:
        row = db.execute("SELECT value FROM meta WHERE key = 'ref_len'").fetchone()
        return row[0] if row else None

    def _older_file(self) -> str | None:
        """An index file of an earlier layout (text ids, postings stored three times) is moved
        aside, to be read into a new one (_import_older). Its name, or None."""
        if not os.path.exists(self.path):
            return None
        db = sqlite3.connect(self.path)
        try:
            cols = {r[1] for r in db.execute("PRAGMA table_info(docs)")}
            if not cols or "rid" in cols:
                return None
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # everything in the file itself
        finally:
            db.close()
        old = self.path + ".v1"
        os.replace(self.path, old)
        for ext in ("-wal", "-shm"):
            if os.path.exists(self.path + ext):
                os.remove(self.path + ext)
        return old

    def _import_older(self, old: str) -> None:
        """The documents of an index file of an earlier layout, indexed again (once)."""
        src = sqlite3.connect(old)
        try:
            n, owner = 0, ""  # owner: set before the first batch is put
            batch: list[dict[str, Any]] = []
            for doc_owner, data in src.execute("SELECT owner, data FROM docs ORDER BY owner"):
                if batch and (doc_owner != owner or len(batch) >= 2000):
                    self.put_many(batch, owner)
                    n, batch = n + len(batch), []
                owner = doc_owner
                batch.append(json.loads(data))
            if batch:
                self.put_many(batch, owner)
                n += len(batch)
        finally:
            src.close()
        log.info("index: %d documents taken over from %s (the old file can be removed)", n, old)

    def _avgdl(self, db: sqlite3.Connection) -> float | None:
        n, total = db.execute("SELECT SUM(n), SUM(total_len) FROM owners").fetchone()
        return (total / n or 1.0) if n else None

    def _rekey(self, db: sqlite3.Connection) -> None:
        """Every posting's impact key again, with the average length now (see impact())."""
        ref = self._avgdl(db)
        if ref is None:
            return
        db.execute("DELETE FROM postings")  # and made again from each document's words, with the new keys
        for rows in iter(lambda c=db.execute("SELECT rid, length, bucket, terms FROM docs"): c.fetchmany(2000), []):
            db.executemany("INSERT INTO postings VALUES (?,?,?,?)",
                           [(t, bucket, _key(n, length, ref), rid) for rid, length, bucket, blob in rows
                            for t, n in _unpack(blob)])
        db.execute("INSERT OR REPLACE INTO meta VALUES ('ref_len', ?)", (ref,))
        self._ref = ref

    def _import_log(self, path: str) -> None:
        from .index import LocalIndex
        old = LocalIndex(None)
        old.replay(path)
        by_owner: dict[str, list[dict[str, Any]]] = {}
        for d in old.docs.values():
            by_owner.setdefault(d.owner, []).append(d.data)
        for owner, docs in by_owner.items():
            for part in _chunks(docs, 2000):
                self.put_many(part, owner)

    # ---- mutation -----------------------------------------------------
    def reading(self) -> AbstractContextManager[None]:
        return self._lock.read()

    def put(self, doc: dict[str, Any], owner: str) -> None:
        self.put_many([doc], owner)

    def put_many(self, docs: list[dict[str, Any]], owner: str) -> None:
        with self._lock.write():
            db = self._db()
            db.execute("BEGIN")
            try:
                tokens = [doc_tokens(doc) for doc in docs]
                tfs = index_terms(tokens, lambda words: {t: df for t, (_, df) in self._terms(db, words).items()})
                for doc, toks, tf in zip(docs, tokens, tfs):
                    self._delete(db, doc["id"])
                    self._put(db, doc, owner, len(toks), tf)
                avg = self._avgdl(db)
                if avg and (self._ref is None or not 1 / REKEY <= avg / self._ref <= REKEY):
                    self._rekey(db)  # the keys stay valid, but would no longer be tight
                if self._zdict is None and sum(n for n, _ in self._owners().values()) >= ZDICT_AFTER:
                    self._make_zdict(db)
                db.execute("COMMIT")
                if docs:
                    self._changed()
            except BaseException:
                db.execute("ROLLBACK")
                self._ref = self._stored_ref(db)  # as it was (a rekey or dictionary may have been undone)
                row = db.execute("SELECT value FROM meta WHERE key = 'zdict'").fetchone()
                self._zdict = row[0] if row else None
                raise

    def delete(self, doc_id: str) -> bool:
        with self._lock.write():
            db = self._db()
            db.execute("BEGIN")
            try:
                ok = self._delete(db, doc_id)
                db.execute("COMMIT")
                if ok:
                    self._changed()
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return ok

    def _changed(self) -> None:
        self.version += 1
        if self.on_change:
            self.on_change(self.version)

    def _term_ids(self, db: sqlite3.Connection, words: Iterable[str]) -> dict[str, int]:
        """Each word's id, made for new words; every word's df goes up by one."""
        ids: dict[str, int] = {}
        new: list[str] = []
        for t in words:
            row = db.execute("SELECT id FROM terms WHERE term = ?", (t,)).fetchone()
            if row:
                ids[t] = row[0]
            else:
                new.append(t)
        db.executemany("UPDATE terms SET df = df + 1 WHERE id = ?", [(i,) for i in ids.values()])
        for t in new:
            ids[t] = cast(int, db.execute("INSERT INTO terms (term, df, rev) VALUES (?, 1, ?)", (t, t[::-1])).lastrowid)
        new = [t for t in new if not derived(t)]  # stems and compound parts are no spelling variants
        if new:
            db.executemany("INSERT OR IGNORE INTO deletes VALUES (?,?)", [(k, ids[t]) for t in new for k in filing_keys(t)])
            db.executemany("INSERT OR IGNORE INTO alphabet VALUES (?)", [(c,) for c in set("".join(new))])
        return ids

    def _bucket_id(self, db: sqlite3.Connection, name: str) -> int:
        db.execute("INSERT INTO buckets (name, n) VALUES (?, 1) ON CONFLICT (name) DO UPDATE SET n = n + 1", (name,))
        return db.execute("SELECT id FROM buckets WHERE name = ?", (name,)).fetchone()[0]

    def _put(self, db: sqlite3.Connection, doc: dict[str, Any], owner: str, length: int, tf: Counter[str]) -> None:
        if self._ref is None:  # the first document: keys need some average length to start with
            self._ref = float(length or 1)
            db.execute("INSERT OR REPLACE INTO meta VALUES ('ref_len', ?)", (self._ref,))
        loc = doc.get("location")
        if loc:
            lat, lon = loc["lat"], loc["lon"]
            cell: tuple[int, int] | tuple[None, None] = grid_cell(lat, lon)
        else:
            lat = lon = None
            cell = (None, None)
        bucket = self._bucket_id(db, bucket_of(doc))
        ids = self._term_ids(db, tf)
        rid = db.execute("INSERT INTO docs (id, owner, length, lat, lon, cell_lat, cell_lon, kind, date, "
                         "ends, bucket, terms) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                         (doc["id"], owner, length, lat, lon, *cell, doc.get("kind") or "page",
                          doc.get("date"), doc.get("ends"), bucket, _pack((ids[t], n) for t, n in tf.items()))).lastrowid
        db.execute("INSERT INTO data VALUES (?, ?)", (rid, _compress(doc, self._zdict)))
        db.executemany("INSERT INTO postings VALUES (?,?,?,?)",
                       [(ids[t], bucket, _key(n, length, self._ref), rid) for t, n in tf.items()])
        db.execute("INSERT INTO owners VALUES (?, 1, ?) ON CONFLICT (owner) DO UPDATE "
                   "SET n = n + 1, total_len = total_len + excluded.total_len", (owner, length))

    def _delete(self, db: sqlite3.Connection, doc_id: str) -> bool:
        row = db.execute("SELECT rid, owner, length, bucket, terms FROM docs WHERE id = ?", (doc_id,)).fetchone()
        if not row:
            return False
        rid, owner, length, bucket, blob = row
        pairs = _unpack(blob)
        ref = cast(float, self._ref)  # set with the first document
        # by key: the impact is what _put or the last _rekey computed, with the same ref_len
        done = db.executemany("DELETE FROM postings WHERE term = ? AND bucket = ? AND impact = ? AND doc = ?",
                              [(t, bucket, _key(n, length, ref), rid) for t, n in pairs]).rowcount
        if done < len(pairs):  # (should not happen) the slow way: within the word's bucket
            db.executemany("DELETE FROM postings WHERE term = ? AND bucket = ? AND doc = ?",
                           [(t, bucket, rid) for t, _ in pairs])
        db.execute("DELETE FROM docs WHERE rid = ?", (rid,))
        db.execute("DELETE FROM data WHERE rid = ?", (rid,))
        db.execute("UPDATE buckets SET n = n - 1 WHERE id = ?", (bucket,))
        db.execute("DELETE FROM buckets WHERE id = ? AND n <= 0", (bucket,))
        term_ids = [t for t, _ in pairs]
        db.executemany("UPDATE terms SET df = df - 1 WHERE id = ?", [(t,) for t in term_ids])
        gone: list[tuple[int, str]] = []
        for part in _chunks(term_ids):
            gone += db.execute(f"SELECT id, term FROM terms WHERE df <= 0 AND id IN ({_marks(len(part))})", part).fetchall()
        if gone:
            db.executemany("DELETE FROM deletes WHERE key = ? AND term = ?",
                           [(k, i) for i, t in gone if not derived(t) for k in filing_keys(t)])
            db.executemany("DELETE FROM terms WHERE id = ?", [(i,) for i, _ in gone])
        db.execute("UPDATE owners SET n = n - 1, total_len = total_len - ? WHERE owner = ?", (length, owner))
        db.execute("DELETE FROM owners WHERE owner = ? AND n <= 0", (owner,))
        return True

    # ---- introspection ------------------------------------------------
    def _owners(self) -> dict[str, tuple[int, int]]:
        return {o: (n, t) for o, n, t in self._db().execute("SELECT owner, n, total_len FROM owners")}

    def _covers(self, owners: set[str] | None) -> bool:
        return owners is None or all(o in owners for o in self._owners())

    def _terms(self, db: sqlite3.Connection, words: Iterable[str]) -> dict[str, tuple[int, int]]:
        """The indexed ones of these words: word -> (id, df)."""
        words = list(set(words))
        out: dict[str, tuple[int, int]] = {}
        for part in _chunks(words):
            out.update({t: (i, df) for t, i, df in
                        db.execute(f"SELECT term, id, df FROM terms WHERE term IN ({_marks(len(part))})", part)})
        return out

    def _df_many(self, terms: Iterable[str], owners: set[str] | None) -> dict[str, int]:
        terms = list(set(terms))
        out = dict.fromkeys(terms, 0)
        db = self._db()
        known = self._terms(db, terms)
        if owners is None or self._covers(owners):
            out.update({t: df for t, (_, df) in known.items()})
            return out
        word = {i: t for t, (i, _) in known.items()}
        own = sorted(owners)
        for part in _chunks(list(word), CHUNK - len(own)):
            for i, n in db.execute(
                    f"SELECT p.term, COUNT(*) FROM postings p JOIN docs d ON d.rid = p.doc "
                    f"WHERE p.term IN ({_marks(len(part))}) AND d.owner IN ({_marks(len(own))}) GROUP BY p.term",
                    part + own):
                out[word[i]] = n
        return out

    def count(self, owners: set[str] | None = None) -> int:
        with self._lock.read():
            held = self._owners()
            return sum(n for o, (n, _) in held.items() if owners is None or o in owners)

    def extent(self, owner: str) -> BBox | None:
        with self._lock.read():
            db = self._db()

            def one(sql: str) -> Any:
                return db.execute(sql, (owner,)).fetchone()[0]
            min_lat = one("SELECT MIN(lat) FROM docs WHERE owner = ? AND lat IS NOT NULL")
            if min_lat is None:
                return None
            return BBox(one("SELECT MIN(lon) FROM docs WHERE owner = ? AND lon IS NOT NULL"), min_lat,
                        one("SELECT MAX(lon) FROM docs WHERE owner = ?"),
                        one("SELECT MAX(lat) FROM docs WHERE owner = ?"))

    def stats(self, terms: Iterable[str], owners: set[str] | None) -> Stats:
        with self._lock.read():
            return self._stats(terms, owners)

    def _stats(self, terms: Iterable[str], owners: set[str] | None) -> Stats:
        held = [v for o, v in self._owners().items() if owners is None or o in owners]
        return Stats(sum(n for n, _ in held), sum(t for _, t in held), self._df_many(terms, owners))

    def variants(self, terms: Iterable[str], owners: set[str] | None,
                 per_kind: int = 10) -> dict[str, dict[str, str]]:
        """See LocalIndex.variants: the same words, found with SQL lookups."""
        with self._lock.read():
            db = self._db()
            alphabet = [r[0] for r in db.execute("SELECT c FROM alphabet")]

            def longer(t: str) -> set[str]:
                a, b = compound_range(t)
                found = {r[0] for r in db.execute("SELECT term FROM terms WHERE term >= ? AND term < ?", (a, b))}
                a, b = compound_range(t[::-1])
                found |= {r[0][::-1] for r in db.execute("SELECT rev FROM terms WHERE rev >= ? AND rev < ?", (a, b))}
                return {w for w in found if len(w) >= len(t) + COMPOUND_EXTRA and not derived(w)}

            def near(t: str, maxd: int) -> set[str]:
                keys = list(near_keys(t, maxd, alphabet))
                cands: set[str] = set()
                for part in _chunks(keys):
                    m = _marks(len(part))
                    cands |= {r[0] for r in db.execute(f"SELECT term FROM terms WHERE term IN ({m})", part)}
                    cands |= {r[0] for r in db.execute(f"SELECT t.term FROM deletes x JOIN terms t ON t.id = x.term "
                                                       f"WHERE x.key IN ({m})", part)}
                return close_to(t, cands, maxd)

            found = {t: (longer(t), near(t, 2 if len(t) >= 8 else 1)) for t in set(terms)
                     if len(t) >= 4 and not t.isdigit()}
            df = self._df_many({w for c, f in found.values() for w in c | f}, owners)
            return pick_variants(found, lambda t: found[t][0], lambda t, _: found[t][1],
                                 lambda w: df.get(w, 0), per_kind)

    # ---- search -------------------------------------------------------
    def _load(self, ids: list[str], with_tf: bool = False) -> list[Doc]:
        """Whole documents, as Doc (tf: all its words when with_tf, else none)."""
        db = self._db()
        out: list[Doc] = []
        for part in _chunks(ids):
            rows = db.execute(f"SELECT d.id, d.owner, x.data, d.length, d.lat, d.lon, d.terms FROM docs d "
                              f"JOIN data x ON x.rid = d.rid "
                              f"WHERE d.id IN ({_marks(len(part))})", part).fetchall()
            docs = {r[0]: Doc(r[0], r[1], self._data(r[2]), r[3], Counter(), r[4], r[5]) for r in rows}
            if with_tf and rows:
                pairs = {r[0]: _unpack(r[6]) for r in rows}
                tids = list({t for ps in pairs.values() for t, _ in ps})
                word: dict[int, str] = {}
                for p in _chunks(tids):
                    word.update(db.execute(f"SELECT id, term FROM terms WHERE id IN ({_marks(len(p))})", p).fetchall())
                for i, ps in pairs.items():
                    docs[i].tf.update({word[t]: n for t, n in ps})
            out += [docs[i] for i in part if i in docs]
        return out

    def search(self, terms: list[str], stats: Stats | None, *, owners: set[str] | None = None,
               bbox: BBox | None = None, circle: tuple[float, float, float] | None = None,
               near: tuple[float, float] | None = None, half_life_km: float = 500.0,
               k: int = 10, groups: list[list[tuple[str, float]]] | None = None,
               kind: str | None = None, date_from: str | None = None, sort: str = "relevance",
               today: dt.date | None = None, past_events: bool = False,
               area_in: bool = False, explain: bool = False) -> list[dict[str, Any]]:
        """See LocalIndex.search. SQL narrows the candidates (words, grid cells, owner, kind);
        rank() checks every filter and scores them, as in the in-memory index."""
        groups, terms = query_groups(terms, groups)
        with self._lock.read():
            db = self._db()
            if circle and not bbox:
                bbox = BBox.around(*circle)
            where: list[str] = []
            args: list[Any] = []
            box: str | None = None
            if bbox:
                lat0, lon0 = grid_cell(bbox.min_lat, bbox.min_lon)
                lat1, lon1 = grid_cell(bbox.max_lat, bbox.max_lon)
                box = "(d.cell_lat BETWEEN ? AND ? AND d.cell_lon BETWEEN ? AND ?)"
                where.append(f"({box} OR d.lat IS NULL)" if area_in else box)
                args += [lat0, lat1, lon0, lon1]
            if owners is not None and not self._covers(owners):  # on a crawl node the owners hold everything: no condition
                own = sorted(owners)
                where.append(f"d.owner IN ({_marks(len(own))})")
                args += own
            if kind:
                where.append("d.kind = ?")
                args.append(kind)
            known = self._terms(db, terms)  # word -> (id, df); words found nowhere have no postings
            word = {i: t for t, (i, _) in known.items()}
            docs: dict[str, Doc] = {}

            def doc(r: Any) -> Doc | None:
                """A row of DOC_COLS as Doc, with the query's words from its blob (None: it has
                none of them, so it is no candidate of a search with words)."""
                d = docs.get(r[0])
                if d is None:
                    tf = _tf(r[8], word) if word else {}
                    if terms and not tf:
                        return None
                    data: dict[str, Any] = {"kind": r[5]}
                    if r[6] is not None:
                        data["date"] = r[6]
                    if r[7] is not None:
                        data["ends"] = r[7]
                    d = docs[r[0]] = Doc(r[0], r[1], data, r[2], tf, r[3], r[4])  # tf: only the query's words
                return d

            filters = Filters(owners=owners, bbox=bbox, circle=circle, near=near, half_life_km=half_life_km,
                              kind=kind, date_from=date_from, past_events=past_events, area_in=area_in)
            today = today or dt.date.today()
            if self.prune and not terms and kind and sort in ("soonest", "newest"):
                top = self._dated(db, where, args, kind, sort, k, today, date_from, past_events, doc, groups, filters)
            elif terms:
                postings = sum(df for _, df in known.values())
                in_box = db.execute("SELECT COUNT(*) FROM docs d WHERE " + box, args[:4]).fetchone()[0] \
                    if box is not None and not area_in else None
                if (self.prune and sort == "relevance" and postings >= PRUNE_MIN and self._ref
                        and (in_box is None or in_box >= max(PRUNE_MIN, sum(n for n, _ in self._owners().values()) // 2))):
                    # many documents have the words, and the place (if any) holds at least half of
                    # all documents: a smaller one narrows the candidates down better than pruning
                    top = self._pruned(db, terms, word, groups, stats or self._stats(terms, owners), k, today,
                                       doc, filters, self._ref)
                    full = {d.id: d.data for d in self._load([x[2].id for x in top])}
                    return [as_hit(x, groups, explain, full[x[2].id]) for x in top]
                if in_box is not None and in_box < postings:
                    # fewer documents in the box than postings of the words: from the place, with
                    # each document's words from its row
                    for r in db.execute(f"SELECT {DOC_COLS} FROM docs d WHERE " + " AND ".join(where), args):
                        doc(r)
                else:
                    for part in _chunks(list(word), CHUNK - len(args)):
                        sql = (f"SELECT {DOC_COLS} FROM postings p JOIN docs d ON d.rid = p.doc "
                               f"WHERE p.term IN ({_marks(len(part))})" + "".join(f" AND {w}" for w in where))
                        for r in db.execute(sql, part + args):
                            doc(r)
                top = None
            else:
                sql = f"SELECT {DOC_COLS} FROM docs d" + (" WHERE " + " AND ".join(where) if where else "")
                for r in db.execute(sql, args):
                    doc(r)
                top = None
            if top is None:
                stats = stats or self._stats(terms, owners)
                top = rank(docs.values(), terms, groups, stats, k=k, sort=sort, today=today, **filters)
            full = {d.id: d.data for d in self._load([x[2].id for x in top])}
            return [as_hit(x, groups, explain, full[x[2].id]) for x in top]

    def _dated(self, db: sqlite3.Connection, where: list[str], args: list[Any], kind: str, sort: str, k: int,
               today: dt.date, date_from: str | None, past_events: bool, doc: Callable[[Any], Doc | None],
               groups: list[Group], filters: Filters) -> list[Ranked]:
        """dated_rank over the documents of this kind by date (index docs_kind_date, read as far
        as needed): from the first day they may end on, plus those that began before it and
        still run (index docs_kind_ends)."""
        low = date_low(kind, today.isoformat(), date_from, past_events)
        rest = "".join(f" AND {w}" for w in where[:-1])  # where ends with the kind (asked here)
        rest_args = args[:-1]
        order = "ASC" if sort == "soonest" else "DESC"
        row_doc = cast(Callable[[Any], Doc], doc)  # no words asked: every row is a Doc
        cond, params = "d.kind = ? AND d.date IS NOT NULL", [kind]
        extra: list[Doc] = []
        if low:
            cond += " AND d.date >= ?"
            params.append(low)
            extra = [row_doc(r) for r in db.execute(
                f"SELECT {DOC_COLS} FROM docs d WHERE d.kind = ? AND d.ends >= ? AND d.date < ?{rest}",
                [kind, low, low] + rest_args)]
        cur = db.execute(f"SELECT {DOC_COLS} FROM docs d INDEXED BY docs_kind_date WHERE {cond}{rest} "
                         f"ORDER BY d.kind {order}, d.date {order}", params + rest_args)

        def batches() -> Iterator[list[Doc]]:
            size = max(k * 2, 32)
            try:
                while rows := cur.fetchmany(size):
                    yield [row_doc(r) for r in rows]
                    size = min(size * 2, 4096)
            finally:
                cur.close()
        return dated_rank(batches(), extra, [], groups, Stats(), k=k, sort=sort, today=today, **filters)

    def _pruned(self, db: sqlite3.Connection, terms: list[str], word: dict[int, str], groups: list[Group],
                stats: Stats, k: int, today: dt.date, doc: Callable[[Any], Doc | None], filters: Filters,
                ref: float) -> list[Ranked]:
        """pruned_rank over the postings by (term, bucket, impact); doc: a row as Doc; ref: self._ref."""
        kind = filters["kind"]
        buckets = [(i, name) for i, name in db.execute("SELECT id, name FROM buckets")
                   if not kind or name == "p" or name[0] == kind[0]]
        streams = {name: {t: _Postings(db, i, b, ref) for i, t in word.items()} for b, name in buckets}

        def fetch(rids: list[int]) -> list[Doc]:
            found: list[Doc] = []
            for part in _chunks(rids):
                found += [d for r in db.execute(f"SELECT {DOC_COLS} FROM docs d WHERE d.rid IN ({_marks(len(part))})", part)
                          if (d := doc(r)) is not None]
            return found

        try:
            return pruned_rank(streams, fetch, terms, groups, stats, k=k, today=today, **filters)
        finally:
            for ss in streams.values():
                for s in ss.values():
                    s.close()
