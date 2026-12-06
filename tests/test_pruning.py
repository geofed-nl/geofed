"""Top-k shortcuts (pruned_rank, dated_rank): the same hits and scores as scoring every candidate."""
import datetime as dt
import random
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from geofed.geo import BBox
from geofed.index import (FRESH_BOOST, PRUNE_MIN, Doc, LocalIndex, Ranked, Stats, Stream, bucket_bound, bucket_of,
                          freshness, impact, open_index, K1, B)
from geofed.index_sqlite import SqliteIndex
from geofed.node import expand_query

Index = LocalIndex | SqliteIndex

TODAY = dt.date(2026, 12, 5)
WORDS = ["kermis", "markt", "kerstmarkt", "adventszondag", "zondag", "koor", "fiets", "molen", "vught",
         "concert"] + [f"woord{i}" for i in range(40)]


def corpus(n: int, seed: int = 7) -> Iterator[dict[str, Any]]:
    rnd = random.Random(seed)
    for i in range(n):
        doc: dict[str, Any] = {"id": f"d{i}", "title": " ".join(rnd.choices(WORDS[:10], k=rnd.randrange(1, 4))),
               "body": " ".join(rnd.choices(WORDS, weights=[1 / (j + 1) for j in range(len(WORDS))],
                                            k=rnd.randrange(0, 200)))}
        r = rnd.random()
        if r < 0.15:
            doc["kind"], doc["date"] = "event", (TODAY + dt.timedelta(days=rnd.randrange(-90, 300))).isoformat()
            if rnd.random() < 0.3:
                doc["ends"] = (dt.date.fromisoformat(doc["date"]) + dt.timedelta(days=4)).isoformat()
        elif r < 0.3:
            doc["kind"], doc["date"] = "news", (TODAY - dt.timedelta(days=rnd.randrange(-5, 900))).isoformat()
        elif r < 0.32:
            doc["kind"] = "news"  # without a date
        if rnd.random() < 0.8:
            doc["location"] = {"lat": round(rnd.uniform(51.60, 51.70), 5), "lon": round(rnd.uniform(5.20, 5.40), 5)}
        yield doc


@pytest.fixture(scope="module", params=["memory", "sqlite"])
def ix(request: pytest.FixtureRequest) -> Index:
    ix = open_index(None, request.param)
    ix.put_many(list(corpus(6000)), "vught")
    return ix


def sqlite_index(data_dir: str | None) -> SqliteIndex:
    ix = open_index(data_dir, "sqlite")
    assert isinstance(ix, SqliteIndex)
    return ix


def run(ix: Index, q: dict[str, Any], prune: bool) -> list[dict[str, Any]]:
    q = dict(q)
    expand = q.pop("expand", False)
    stats: Stats | None = None
    groups: list[list[tuple[str, float]]] | None = None
    if expand:
        variants = ix.variants(q["terms"], None)
        stats = ix.stats(q["terms"] + [v for vs in variants.values() for v in vs], None)
        groups, _, _ = expand_query(q["terms"], variants, stats)
    ix.prune = prune
    try:
        terms = q.pop("terms")  # before the options: they are the rest of q
        opts: dict[str, Any] = {"today": TODAY, **q}
        return ix.search(terms, stats, groups=groups, **opts)
    finally:
        ix.prune = True


def same_top(a: list[dict[str, Any]], b: list[dict[str, Any]]) -> None:
    """The same scores in the same order; the same documents, except where scores tie at the end."""
    assert [h["score"] for h in a] == [h["score"] for h in b]
    if a:
        last = a[-1]["score"]
        assert {h["id"] for h in a if h["score"] != last} == {h["id"] for h in b if h["score"] != last}
    assert a == b or all(x["score"] == y["score"] for x, y in zip(a, b))


