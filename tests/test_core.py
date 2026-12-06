import json
import time
from collections.abc import Collection
from pathlib import Path

from geofed.federation import Peer, Registry
from geofed.geo import BBox, Region, haversine_km
from geofed.index import Stats, open_index, tokenize

REGIONS = Path(__file__).resolve().parent.parent / "regions"


def region(name: str) -> Region:
    return Region(json.loads((REGIONS / f"{name}.geojson").read_text()))


def test_haversine_amsterdam_paris() -> None:
    assert 425 < haversine_km(52.37, 4.90, 48.86, 2.35) < 435


def test_bbox_around_contains_circle() -> None:
    b = BBox.around(52.0, 5.0, 100)
    assert b.contains(5.0, 52.89) and b.contains(6.45, 52.0)


# plain shapes for the geometry tests: a rectangle, and a MultiPolygon that crosses the antimeridian
RECT = Region({"type": "Polygon", "coordinates": [[[-25, -60], [60, -60], [60, 85], [-25, 85], [-25, -60]]]})
ACROSS_180 = Region({"type": "MultiPolygon", "coordinates": [
    [[[60, -60], [180, -60], [180, 85], [60, 85], [60, -60]]],
    [[[-180, -60], [-170, -60], [-170, 85], [-180, 85], [-180, -60]]]]})


def test_region_contains_and_multipolygon() -> None:
    assert ACROSS_180.contains(35.68, 139.69)       # Tokyo
    assert ACROSS_180.contains(-13.8, -172.0)       # Samoa, west of -170
    assert not ACROSS_180.contains(52.37, 4.9)
    assert region("nederland").contains(52.09, 5.12) and not region("nederland").contains(50.85, 4.35)  # Utrecht, Brussel


def test_region_bbox_intersection_inside_large_region() -> None:
    # small bbox entirely inside the region, touching no vertex
    assert RECT.intersects_bbox(BBox(4, 51, 6, 53))
    assert not RECT.intersects_bbox(BBox(-100, 30, -90, 40))
    assert region("noord-brabant").intersects_bbox(BBox(5.2, 51.6, 5.35, 51.69))


def test_region_distance() -> None:
    assert RECT.distance_km(10, 10) == 0
    assert 100 < RECT.distance_km(0, -26) < 120  # ~1° west of the -25 edge


def test_tokenize_strips_accents_and_stopwords() -> None:
    assert tokenize("The Côte d'Ivoire cocoa") == ["cote", "ivoire", "cocoa"]


def _idx():
    idx = open_index()
    idx.put({"id": "a", "title": "cocoa farm", "body": "cocoa in Ghana",
             "location": {"lat": 6.7, "lon": -1.6}}, "gh")
    idx.put({"id": "b", "title": "coffee farm", "body": "coffee", "location": {"lat": 6.2, "lon": -75.6}}, "am")
    idx.put({"id": "c", "title": "cocoa guide", "body": "regulation"}, "am")
    return idx


def test_search_text_geo_and_owner_filters() -> None:
    idx = _idx()
    assert {h["id"] for h in idx.search(["cocoa"], None)} == {"a", "c"}
    assert [h["id"] for h in idx.search(["cocoa"], None, bbox=BBox(-20, 0, 10, 20))] == ["a"]
    assert [h["id"] for h in idx.search(["cocoa"], None, owners={"am"})] == ["c"]
    assert [h["id"] for h in idx.search([], None, circle=(6.0, -75.0, 200))] == ["b"]


def test_global_stats_change_scores() -> None:
    idx = _idx()
    local = idx.search(["cocoa"], None)[0]["score"]
    # pretend the federation has many more docs containing 'cocoa' → lower idf
    glob = Stats(1000, 5000, {"cocoa": 900})
    assert idx.search(["cocoa"], glob)[0]["score"] < local


