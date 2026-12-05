"""The in-memory index and the SQLite index give the same results, and a node can switch
between them without losing its documents."""
import datetime as dt
import random

import pytest

from geofed.geo import BBox
from geofed.index import LocalIndex, open_index
from geofed.index_sqlite import SqliteIndex
from geofed.node import expand_query

TODAY = dt.date(2026, 12, 5)
WORDS = ["kermis", "markt", "kerstmarkt", "adventszondag", "zondag", "koor", "fiets", "molen", "vught", "concert"]


def corpus(n=1500, seed=4):
    rnd = random.Random(seed)
    out = []
    for i in range(n):
        doc = {"id": f"d{i}", "title": " ".join(rnd.choices(WORDS, k=rnd.randrange(1, 4))),
               "body": " ".join(rnd.choices(WORDS, k=rnd.randrange(0, 30))),
               "url": f"https://v.example/{i}", "tags": rnd.choice([[], ["geo:pin"]])}
        r = rnd.random()
        if r < 0.3:
            doc["kind"] = "event"
            doc["date"] = (TODAY + dt.timedelta(days=rnd.randrange(-60, 120))).isoformat()
            if rnd.random() < 0.3:
                doc["ends"] = (dt.date.fromisoformat(doc["date"]) + dt.timedelta(days=3)).isoformat()
        elif r < 0.5:
            doc["kind"] = "news"
            doc["date"] = (TODAY - dt.timedelta(days=rnd.randrange(0, 400))).isoformat()
        if rnd.random() < 0.8:
            doc["location"] = {"lat": round(rnd.uniform(51.60, 51.70), 5), "lon": round(rnd.uniform(5.20, 5.40), 5)}
        out.append((doc, rnd.choice(["vught", "vught", "boxtel"])))
    return out


@pytest.fixture(scope="module")
def both():
    mem, sql = LocalIndex(), SqliteIndex()
    rnd = random.Random(9)
    for ix in (mem, sql):
        for doc, owner in corpus():
            ix.put(doc, owner)
        for i in random.Random(1).sample(range(1500), 200):  # some go
            ix.delete(f"d{i}")
        ix.put({"id": "d3", "title": "kermis verplaatst", "location": {"lat": 51.65, "lon": 5.3}}, "vught")  # one moves
    return mem, sql


def same(a: list[dict], b: list[dict]):
    key = lambda h: (-h["score"], h["id"])
    assert sorted(a, key=key) == sorted(b, key=key)


def test_statistics_counts_extent_and_variants_are_the_same(both):
    mem, sql = both
    for owners in (None, {"vught"}, {"boxtel"}, {"vught", "boxtel"}):
        assert mem.stats(WORDS + ["nergens"], owners) == sql.stats(WORDS + ["nergens"], owners)
        assert mem.count(owners) == sql.count(owners)
        assert mem.variants(["adventzondag", "zondag", "markt", "kermsi", "concrt"], owners) == \
               sql.variants(["adventzondag", "zondag", "markt", "kermsi", "concrt"], owners)
    assert mem.extent("vught") == sql.extent("vught") and sql.extent("elders") is None
    assert set(mem.docs) == set(sql.docs) and mem.docs["d3"].data == sql.docs["d3"].data
    assert mem.docs["d3"].tf == sql.docs["d3"].tf and "d0" in sql.docs


