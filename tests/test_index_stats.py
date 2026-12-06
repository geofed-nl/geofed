"""Search statistics, query expansion, the extent and the spatial grid: right (the same as
checking every document) and not slower with more documents. Each test runs on the index
GEOFED_INDEX selects; checks of the in-memory index's own structures only there."""
import random
from collections import Counter
from pathlib import Path
import time
from typing import Any

from geofed.geo import BBox
from geofed.index import LocalIndex, Stats, open_index
from geofed.index_sqlite import SqliteIndex

Index = LocalIndex | SqliteIndex


def recount(ix: Index, terms: list[str], owners: set[str] | None) -> Stats:
    """The slow way: what stats() used to compute."""
    docs = [d for d in ix.docs.values() if owners is None or d.owner in owners]
    df = {t: sum(1 for d in docs if t in d.tf) for t in set(terms)}
    return Stats(len(docs), sum(d.length for d in docs), df)


def test_counters_stay_right_through_puts_overwrites_and_deletes(tmp_path: Path) -> None:
    ix = open_index(str(tmp_path))
    rnd = random.Random(1)
    words = ["kermis", "markt", "kerst", "vught", "boxtel", "koor", "fiets"]
    for i in range(300):
        owner = rnd.choice(["vught", "boxtel"])
        ix.put({"id": f"d{rnd.randrange(150)}", "title": rnd.choice(words),
                "body": " ".join(rnd.choices(words, k=rnd.randrange(1, 12)))}, owner)
        if i % 7 == 0:
            ix.delete(f"d{rnd.randrange(150)}")
    owner_sets: list[set[str] | None] = [{"vught"}, {"boxtel"}, {"vught", "boxtel"}, {"vught", "elders"}, None, set()]
    for owners in owner_sets:
        assert ix.stats(words + ["nergens"], owners) == recount(ix, words + ["nergens"], owners), owners
        assert ix.count(owners) == recount(ix, [], owners).n_docs
    again = open_index(str(tmp_path))  # read back from disk: the same counters
    assert again.stats(words, None) == ix.stats(words, None)
    if isinstance(ix, LocalIndex):
        assert isinstance(again, LocalIndex)
        assert again.n_docs == ix.n_docs and again.total_len == ix.total_len
    for i in list(ix.docs):
        ix.delete(i)
    assert ix.count() == 0 and ix.stats(words, {"vught"}) == Stats(0, 0, dict.fromkeys(words, 0))


def test_stats_do_not_depend_on_the_number_of_documents() -> None:
    ix = open_index()
    ix.put_many([{"id": str(i), "title": f"woord{i % 5000}", "body": "kermis in vught"} for i in range(50_000)], "vught")
    st = Stats()
    t0 = time.perf_counter()
    for _ in range(100):
        st = ix.stats(["kermis", "woord7", "vught"], {"vught"})
    per_query = (time.perf_counter() - t0) / 100
    assert st.n_docs == 50_000 and st.df == {"kermis": 50_000, "woord7": 10, "vught": 50_000}
    assert per_query < 0.001  # walking 50k documents took ~15 ms


def brute_variants(ix: Index, terms: list[str], per_kind: int = 10) -> dict[str, dict[str, str]]:
    """variants() the slow way: every indexed word, for every term."""
    from geofed.index import _within_edits, derived, sound_key, spelling_score
    vocab = Counter(t for d in ix.docs.values() for t in d.tf if not derived(t))  # word: number of documents
    out: dict[str, dict[str, str]] = {}
    for t in set(terms):
        if len(t) < 4 or t.isdigit():
            continue
        maxd = 2 if len(t) >= 8 else 1
        fuzzy: list[str] = []
        compound: list[str] = []
        for w in vocab:
            if w == t:
                continue
            if len(w) >= len(t) + 3 and (w.startswith(t) or w.endswith(t)):
                compound.append(w)
            elif w[0] == t[0] and (_within_edits(t, w, maxd) or sound_key(w) == sound_key(t)):
                fuzzy.append(w)
        found: dict[str, str] = {}
        ranked = sorted(((spelling_score(t, w, vocab[w]), vocab[w], w) for w in fuzzy), reverse=True)
        found.update({w: "fuzzy" for _, n, w in ranked[:per_kind] if n})
        by_df = sorted(((vocab[w], w) for w in compound), reverse=True)
        found.update({w: "compound" for n, w in by_df[:per_kind] if n})
        if found:
            out[t] = found
    return out