def test_persistence_roundtrip(tmp_path: Path) -> None:
    idx = open_index(str(tmp_path))
    idx.put({"id": "x", "title": "forest"}, "n1")
    idx.put({"id": "y", "title": "river"}, "n1")
    idx.delete("y")
    again = open_index(str(tmp_path))
    assert set(again.docs) == {"x"} and again.docs["x"].owner == "n1"


def test_registry_failure_detection() -> None:
    me = Peer("vught", "http://v", region("vught"))
    reg = Registry(me, fail_after=0.2)
    reg.merge([Peer("s-hertogenbosch", "http://b", region("s-hertogenbosch"), heartbeat=1).to_dict(),
               Peer("noord-brabant", "http://nb", region("noord-brabant"), heartbeat=1,
                    children=["vught", "s-hertogenbosch"]).to_dict()])
    assert [p.id for p in reg.leaves()] == ["s-hertogenbosch", "vught"]   # the province is no crawl node
    assert reg.peers["noord-brabant"].role == "aggregator"
    time.sleep(0.25)
    assert [p.id for p in reg.alive()] == ["vught"]


def test_query_expansion_typos_and_compounds() -> None:
    from geofed.node import expand_query
    idx = open_index()
    idx.put({"id": "advent", "title": "2e adventszondag viering", "body": "kerk Helvoirt"}, "vught")
    idx.put({"id": "advent3", "title": "3e adventszondag", "body": "viering"}, "vught")
    idx.put({"id": "zondag", "title": "Zondag markt", "body": "markt op zondag"}, "vught")
    idx.put({"id": "other", "title": "Voetbal", "body": "uitslagen"}, "vught")

    def run(q: str) -> tuple[list[str], dict[str, list[str]]]:
        terms = tokenize(q)
        variants = idx.variants(terms, None)
        stats = idx.stats(terms + [v for vs in variants.values() for v in vs], None)
        groups, expanded, spelling = expand_query(terms, variants, stats)
        assert set(spelling) <= set(expanded)
        return [h["id"] for h in idx.search(terms, stats, groups=groups)], expanded

    # typo / spelling variant: the word itself occurs nowhere
    ids, expanded = run("adventzondag")
    assert set(ids) == {"advent", "advent3"} and expanded == {"adventzondag": ["adventszondag"]}
    # part of a compound word: exact match first, compound after it
    ids, expanded = run("zondag")
    assert ids[0] == "zondag" and set(ids[1:]) == {"advent", "advent3"} and expanded == {"zondag": ["adventszondag"]}
    ids, _ = run("advent")
    assert set(ids) == {"advent", "advent3"}
    # an existing word is never "corrected" to a different one
    idx.put({"id": "markten", "title": "Markten", "body": "markten"}, "vught")
    _, expanded = run("markt")
    assert expanded == {}  # "markten" is 1 edit away, but "markt" exists, and it is no compound (+2 letters)


def test_a_typo_that_is_on_a_page_too_is_corrected_and_a_word_seen_once_is_never_offered() -> None:
    from geofed.node import FUZZY_RATIO, corrects, expand_query
    idx = open_index()
    for i in range(12):  # the common spelling
        idx.put({"id": f"m{i}", "title": "Kerstmarkt", "body": f"kerstmarkt nummer {i}"}, "vught")
    idx.put({"id": "typo", "title": "Kerstmrakt", "body": "de kerstmrakt op het plein"}, "vught")  # once
    idx.put({"id": "stray", "title": "Kermsis", "body": "kermsis"}, "vught")                        # once
    idx.put({"id": "kermis", "title": "Kermis", "body": "kermis in Vught"}, "vught")                # once too

    def run(q: str) -> tuple[set[str], dict[str, list[str]]]:
        terms = tokenize(q)
        variants = idx.variants(terms, None)
        stats = idx.stats(terms + [v for vs in variants.values() for v in vs], None)
        groups, _, spelling = expand_query(terms, variants, stats)
        return {h["id"] for h in idx.search(terms, stats, groups=groups, k=50)}, spelling

    # the typo is on one page: still corrected, the common spelling is 12 times more common
    ids, spelling = run("kerstmrakt")
    assert spelling == {"kerstmrakt": ["kerstmarkt"]} and ids == {"typo"} | {f"m{i}" for i in range(12)}
    # the common spelling is not "corrected" to the typo
    assert run("kerstmarkt") == ({f"m{i}" for i in range(12)}, {})
    # words seen once are never offered: "kermis" and "kermsis" stay what they are, found as typed
    assert run("kermis") == ({"kermis"}, {})
    assert run("kermsis") == ({"stray"}, {})
    assert run("kermiss")[1] == {}
    # the rule itself
    assert corrects(0, 2) and not corrects(0, 1) and not corrects(3, 3 * FUZZY_RATIO - 1)
    assert corrects(3, 3 * FUZZY_RATIO) and corrects(0, 1, min_df=1) and corrects(3, 3, min_df=1, ratio=1)