QUERIES: list[dict[str, Any]] = [
    dict(terms=["kermis"]),
    dict(terms=["kermis"], k=1),
    dict(terms=["kermis"], k=100),
    dict(terms=["markt", "zondag"]),
    dict(terms=["kermis", "woord30"], k=20),
    dict(terms=["adventzondag"], expand=True),
    dict(terms=["zondag"], expand=True, explain=True, k=30),
    dict(terms=["kermis"], kind="page"),
    dict(terms=["kermis"], kind="news"),
    dict(terms=["markt"], kind="event", date_from="2026-12-01"),
    dict(terms=["markt"], past_events=True),
    dict(terms=["concert"], near=(51.65, 5.3), half_life_km=3),
    dict(terms=["concert"], bbox=BBox(5.20, 51.60, 5.40, 51.70), area_in=True),
    dict(terms=["concert"], circle=(51.65, 5.3, 8.0)),
    dict(terms=["koor"], today=dt.date(2025, 6, 1)),   # before most dates
    dict(terms=["koor"], today=dt.date(2029, 1, 1)),   # after all of them
]


@pytest.mark.parametrize("q", QUERIES)
def test_pruning_finds_what_scoring_everything_finds(ix: Index, q: dict[str, Any]) -> None:
    q = {"k": 10, **q}
    a, b = run(ix, q, prune=False), run(ix, q, prune=True)
    assert a, "the query should find something"
    same_top(a, b)
    if q.get("explain"):
        assert all("_m" in h for h in b) and [h["_m"] for h in a] == [h["_m"] for h in b]


def test_pruning_with_the_federations_statistics(ix: Index) -> None:
    """A crawl node scores with statistics from elsewhere: larger documents on average, other df."""
    stats = ix.stats(["kermis", "markt"], None)
    stats.n_docs, stats.total_len = stats.n_docs * 40, stats.total_len * 400  # avgdl ×10
    stats.df["kermis"] = 3
    for k in (1, 10, 50):
        a = (ix.__setattr__("prune", False), ix.search(["kermis", "markt"], stats, k=k, today=TODAY))[1]
        b = (ix.__setattr__("prune", True), ix.search(["kermis", "markt"], stats, k=k, today=TODAY))[1]
        same_top(a, b)


def test_pruning_stays_right_as_documents_come_and_go(ix: Index) -> None:
    rnd = random.Random(3)
    docs = list(corpus(9000, seed=11))[6000:]
    for step in range(6):
        run(ix, dict(terms=["kermis"]), prune=True)  # builds (and keeps) the sorted postings
        for d in rnd.sample(docs, 120 * (step + 1)):  # new ones, and changes: more each round
            ix.put({**d, "id": f"d{rnd.randrange(9000)}"}, "vught")
        for _ in range(40):
            ix.delete(f"d{rnd.randrange(9000)}")
        for q in (dict(terms=["kermis"]), dict(terms=["kermis"], k=50), dict(terms=["markt", "molen"])):
            same_top(run(ix, {"k": 10, **q}, prune=False), run(ix, {"k": 10, **q}, prune=True))


def test_pruning_scores_only_a_part() -> None:
    """A word in nearly every document: the first batches settle the top 10."""
    ix = open_index(None, "memory")
    rnd = random.Random(1)
    ix.put_many([{"id": str(i), "title": "kermis " * rnd.randrange(1, 6), "body": "en " * rnd.randrange(5, 400)}
                 for i in range(30_000)], "vught")
    scored: list[Doc] = []
    import geofed.index as index
    real = index.rank

    def counting(docs: Iterable[Doc], *a: Any, **kw: Any) -> list[Ranked]:
        return real(scored.extend(docs) or docs, *a, **kw)
    index.rank = counting
    try:
        hits = ix.search(["kermis"], None, k=10)
    finally:
        index.rank = real
    assert len(hits) == 10 and len(scored) < 30_000 // 20