@pytest.mark.parametrize("q", [
    dict(terms=["kermis"]),
    dict(terms=["markt", "zondag"], owners={"vught"}),
    dict(terms=["adventzondag"], expand=True),
    dict(terms=["zondag"], expand=True, explain=True),
    dict(terms=["concert"], bbox=BBox(5.25, 51.62, 5.33, 51.68)),
    dict(terms=["concert"], bbox=BBox(5.25, 51.62, 5.33, 51.68), area_in=True),
    dict(terms=["koor"], circle=(51.65, 5.3, 2.0)),
    dict(terms=["fiets"], near=(51.65, 5.3), half_life_km=2),
    dict(terms=[], circle=(51.65, 5.3, 1.0)),
    dict(terms=[], kind="event", sort="soonest"),
    dict(terms=["markt"], kind="news", sort="newest"),
    dict(terms=["kermis"], kind="event", past_events=True, date_from="2026-11-01"),
    dict(terms=["molen"], kind="page"),
    dict(terms=[]),
])
def test_searches_give_the_same_hits_and_scores(both, q):
    mem, sql = both
    q = dict(q)
    expand, explain = q.pop("expand", False), q.pop("explain", False)
    for ix in (mem, sql):
        stats, groups = None, None
        if expand:
            variants = ix.variants(q["terms"], None)
            stats = ix.stats(q["terms"] + [v for vs in variants.values() for v in vs], None)
            groups, _, _ = expand_query(q["terms"], variants, stats)
        q.setdefault("_runs", []).append(ix.search(q["terms"], stats, groups=groups, k=5000, today=TODAY,
                                                   explain=explain, **{k: v for k, v in q.items() if k not in ("terms", "_runs")}))
    a, b = q["_runs"]
    assert a, "the query should find something"
    same(a, b)
    if explain:
        assert all("_m" in h for h in b)


def test_switching_backends_keeps_the_documents(tmp_path):
    mem = open_index(str(tmp_path), "memory")
    for doc, owner in corpus(200):
        mem.put(doc, owner)
    mem.delete("d7")
    mem._log.close()
    sql = open_index(str(tmp_path), "sqlite")                  # takes the log over once
    assert (tmp_path / "docs.jsonl.imported").exists() and not (tmp_path / "docs.jsonl").exists()
    assert set(sql.docs) == set(mem.docs) and sql.stats(WORDS, None) == mem.stats(WORDS, None)
    sql.put({"id": "new", "title": "nieuw concert"}, "vught")
    assert set(open_index(str(tmp_path), "sqlite").docs) == set(mem.docs) | {"new"}  # it stays
    sql._db().close()
    back = open_index(str(tmp_path), "memory")                 # and back
    assert set(back.docs) == set(mem.docs) | {"new"} and (tmp_path / "index.sqlite.imported").exists()
    with pytest.raises(ValueError):
        open_index(None, "elastic")


def test_an_sqlite_index_from_before_sound_keys_is_filed_under_them(tmp_path):
    from geofed.index_sqlite import SqliteIndex
    ix = SqliteIndex(str(tmp_path))
    ix.put_many([{"id": f"w{i}", "title": "Kachel", "body": "kachel"} for i in range(3)], "vught")
    db = ix._db()
    db.execute("DELETE FROM deletes WHERE key LIKE '~%'")
    db.execute("DELETE FROM meta WHERE key = 'sounds'")
    assert ix.variants(["kagel"], None) == {}   # no deletion in common with "kachel": only its sound finds it
    db.close()
    assert SqliteIndex(str(tmp_path)).variants(["kagel"], None) == {"kagel": {"kachel": "fuzzy"}}


def test_an_sqlite_index_from_before_word_forms_is_indexed_again(tmp_path):
    from geofed.index_sqlite import SqliteIndex
    ix = SqliteIndex(str(tmp_path))
    ix.put_many([{"id": "m", "title": "Markten", "body": "markten"}], "vught")
    assert ix.stats(["=markt"], None).df == {"=markt": 1}
    db = ix._db()  # as an index of before: no stems, no flag
    db.execute("DELETE FROM postings WHERE term IN (SELECT id FROM terms WHERE term LIKE '=%' OR term LIKE '+%')")
    db.execute("DELETE FROM terms WHERE term LIKE '=%' OR term LIKE '+%'")
    db.execute("DELETE FROM meta WHERE key = 'word_forms'")
    db.close()
    again = SqliteIndex(str(tmp_path))
    assert again.stats(["=markt", "markten"], None).df == {"=markt": 1, "markten": 1}
    assert set(again.docs) == {"m"}