def misspell(rnd: random.Random, w: str) -> str:
    for _ in range(rnd.choice([1, 1, 2])):
        i = rnd.randrange(1, len(w))
        op = rnd.choice("idsx")
        c = rnd.choice("aeiokrstnlg")
        w = (w[:i] + c + w[i:] if op == "i" else w[:i] + w[i + 1:] if op == "d" and len(w) > 4 else
             w[:i - 1] + w[i] + w[i - 1] + w[i + 1:] if op == "x" and i > 1 else w[:i] + c + w[i + 1:])
    return w


def test_query_expansion_finds_exactly_what_comparing_with_every_word_found() -> None:
    rnd = random.Random(7)
    stems = ["zondag", "kerst", "markt", "kermis", "fiets", "molen", "vught", "concert", "boxtel"]
    vocab: set[str] = set()
    for _ in range(3000):  # compounds, misspellings and stray words
        a, b = rnd.choice(stems), rnd.choice(stems)
        vocab |= {a + b, a + "s" + b, misspell(rnd, a), misspell(rnd, a + b),
                  "".join(rnd.choices("abcdefgklmnorstuvz", k=rnd.randrange(4, 14)))}
    ix = open_index()
    words = sorted(vocab)
    ix.put_many([{"id": str(i), "title": w, "body": " ".join(rnd.sample(words, 3))} for i, w in enumerate(words)], "vught")
    for i in range(0, len(words), 5):      # some words disappear again, some new ones arrive
        ix.delete(str(i))
    ix.put({"id": "new", "title": "adventszondag kerstmarktje", "body": ""}, "vught")
    terms = (stems + [misspell(rnd, s) for s in stems for _ in range(3)] +
             [misspell(rnd, a + b) for a in stems for b in stems] + ["adventzondag", "kerstmakrt"])
    assert ix.variants(terms, {"vught"}) == brute_variants(ix, terms)
    assert ix.variants(["adventzondag"], None)["adventzondag"]["adventszondag"] == "fuzzy"
    assert ix.variants(["kerstmakrt"], None)["kerstmakrt"].get("kerstmarkt") == "fuzzy"  # two letters swapped


def test_query_expansion_does_not_depend_on_the_number_of_words() -> None:
    def per_query(n_words: int) -> float:
        rnd = random.Random(3)
        ix = open_index()
        ix.put_many([{"id": str(i), "title": "".join(rnd.choices("abcdefghijklmnoprstuvwz", k=rnd.randrange(5, 14))),
                      "body": "adventszondag kerstmarkt"} for i in range(n_words)], "vught")
        t0 = time.perf_counter()
        for _ in range(5):
            ix.variants(["adventzondag", "zondag", "kermis"], {"vught"})
        return (time.perf_counter() - t0) / 5

    small, large = per_query(5_000), per_query(80_000)
    assert large < 3 * small + 0.002  # 16 times the words; before, also 16 times the time


def brute_extent(ix: Index, owner: str) -> BBox | None:
    pts = [(d.lon, d.lat) for d in ix.docs.values()
           if d.owner == owner and d.has_location and d.lon is not None and d.lat is not None]
    return BBox.of_points(pts) if pts else None