def test_the_bounds_hold() -> None:
    rnd = random.Random(2)
    for _ in range(2000):
        tf, length = rnd.randrange(1, 50), rnd.randrange(1, 5000)
        avgdl, ref = rnd.uniform(5, 5000), rnd.uniform(5, 5000)
        real = tf * (K1 + 1) / (tf + K1 * (1 - B + B * length / avgdl))
        assert real <= impact(tf, length, ref) * max(1.0, avgdl / ref) * (1 + 1e-12)
        doc = {"kind": rnd.choice(["news", "event", "page"]),
               "date": (TODAY + dt.timedelta(days=rnd.randrange(-400, 400))).isoformat()}
        if rnd.random() < 0.3:
            doc["ends"] = (dt.date.fromisoformat(doc["date"]) + dt.timedelta(days=rnd.randrange(0, 30))).isoformat()
        today = TODAY + dt.timedelta(days=rnd.randrange(-300, 300))
        assert freshness(doc, today) <= bucket_bound(bucket_of(doc), today) <= 1 + FRESH_BOOST
    assert bucket_of({"kind": "news"}) == bucket_of({"kind": "page", "date": "2026-01-01"}) == "p"
    s = Stream([3.0, 2.0, 1.0], ["a", "b", "c"], 100.0, frozenset({"b"}))
    s.batch = 2
    assert s.peek() == 3.0 and s.take() == ["a"] and s.peek() == 1.0 and s.take() == ["c"] and s.peek() == 0.0
    assert PRUNE_MIN > 0


def test_sqlite_pruning_reads_only_a_part(tmp_path: Path) -> None:
    ix = sqlite_index(str(tmp_path))
    rnd = random.Random(1)
    ix.put_many([{"id": str(i), "title": "kermis " * rnd.randrange(1, 6), "body": "markt " * rnd.randrange(5, 400)}
                 for i in range(20_000)], "vught")
    fetched: list[int] = []
    import geofed.index_sqlite as isq
    real = isq.pruned_rank

    def spy(streams: Mapping[str, Mapping[str, Stream[int]]], fetch: Callable[[list[int]], Iterable[Doc]],
            *a: Any, **kw: Any) -> list[Ranked]:
        return real(streams, lambda ids: fetched.extend(ids) or fetch(ids), *a, **kw)
    isq.pruned_rank = spy
    try:
        hits = ix.search(["kermis"], None, k=10)
    finally:
        isq.pruned_rank = real
    assert len(hits) == 10 and 0 < len(fetched) < 20_000 // 20
    ix.prune = False
    assert [h["score"] for h in ix.search(["kermis"], None, k=10)] == [h["score"] for h in hits]


OLD_LAYOUT = """
CREATE TABLE docs (id TEXT PRIMARY KEY, owner TEXT NOT NULL, data TEXT NOT NULL, length INTEGER NOT NULL,
    lat REAL, lon REAL, cell_lat INTEGER, cell_lon INTEGER, kind TEXT NOT NULL, date TEXT, ends TEXT);
CREATE TABLE postings (term TEXT NOT NULL, doc TEXT NOT NULL, tf INTEGER NOT NULL, PRIMARY KEY (term, doc)) WITHOUT ROWID;
CREATE TABLE terms (term TEXT PRIMARY KEY, df INTEGER NOT NULL, rev TEXT NOT NULL) WITHOUT ROWID;
"""


def test_an_sqlite_index_of_an_older_layout_is_taken_over(tmp_path: Path) -> None:
    """Text ids and postings stored three times (before #64, also from before pruning): its
    documents are indexed again into the new layout, once."""
    import json
    import sqlite3
    docs = list(corpus(3000))
    db = sqlite3.connect(tmp_path / "index.sqlite")
    db.executescript(OLD_LAYOUT)
    db.executemany("INSERT INTO docs VALUES (?,?,?,0,NULL,NULL,NULL,NULL,'page',NULL,NULL)",
                   [(d["id"], "vught", json.dumps(d)) for d in docs])
    db.commit()
    db.close()
    again = sqlite_index(str(tmp_path))
    assert (tmp_path / "index.sqlite.v1").exists() and again.count() == 3000
    fresh = open_index(None, "memory")
    fresh.put_many(docs, "vught")
    for q in (dict(terms=["kermis"]), dict(terms=["markt", "zondag"], k=30), dict(terms=[], kind="event", sort="soonest")):
        same_top(run(fresh, q, prune=False), run(again, q, prune=True))
    again.put({"id": "nieuw", "kind": "news", "date": "2026-12-01", "title": "kermis kermis kermis"}, "vught")
    assert again._db().execute("SELECT n FROM buckets WHERE name = 'n2026-12'").fetchone()[0] >= 1
    assert open_index(str(tmp_path), "sqlite").count() == 3001  # taken over once, not again