def test_spelling_swaps_dutch_confusions_and_names_in_the_region() -> None:
    from geofed.index import edit_cost
    from geofed.node import expand_query
    idx = open_index()
    n = 0

    def put(word: str, times: int) -> None:
        nonlocal n
        for _ in range(times):
            n += 1
            idx.put({"id": f"d{n}", "title": word.capitalize(), "body": word}, "vught")

    put("advent", 3); put("kerstmarkt", 3); put("kerstmarka", 3); put("helvoirt", 3); put("helvert", 6)
    put("vught", 5); put("wijk", 3); put("bank", 4); put("band", 30)

    def spelling(q: str, known: Collection[str] = ()) -> dict[str, list[str]]:
        terms = tokenize(q)
        variants = idx.variants(terms, None)
        stats = idx.stats(terms + [v for vs in variants.values() for v in vs], None)
        return expand_query(terms, variants, stats, known=known)[2]

    assert spelling("advnet") == {"advnet": ["advent"]}          # two letters swapped: one edit
    assert spelling("kerstmarkd")["kerstmarkd"][0] == "kerstmarkt"  # d/t at the end: cheaper than a/d
    assert spelling("vugt") == {"vugt": ["vught"]}
    assert spelling("weik") == {"weik": ["wijk"]}                # ij/ei: sounds the same, two letters apart
    # Helvoirt is a place in the region: preferred over a more common word just as far away
    assert spelling("helvort")["helvort"][0] == "helvert"
    assert spelling("helvort", known={"helvoirt"})["helvort"][0] == "helvoirt"
    # a correct word with a decent df is never replaced
    assert spelling("bank") == {} and spelling("kerstmarkt") == {} and spelling("advent") == {}
    # what a mistake costs
    assert edit_cost("advnet", "advent") == 1 and edit_cost("weik", "wijk") == 0.5
    assert edit_cost("kerstmarkr", "kerstmarkt") == 0.75   # r is next to t on the keyboard
    assert edit_cost("kerstmarkp", "kerstmarkt") == 1
    assert edit_cost("straat", "strat") == 0.5 and edit_cost("school", "sool") == 0.5
    assert edit_cost("kaas", "kaas") == 0 and edit_cost("ab", "abcd") == 2