def test_the_extent_stays_right_as_documents_come_go_and_move(tmp_path: Path) -> None:
    ix = open_index(str(tmp_path))
    rnd = random.Random(5)
    for i in range(3000):
        owner = rnd.choice(["vught", "boxtel"])
        doc: dict[str, Any] = {"id": f"d{rnd.randrange(400)}", "title": "kermis"}
        if rnd.random() < 0.8:  # most documents have a position (a few share one)
            doc["location"] = {"lat": round(rnd.uniform(51.6, 51.7), rnd.choice([2, 5])),
                               "lon": round(rnd.uniform(5.2, 5.4), rnd.choice([2, 5]))}
        ix.put(doc, owner)
        if rnd.random() < 0.3:
            ix.delete(f"d{rnd.randrange(400)}")
        if i % 97 == 0:
            for o in ("vught", "boxtel"):
                assert ix.extent(o) == brute_extent(ix, o), i
    assert open_index(str(tmp_path)).extent("vught") == ix.extent("vught")  # read back from disk
    for i in list(ix.docs):
        ix.delete(i)
    assert ix.extent("vught") is None and ix.extent("elders") is None


def test_a_gossip_tick_does_not_walk_all_documents() -> None:
    def per_tick(n: int) -> float:
        ix = open_index()
        ix.put_many([{"id": str(i), "title": "x", "location": {"lat": 51 + i / n, "lon": 5 + i / n}}
                     for i in range(n)], "vught")
        ix.delete("0")
        ix.delete(str(n - 1))  # the corners go: the box shrinks
        box: BBox | None = None
        count = 0
        t0 = time.perf_counter()
        for _ in range(200):
            box, count = ix.extent("vught"), ix.count({"vught"})
        assert box is not None
        assert count == n - 2 and box.min_lat == 51 + 1 / n and box.max_lon == 5 + (n - 2) / n
        return (time.perf_counter() - t0) / 200

    small, large = per_tick(2_000), per_tick(50_000)
    assert large < 3 * small + 0.0002  # 25 times the documents; before, also 25 times the time


def test_a_small_box_only_touches_documents_near_it() -> None:
    from geofed.geo import haversine_km
    rnd = random.Random(11)
    ix = open_index()
    words = ["kermis", "markt", "koor", "fiets", "molen"]
    docs: list[dict[str, Any]] = []
    for i in range(20_000):  # spread over a region of about 15 x 10 km; some without a position
        doc: dict[str, Any] = {"id": str(i), "title": rnd.choice(words), "body": rnd.choice(words)}
        if i % 10:
            doc["location"] = {"lat": rnd.uniform(51.60, 51.70), "lon": rnd.uniform(5.20, 5.40)}
        docs.append(doc)
    ix.put_many(docs, "vught")
    for i in range(0, 20_000, 7):
        ix.delete(str(i))
    small = BBox(5.30, 51.650, 5.31, 51.656)  # about 700 x 650 m
    if isinstance(ix, LocalIndex):
        assert ix.unlocated == {i for i, d in ix.docs.items() if not d.has_location}
        touched = ix._geo_candidates(small)
        assert len(touched) < len(ix.docs) / 50 and touched >= {
            i for i, d in ix.docs.items() if d.has_location and d.lon is not None and d.lat is not None
            and small.contains(d.lon, d.lat)}

    everything = list(ix.docs.items())

    def brute(terms: list[str], bbox: BBox | None, circle: tuple[float, float, float] | None,
              area_in: bool) -> set[str]:
        out: set[str] = set()
        for i, d in everything:
            if terms and not any(t in d.tf for t in terms):
                continue
            lat, lon = d.lat, d.lon
            if lat is None or lon is None:  # not d.has_location
                if area_in:
                    out.add(i)
                continue
            if bbox and not bbox.contains(lon, lat):
                continue
            if circle and haversine_km(circle[0], circle[1], lat, lon) > circle[2]:
                continue
            out.add(i)
        return out

    big = BBox(4.0, 51.0, 6.0, 52.0)
    term_lists: list[list[str]] = [[], ["kermis"], ["kermis", "koor"]]
    shapes: list[tuple[BBox | None, tuple[float, float, float] | None]] = [
        (small, None), (big, None), (None, (51.65, 5.3, 0.5)), (None, (51.65, 5.3, 30))]
    for terms in term_lists:
        for bbox, circle in shapes:
            for area_in in (False, True):
                got = {h["id"] for h in ix.search(terms, None, bbox=bbox, circle=circle, k=100_000,
                                                  area_in=area_in, past_events=True)}
                assert got == brute(terms, bbox, circle, area_in), (terms, bbox, circle, area_in)
