"""The index in SQLite: the same interface and the same results as LocalIndex, but on disk.

Memory no longer grows with the number of documents and nothing is replayed at startup. It
uses Python's own sqlite3, so there is nothing extra to install or run, and our own tokens
(not FTS5's), so a document is found and scored exactly as in the in-memory index: candidates
come from SQL, rank() in index.py scores them.

Tables:
  docs      one row per document, with the fields the filters need as columns
  postings  (term, doc, tf), with the document's freshness bucket and the posting's impact()
            key, indexed by (term, bucket, impact) for top-k pruning (pruned_rank)
  terms     every indexed word with its document frequency and the word reversed (suffixes)
  deletes   every word filed under each of its one-letter deletions (spelling variants)
  owners    per owner the number of documents and their total length
  buckets   per freshness bucket the number of documents
  meta      ref_len: the average length the impact keys were computed with
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
import threading
import weakref
from collections import Counter
from typing import Iterable, Iterator

from .geo import BBox
from .index import (COMPOUND_EXTRA, PRUNE_MIN, Doc, RWLock, Stats, Stream, _cell, _deletes, as_hit,
                    bucket_of, close_to, compound_range, doc_tokens, impact, near_keys, pick_variants,
                    pruned_rank, query_groups, rank)

SCHEMA = """
PRAGMA journal_mode = WAL;
CREATE TABLE IF NOT EXISTS docs (
    id TEXT PRIMARY KEY, owner TEXT NOT NULL, data TEXT NOT NULL, length INTEGER NOT NULL,
    lat REAL, lon REAL, cell_lat INTEGER, cell_lon INTEGER,
    kind TEXT NOT NULL, date TEXT, ends TEXT, bucket TEXT NOT NULL DEFAULT 'p');