DATED: list[dict[str, Any]] = [
    dict(kind="event", sort="soonest"),
    dict(kind="event", sort="soonest", k=1),
    dict(kind="event", sort="soonest", k=300),
    dict(kind="event", sort="newest"),
    dict(kind="event", sort="soonest", past_events=True),
    dict(kind="event", sort="newest", past_events=True, k=40),
    dict(kind="event", sort="soonest", date_from="2027-02-01"),
    dict(kind="event", sort="soonest", today=dt.date(2025, 1, 1)),
    dict(kind="event", sort="soonest", today=dt.date(2029, 1, 1), empty=True),  # every event has ended
    dict(kind="news", sort="newest"),
    dict(kind="news", sort="newest", k=200),
    dict(kind="news", sort="soonest", date_from="2026-06-01"),
    dict(kind="news", sort="newest", near=(51.65, 5.3)),             # ties on date: by score
    dict(kind="event", sort="soonest", bbox=BBox(5.25, 51.62, 5.33, 51.68)),
    dict(kind="event", sort="soonest", circle=(51.65, 5.3, 3.0), area_in=True),
    dict(kind="page", sort="newest", empty=True),                    # pages have no date: nothing
]


@pytest.mark.parametrize("q", DATED)
def test_by_date_finds_what_sorting_everything_finds(ix: Index, q: dict[str, Any]) -> None:
    q = {"terms": [], "k": 10, **q}
    empty = q.pop("empty", False)
    a, b = run(ix, q, prune=False), run(ix, q, prune=True)
    assert [(h["date"], h["score"]) for h in a] == [(h["date"], h["score"]) for h in b]
    assert bool(a) != empty


def test_by_date_stays_right_as_documents_come_and_go(ix: Index) -> None:
    rnd = random.Random(5)
    docs = [d for d in corpus(9000, seed=13) if d.get("kind") in ("news", "event")]
    q: dict[str, Any]
    for step in range(5):
        run(ix, dict(terms=[], kind="event", sort="soonest"), prune=True)  # builds the order (memory)
        for d in rnd.sample(docs, 60 * (step + 1)):
            ix.put({**d, "id": f"d{rnd.randrange(9000)}"}, "vught")  # new ones, and changed kinds and dates
        for _ in range(30):
            ix.delete(f"d{rnd.randrange(9000)}")
        for q in (dict(kind="event", sort="soonest"), dict(kind="news", sort="newest", k=50),
                  dict(kind="event", sort="newest", past_events=True)):
            q = {"terms": [], "k": 10, **q}
            assert [(h["id"], h["score"]) for h in run(ix, q, prune=False)] == \
                   [(h["id"], h["score"]) for h in run(ix, q, prune=True)] or \
                   [(h["date"], h["score"]) for h in run(ix, q, prune=False)] == \
                   [(h["date"], h["score"]) for h in run(ix, q, prune=True)]


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_by_date_reads_only_a_part(backend: str) -> None:
    import geofed.index as index
    ix = open_index(None, backend)
    ix.put_many([{"id": str(i), "title": "agenda", "kind": "event",
                  "date": (TODAY + dt.timedelta(days=i % 400 - 100)).isoformat()} for i in range(20_000)], "vught")
    seen: list[Doc] = []
    real = index.rank

    def counting(docs: Iterable[Doc], *a: Any, **kw: Any) -> list[Ranked]:
        return real(seen.extend(docs) or docs, *a, **kw)
    index.rank = counting
    try:
        hits = ix.search([], None, kind="event", sort="soonest", k=10, today=TODAY)
    finally:
        index.rank = real
    assert [h["date"] for h in hits] == [TODAY.isoformat()] * 10 and len(seen) < 1000


def test_sqlite_keys_follow_the_average_length(tmp_path: Path) -> None:
    ix = sqlite_index(str(tmp_path))
    ix.put({"id": "kort", "title": "kermis"}, "vught")
    first = ix._ref
    assert first is not None
    ix.put_many([{"id": f"lang{i}", "title": "kermis", "body": "markt " * 300} for i in range(10)], "vught")
    assert ix._ref is not None and ix._ref > 10 * first  # computed again: the keys stay tight
    assert sqlite_index(str(tmp_path))._ref == ix._ref  # and remembered
