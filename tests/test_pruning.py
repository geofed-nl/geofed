"""Top-k pruning (pruned_rank): the same hits and scores as scoring every candidate."""
import datetime as dt
import random

import pytest

from geofed.geo import BBox
from geofed.index import (FRESH_BOOST, PRUNE_MIN, Stream, bucket_bound, bucket_of, freshness, impact,
                          open_index, K1, B)
from geofed.node import expand_query

TODAY = dt.date(2026, 12, 5)
WORDS = ["kermis", "markt", "kerstmarkt", "adventszondag", "zondag", "koor", "fiets", "molen", "vught",
         "concert"] + [f"woord{i}" for i in range(40)]


def corpus(n, seed=7):
    rnd = random.Random(seed)
    for i in range(n):
        doc = {"id": f"d{i}", "title": " ".join(rnd.choices(WORDS[:10], k=rnd.randrange(1, 4))),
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
def ix(request):
    ix = open_index(None, request.param)
    ix.put_many(list(corpus(6000)), "vught")
    return ix


def run(ix, q, prune):
    q = dict(q)
    expand = q.pop("expand", False)
    stats, groups = None, None
    if expand:
        variants = ix.variants(q["terms"], None)
        stats = ix.stats(q["terms"] + [v for vs in variants.values() for v in vs], None)
        groups, _, _ = expand_query(q["terms"], variants, stats)
    ix.prune = prune
    try:
        return ix.search(q.pop("terms"), stats, groups=groups, **{"today": TODAY, **q})
    finally:
        ix.prune = True


def same_top(a, b):
    """The same scores in the same order; the same documents, except where scores tie at the end."""
    assert [h["score"] for h in a] == [h["score"] for h in b]
    if a:
        last = a[-1]["score"]
        assert {h["id"] for h in a if h["score"] != last} == {h["id"] for h in b if h["score"] != last}
    assert a == b or all(x["score"] == y["score"] for x, y in zip(a, b))


QUERIES = [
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
def test_pruning_finds_what_scoring_everything_finds(ix, q):
    q = {"k": 10, **q}
    a, b = run(ix, q, prune=False), run(ix, q, prune=True)
    assert a, "the query should find something"
    same_top(a, b)
    if q.get("explain"):
        assert all("_m" in h for h in b) and [h["_m"] for h in a] == [h["_m"] for h in b]


def test_pruning_with_the_federations_statistics(ix):
    """A gemeente scores with statistics from elsewhere: larger documents on average, other df."""
    stats = ix.stats(["kermis", "markt"], None)
    stats.n_docs, stats.total_len = stats.n_docs * 40, stats.total_len * 400  # avgdl ×10
    stats.df["kermis"] = 3
    for k in (1, 10, 50):
        a = (ix.__setattr__("prune", False), ix.search(["kermis", "markt"], stats, k=k, today=TODAY))[1]
        b = (ix.__setattr__("prune", True), ix.search(["kermis", "markt"], stats, k=k, today=TODAY))[1]
        same_top(a, b)


def test_pruning_stays_right_as_documents_come_and_go(ix):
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


def test_pruning_scores_only_a_part():
    """A word in nearly every document: the first batches settle the top 10."""
    ix = open_index(None, "memory")
    rnd = random.Random(1)
    ix.put_many([{"id": str(i), "title": "kermis " * rnd.randrange(1, 6), "body": "en " * rnd.randrange(5, 400)}
                 for i in range(30_000)], "vught")
    scored = []
    import geofed.index as index
    real = index.rank
    index.rank = lambda docs, *a, **kw: real(scored.extend(docs) or docs, *a, **kw)
    try:
        hits = ix.search(["kermis"], None, k=10)
    finally:
        index.rank = real
    assert len(hits) == 10 and len(scored) < 30_000 // 20


def test_the_bounds_hold():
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


def test_sqlite_pruning_reads_only_a_part(tmp_path):
    ix = open_index(str(tmp_path), "sqlite")
    rnd = random.Random(1)
    ix.put_many([{"id": str(i), "title": "kermis " * rnd.randrange(1, 6), "body": "markt " * rnd.randrange(5, 400)}
                 for i in range(20_000)], "vught")
    fetched = []
    import geofed.index_sqlite as isq
    real = isq.pruned_rank

    def spy(streams, fetch, *a, **kw):
        return real(streams, lambda ids: fetched.extend(ids) or fetch(ids), *a, **kw)
    isq.pruned_rank = spy
    try:
        hits = ix.search(["kermis"], None, k=10)
    finally:
        isq.pruned_rank = real
    assert len(hits) == 10 and 0 < len(fetched) < 20_000 // 20
    ix.prune = False
    assert [h["score"] for h in ix.search(["kermis"], None, k=10)] == [h["score"] for h in hits]


def test_an_sqlite_index_from_before_pruning_gets_its_keys(tmp_path):
    ix = open_index(str(tmp_path), "sqlite")
    ix.put_many(list(corpus(3000)), "vught")
    want = (ix.__setattr__("prune", False), ix.search(["kermis"], None, k=10, today=TODAY))[1]
    db = ix._db()  # as it was made before: no buckets, no keys
    db.executescript("DROP INDEX postings_impact; ALTER TABLE postings DROP COLUMN impact; "
                     "ALTER TABLE postings DROP COLUMN bucket; ALTER TABLE docs DROP COLUMN bucket; "
                     "DROP TABLE buckets; DROP TABLE meta;")
    db.close()
    again = open_index(str(tmp_path), "sqlite")
    assert again._ref and again._db().execute("SELECT COUNT(*) FROM postings WHERE impact = 0").fetchone()[0] == 0
    same_top(want, again.search(["kermis"], None, k=10, today=TODAY))
    again.put({"id": "nieuw", "kind": "news", "date": "2026-12-01", "title": "kermis kermis kermis"}, "vught")
    assert again._db().execute("SELECT n FROM buckets WHERE bucket = 'n2026-12'").fetchone()[0] >= 1


def test_sqlite_keys_follow_the_average_length(tmp_path):
    ix = open_index(str(tmp_path), "sqlite")
    ix.put({"id": "kort", "title": "kermis"}, "vught")
    first = ix._ref
    ix.put_many([{"id": f"lang{i}", "title": "kermis", "body": "markt " * 300} for i in range(10)], "vught")
    assert ix._ref > 10 * first  # computed again: the keys stay tight
    assert open_index(str(tmp_path), "sqlite")._ref == ix._ref  # and remembered