def test_stems_and_compounds() -> None:
    from geofed.index import split_compound, stem
    from geofed.node import expand_query, form_candidates, word_forms
    pairs = [("markt", "markten"), ("fiets", "fietsen"), ("wandeling", "wandelingen"), ("huis", "huizen"),
             ("brief", "brieven"), ("zwem", "zwemmen"), ("dag", "dagen"), ("kerstmarkt", "kerstmarkten")]
    assert all(stem(a) == stem(b) for a, b in pairs)
    known = {"advent", "zondag", "kerst", "markt", "boek", "kast", "kraam"}.__contains__
    assert split_compound("kerstmarkt", known) == ["kerst", "markt"]
    assert split_compound("adventszondag", known) == ["advent", "zondag"]   # the linking s
    assert split_compound("boekenkast", known) == ["boek", "kast"]          # the linking en
    assert split_compound("kerstmarktkraam", known) == ["kerst", "markt", "kraam"]
    assert split_compound("kerstmis", known) is None and split_compound("markten", known) is None

    idx = open_index()
    idx.put_many([{"id": i, "title": t, "body": b} for i, t, b in [
        ("m1", "Markt op zaterdag", "markt"), ("m2", "De markt", "markt op het plein"),
        ("mn", "Markten in Brabant", "markten"), ("km", "Kerstmarkt Vught", "kerstmarkt"),
        ("k1", "Kerst", "kerst in de kerk"), ("k2", "Kerstconcert", "kerst"),
        ("km2", "Kerst markt", "kerst markt"),
        ("f1", "Fiets", "fiets"), ("f2", "Fietsen", "fietsen"), ("kr", "Kraam", "kraam"), ("kr2", "Kraam", "kraam"),
        ("kmk", "Kerstmarktkraam", "kerstmarktkraam")]], "vught")

    def search(q: str) -> list[str]:
        terms = tokenize(q)
        variants = idx.variants(terms, None)
        stats = idx.stats(terms + [v for vs in variants.values() for v in vs] + sorted(form_candidates(terms)), None)
        groups, _, _ = expand_query(terms, variants, stats, forms=word_forms(terms, lambda w: stats.df.get(w, 0)))
        return [h["id"] for h in idx.search(terms, stats, groups=groups, k=50)]

    ids = search("markt")   # exact first, then the plural, then inside compounds
    assert set(ids[:3]) == {"m1", "m2", "km2"} and {"mn", "km", "kmk"} <= set(ids[3:])
    ids = search("markten")
    assert ids[0] == "mn" and {"m1", "m2", "km2"} <= set(ids)
    assert search("fietsen")[0] == "f2" and set(search("fietsen")) == {"f1", "f2"}
    assert search("fiets")[0] == "f1" and set(search("fiets")) == {"f1", "f2"}
    ids = search("kerst markt")   # both words first, the compound after them
    assert ids[0] == "km2" and "km" in ids and ids.index("km") < ids.index("k1")
    ids = search("kerstmarkt")    # the compound first, then the two words apart
    assert ids[0] == "km" and "km2" in ids
    assert "kmk" in search("kraam")   # the last part of a three-part compound


def test_hierarchy_leaves_and_cycles() -> None:
    reg = Registry(Peer("nederland", "http://nl", region("nederland"), children=["noord-brabant"]))
    reg.merge([Peer("noord-brabant", "http://nb", region("noord-brabant"), heartbeat=1,
                    children=["vught", "s-hertogenbosch", "nederland"]).to_dict(),   # a cycle back up
               Peer("vught", "http://v", region("vught"), heartbeat=1).to_dict()])
    assert reg.leaves_under(reg.me) == ["vught"]      # 's-Hertogenbosch not known yet; the cycle is ignored
    assert [p.id for p in reg.leaves()] == ["vught"]


def test_the_crawl_node_role_and_its_old_name() -> None:
    from geofed.federation import Peer, Registry, role_of
    assert role_of("crawl") == role_of("gemeente") == role_of("") == role_of(None) == "crawl"
    assert role_of("", has_children=True) == role_of("aggregator") == "aggregator"
    # a peer on an older version still says "gemeente": it is a crawl node all the same
    reg = Registry(Peer("nb", "http://nb", region("noord-brabant"), children=["vught"]))
    old = Peer("vught", "http://vught", region("vught")).to_dict()
    old["role"], old["heartbeat"] = "gemeente", 1
    reg.merge([old])
    assert reg.peers["vught"].role == "crawl" and reg.peers["vught"].is_leaf