CREATE INDEX IF NOT EXISTS docs_cell ON docs (cell_lat, cell_lon);
CREATE INDEX IF NOT EXISTS docs_owner_lat ON docs (owner, lat);
CREATE INDEX IF NOT EXISTS docs_owner_lon ON docs (owner, lon);
CREATE INDEX IF NOT EXISTS docs_unlocated ON docs (id) WHERE lat IS NULL;
CREATE INDEX IF NOT EXISTS docs_kind ON docs (kind);
CREATE TABLE IF NOT EXISTS postings (
    term TEXT NOT NULL, doc TEXT NOT NULL, tf INTEGER NOT NULL,
    bucket TEXT NOT NULL DEFAULT 'p', impact REAL NOT NULL DEFAULT 0, PRIMARY KEY (term, doc)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS postings_doc ON postings (doc);
CREATE TABLE IF NOT EXISTS terms (term TEXT PRIMARY KEY, df INTEGER NOT NULL, rev TEXT NOT NULL) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS terms_rev ON terms (rev);
CREATE TABLE IF NOT EXISTS deletes (key TEXT NOT NULL, word TEXT NOT NULL, PRIMARY KEY (key, word)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS alphabet (c TEXT PRIMARY KEY) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS owners (owner TEXT PRIMARY KEY, n INTEGER NOT NULL, total_len INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS buckets (bucket TEXT PRIMARY KEY, n INTEGER NOT NULL) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value) WITHOUT ROWID;
"""
IMPACT_INDEX = "CREATE INDEX IF NOT EXISTS postings_impact ON postings (term, bucket, impact DESC)"
REKEY = 1.5  # the average length moved this factor away from the keys' ref_len: compute them again
FILE = "index.sqlite"
CHUNK = 900  # parameters per IN (...): well below SQLite's limit


def _chunks(items: list, n: int = CHUNK) -> Iterator[list]:
    for i in range(0, len(items), n):
        yield items[i:i + n]


def _marks(n: int) -> str:
    return ",".join("?" * n)


class _DocsView:
    """index.docs for code outside the index: read-only, a Doc per id, loaded when asked."""

    def __init__(self, ix: "SqliteIndex") -> None:
        self.ix = ix

    def get(self, doc_id: str, default=None):
        rows = self.ix._load([doc_id], with_tf=True)
        return rows[0] if rows else default

    def __getitem__(self, doc_id: str) -> Doc:
        d = self.get(doc_id)
        if d is None:
            raise KeyError(doc_id)
        return d

    def __contains__(self, doc_id) -> bool:
        return self.ix._db().execute("SELECT 1 FROM docs WHERE id = ?", (doc_id,)).fetchone() is not None

    def __len__(self) -> int:
        return self.ix.count()

    def __iter__(self) -> Iterator[str]:
        return iter([r[0] for r in self.ix._db().execute("SELECT id FROM docs")])

    def keys(self):
        return list(self)

    def values(self) -> list[Doc]:
        return [d for ids in _chunks(list(self)) for d in self.ix._load(ids, with_tf=True)]

    def items(self) -> list[tuple[str, Doc]]:
        return [(d.id, d) for d in self.values()]


class _Postings(Stream):
    """A word's postings in one bucket, highest key first, read from SQL as they are needed."""

    def __init__(self, db: sqlite3.Connection, term: str, bucket: str, ref: float):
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
                self.keys.append(key)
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
        self.docs = _DocsView(self)
        self.prune = True  # top-k pruning (pruned_rank); off: score every candidate
        db = self._db()
        db.executescript(SCHEMA)
        if "impact" not in {r[1] for r in db.execute("PRAGMA table_info(postings)")}:
            self._add_impact(db)  # made before top-k pruning
        db.execute(IMPACT_INDEX)
        row = db.execute("SELECT value FROM meta WHERE key = 'ref_len'").fetchone()
        self._ref = row[0] if row else None
        log = os.path.join(data_dir, "docs.jsonl")
        if os.path.exists(log):  # coming from the in-memory index: take its documents over once
            self._import_log(log)
            os.replace(log, log + ".imported")

    # ---- connection ---------------------------------------------------
    def _db(self) -> sqlite3.Connection:
        db = getattr(self._local, "db", None)
        if db is None:
            db = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
            db.execute("PRAGMA synchronous = NORMAL")
            db.execute("PRAGMA busy_timeout = 10000")
            self._local.db = db
        return db

    def _add_impact(self, db: sqlite3.Connection) -> None:
        """Buckets and impact keys for an index made before there were any."""
        db.execute("BEGIN")
        try:
            db.execute("ALTER TABLE docs ADD COLUMN bucket TEXT NOT NULL DEFAULT 'p'")
            db.execute("ALTER TABLE postings ADD COLUMN bucket TEXT NOT NULL DEFAULT 'p'")
            db.execute("ALTER TABLE postings ADD COLUMN impact REAL NOT NULL DEFAULT 0")
            db.create_function("geofed_bucket", 2, lambda kind, date: bucket_of({"kind": kind, "date": date}),
                               deterministic=True)
            db.execute("UPDATE docs SET bucket = geofed_bucket(kind, date)")
            db.execute("UPDATE postings SET bucket = (SELECT bucket FROM docs WHERE id = postings.doc)")
            db.execute("INSERT INTO buckets SELECT bucket, COUNT(*) FROM docs GROUP BY bucket")
            self._rekey(db)
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise

    def _avgdl(self, db: sqlite3.Connection) -> float | None:
        n, total = db.execute("SELECT SUM(n), SUM(total_len) FROM owners").fetchone()
        return (total / n or 1.0) if n else None

    def _rekey(self, db: sqlite3.Connection) -> None:
        """Every posting's impact key again, with the average length now (see impact())."""
        ref = self._avgdl(db)
        if ref is None:
            return
        db.create_function("geofed_impact", 3, impact, deterministic=True)
        db.execute("UPDATE postings SET impact = geofed_impact(tf, (SELECT length FROM docs WHERE id = postings.doc), ?)",
                   (ref,))
        db.execute("INSERT OR REPLACE INTO meta VALUES ('ref_len', ?)", (ref,))
        self._ref = ref

    def _import_log(self, path: str) -> None:
        from .index import LocalIndex
        old = LocalIndex(None)
        old._replay(path)
        by_owner: dict[str, list[dict]] = {}
        for d in old.docs.values():
            by_owner.setdefault(d.owner, []).append(d.data)
        for owner, docs in by_owner.items():
            for part in _chunks(docs, 2000):
                self.put_many(part, owner)

    # ---- mutation -----------------------------------------------------
    def reading(self):
        return self._lock.read()

    def put(self, doc: dict, owner: str) -> None:
        self.put_many([doc], owner)

    def put_many(self, docs: list[dict], owner: str) -> None:
        with self._lock.write():
            db = self._db()
            db.execute("BEGIN")
            try:
                for doc in docs:
                    self._delete(db, doc["id"])
                    self._put(db, doc, owner)
                avg = self._avgdl(db)
                if avg and (self._ref is None or not 1 / REKEY <= avg / self._ref <= REKEY):
                    self._rekey(db)  # the keys stay valid, but would no longer be tight
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise

    def delete(self, doc_id: str) -> bool:
        with self._lock.write():
            db = self._db()
            db.execute("BEGIN")
            try:
                ok = self._delete(db, doc_id)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
            return ok

    def _put(self, db: sqlite3.Connection, doc: dict, owner: str) -> None:
        tokens = doc_tokens(doc)
        tf = Counter(tokens)
        loc = doc.get("location")
        lat, lon = (loc["lat"], loc["lon"]) if loc else (None, None)
        cell = _cell(lat, lon) if loc else (None, None)
        bucket, ref = bucket_of(doc), self._ref or len(tokens) or 1.0
        db.execute("INSERT INTO docs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                   (doc["id"], owner, json.dumps(doc), len(tokens), lat, lon, *cell,
                    doc.get("kind") or "page", doc.get("date"), doc.get("ends"), bucket))
        db.executemany("INSERT INTO postings VALUES (?,?,?,?,?)",
                       [(t, doc["id"], n, bucket, impact(n, len(tokens), ref)) for t, n in tf.items()])
        db.execute("INSERT INTO buckets VALUES (?, 1) ON CONFLICT (bucket) DO UPDATE SET n = n + 1", (bucket,))
        new = [t for t in tf if not db.execute("SELECT 1 FROM terms WHERE term = ?", (t,)).fetchone()]
        db.executemany("UPDATE terms SET df = df + 1 WHERE term = ?", [(t,) for t in tf if t not in new])
        if new:
            db.executemany("INSERT INTO terms VALUES (?, 1, ?)", [(t, t[::-1]) for t in new])
            db.executemany("INSERT OR IGNORE INTO deletes VALUES (?,?)",
                           [(k, t) for t in new for k in _deletes(t)])
            db.executemany("INSERT OR IGNORE INTO alphabet VALUES (?)", [(c,) for c in set("".join(new))])
        db.execute("INSERT INTO owners VALUES (?, 1, ?) ON CONFLICT (owner) DO UPDATE "
                   "SET n = n + 1, total_len = total_len + excluded.total_len", (owner, len(tokens)))

    def _delete(self, db: sqlite3.Connection, doc_id: str) -> bool:
        row = db.execute("SELECT owner, length, bucket FROM docs WHERE id = ?", (doc_id,)).fetchone()
        if not row:
            return False
        owner, length, bucket = row
        db.execute("UPDATE buckets SET n = n - 1 WHERE bucket = ?", (bucket,))
        db.execute("DELETE FROM buckets WHERE bucket = ? AND n <= 0", (bucket,))
        terms = [r[0] for r in db.execute("SELECT term FROM postings WHERE doc = ?", (doc_id,))]
        db.execute("DELETE FROM postings WHERE doc = ?", (doc_id,))
        db.execute("DELETE FROM docs WHERE id = ?", (doc_id,))
        db.executemany("UPDATE terms SET df = df - 1 WHERE term = ?", [(t,) for t in terms])
        gone = [t for t in terms if db.execute("SELECT df FROM terms WHERE term = ?", (t,)).fetchone()[0] <= 0]
        if gone:
            db.executemany("DELETE FROM terms WHERE term = ?", [(t,) for t in gone])
            db.executemany("DELETE FROM deletes WHERE key = ? AND word = ?",
                           [(k, t) for t in gone for k in _deletes(t)])
        db.execute("UPDATE owners SET n = n - 1, total_len = total_len - ? WHERE owner = ?", (length, owner))
        db.execute("DELETE FROM owners WHERE owner = ? AND n <= 0", (owner,))
        return True

    # ---- introspection ------------------------------------------------
    def _owners(self) -> dict[str, tuple[int, int]]:
        return {o: (n, t) for o, n, t in self._db().execute("SELECT owner, n, total_len FROM owners")}

    def _covers(self, owners: set[str] | None) -> bool:
        return owners is None or all(o in owners for o in self._owners())

    def _df_many(self, terms: Iterable[str], owners: set[str] | None) -> dict[str, int]:
        terms = list(set(terms))
        out = dict.fromkeys(terms, 0)
        db = self._db()
        every = self._covers(owners)
        for part in _chunks(terms):
            if every:
                rows = db.execute(f"SELECT term, df FROM terms WHERE term IN ({_marks(len(part))})", part)
            else:
                own = sorted(owners)
                rows = db.execute(
                    f"SELECT p.term, COUNT(*) FROM postings p JOIN docs d ON d.id = p.doc "
                    f"WHERE p.term IN ({_marks(len(part))}) AND d.owner IN ({_marks(len(own))}) GROUP BY p.term",
                    part + own)
            out.update(dict(rows.fetchall()))
        return out

    def count(self, owners: set[str] | None = None) -> int:
        with self._lock.read():
            held = self._owners()
            return sum(n for o, (n, _) in held.items() if owners is None or o in owners)

    def extent(self, owner: str) -> BBox | None:
        with self._lock.read():
            db = self._db()

            def one(sql: str):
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
                return {w for w in found if len(w) >= len(t) + COMPOUND_EXTRA}

            def near(t: str, maxd: int) -> set[str]:
                keys = list(near_keys(t, maxd, alphabet))
                cands: set[str] = set()
                for part in _chunks(keys):
                    m = _marks(len(part))
                    cands |= {r[0] for r in db.execute(f"SELECT term FROM terms WHERE term IN ({m})", part)}
                    cands |= {r[0] for r in db.execute(f"SELECT word FROM deletes WHERE key IN ({m})", part)}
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
        out = []
        for part in _chunks(ids):
            rows = db.execute(f"SELECT id, owner, data, length, lat, lon FROM docs WHERE id IN ({_marks(len(part))})", part)
            docs = {r[0]: Doc(r[0], r[1], json.loads(r[2]), r[3], Counter(), r[4], r[5]) for r in rows}
            if with_tf and docs:
                for i, t, n in db.execute(f"SELECT doc, term, tf FROM postings WHERE doc IN ({_marks(len(docs))})", list(docs)):
                    docs[i].tf[t] = n
            out += [docs[i] for i in part if i in docs]
        return out

    def search(self, terms: list[str], stats: Stats | None, *, owners: set[str] | None = None,
               bbox: BBox | None = None, circle: tuple[float, float, float] | None = None,
               near: tuple[float, float] | None = None, half_life_km: float = 500.0,
               k: int = 10, groups: list[list[tuple[str, float]]] | None = None,
               kind: str | None = None, date_from: str | None = None, sort: str = "relevance",
               today=None, past_events: bool = False,
               area_in: bool = False, explain: bool = False) -> list[dict]:
        """See LocalIndex.search. SQL narrows the candidates (words, grid cells, owner, kind);
        rank() checks every filter and scores them, as in the in-memory index."""
        groups, terms = query_groups(terms, groups)
        with self._lock.read():
            db = self._db()
            if circle and not bbox:
                bbox = BBox.around(*circle)
            where, args = [], []
            if bbox:
                lat0, lon0 = _cell(bbox.min_lat, bbox.min_lon)
                lat1, lon1 = _cell(bbox.max_lat, bbox.max_lon)
                box = "(d.cell_lat BETWEEN ? AND ? AND d.cell_lon BETWEEN ? AND ?)"
                where.append(f"({box} OR d.lat IS NULL)" if area_in else box)
                args += [lat0, lat1, lon0, lon1]
            if not self._covers(owners):  # on a gemeente the owners hold everything: no condition
                own = sorted(owners)
                where.append(f"d.owner IN ({_marks(len(own))})")
                args += own
            if kind:
                where.append("d.kind = ?")
                args.append(kind)
            cols = "d.id, d.owner, d.length, d.lat, d.lon, d.kind, d.date, d.ends"
            docs: dict[str, Doc] = {}

            def doc(r) -> Doc:
                d = docs.get(r[0])
                if d is None:
                    data = {"kind": r[5]}
                    if r[6] is not None:
                        data["date"] = r[6]
                    if r[7] is not None:
                        data["ends"] = r[7]
                    d = docs[r[0]] = Doc(r[0], r[1], data, r[2], Counter(), r[3], r[4])
                return d

            filters = dict(owners=owners, bbox=bbox, circle=circle, near=near, half_life_km=half_life_km,
                           kind=kind, date_from=date_from, past_events=past_events, area_in=area_in)
            if terms:
                # start from the place when the box holds fewer documents than the words do
                # (CROSS JOIN keeps that order); otherwise from the words' postings
                postings = sum(self._df_many(terms, None).values())
                in_box = db.execute("SELECT COUNT(*) FROM docs d WHERE " + box, args[:4]).fetchone()[0] \
                    if bbox is not None and not area_in else None
                by_place = in_box is not None and in_box < postings
                if (self.prune and sort == "relevance" and postings >= PRUNE_MIN and self._ref
                        and (in_box is None or in_box >= max(PRUNE_MIN, sum(n for n, _ in self._owners().values()) // 2))):
                    # many documents have the words, and the place (if any) holds at least half of
                    # all documents: a smaller one narrows the candidates down better than pruning
                    top = self._pruned(db, terms, groups, stats or self._stats(terms, owners), k, today,
                                       doc, cols, filters)
                    full = {d.id: d.data for d in self._load([x[2].id for x in top])}
                    return [as_hit(x, groups, explain, full[x[2].id]) for x in top]
                order = "docs d CROSS JOIN postings p" if by_place else "postings p JOIN docs d"
                for part in _chunks(terms, CHUNK - len(args)):
                    sql = (f"SELECT {cols}, p.term, p.tf FROM {order} ON d.id = p.doc "
                           f"WHERE p.term IN ({_marks(len(part))})" + "".join(f" AND {w}" for w in where))
                    for r in db.execute(sql, part + args):
                        doc(r).tf[r[8]] = r[9]
            else:
                sql = f"SELECT {cols} FROM docs d" + (" WHERE " + " AND ".join(where) if where else "")
                for r in db.execute(sql, args):
                    doc(r)
            stats = stats or self._stats(terms, owners)
            top = rank(docs.values(), terms, groups, stats, k=k, sort=sort, today=today, **filters)
            full = {d.id: d.data for d in self._load([x[2].id for x in top])}
            return [as_hit(x, groups, explain, full[x[2].id]) for x in top]

    def _pruned(self, db: sqlite3.Connection, terms: list[str], groups, stats: Stats, k: int, today,
                doc, cols: str, filters: dict) -> list[tuple]:
        """pruned_rank over the postings by (term, bucket, impact); doc: a row as Doc."""
        kind = filters["kind"]
        buckets = [r[0] for r in db.execute("SELECT bucket FROM buckets")
                   if not kind or r[0] == "p" or r[0][0] == kind[0]]
        streams = {b: {t: _Postings(db, t, b, self._ref) for t in terms} for b in buckets}

        def fetch(ids: list[str]) -> list[Doc]:
            found: list[Doc] = []
            for part in _chunks(ids, CHUNK - len(terms)):
                m = _marks(len(part))
                by_id = {r[0]: doc(r) for r in db.execute(f"SELECT {cols} FROM docs d WHERE d.id IN ({m})", part)}
                for i, t, n in db.execute(f"SELECT doc, term, tf FROM postings WHERE term IN ({_marks(len(terms))}) "
                                          f"AND doc IN ({m})", terms + part):
                    by_id[i].tf[t] = n
                found += by_id.values()
            return found

        try:
            return pruned_rank(streams, fetch, terms, groups, stats, k=k, today=today, **filters)
        finally:
            for ss in streams.values():
                for s in ss.values():
                    s.close()
