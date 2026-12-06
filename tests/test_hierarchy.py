"""Crawl nodes hold the documents; aggregator nodes ask the regions below them, live."""
import asyncio
import json
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from geofed.latency import Latency
from geofed.node import Config, Node, create_app

ROOT = Path(__file__).resolve().parent.parent
TREE = {  # id: (region file, children)
    "nederland": ("nederland", "noord-brabant"),
    "noord-brabant": ("noord-brabant", "vught,s-hertogenbosch"),
    "vught": ("vught", ""),
    "s-hertogenbosch": ("s-hertogenbosch", ""),
}


class Router(httpx.AsyncBaseTransport):
    """Sends http://<node id>/… to that node's app, in-process."""

    def __init__(self, apps: dict[str, FastAPI]) -> None:
        self.transports = {nid: httpx.ASGITransport(app=app) for nid, app in apps.items()}
        self.down: set[str] = set()
        self.delay: dict[str, float] = {}   # node id: seconds before it answers
        self.asked: list[tuple[str, str]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.asked.append((request.url.host, request.url.path))
        if request.url.host in self.down or request.url.host not in self.transports:
            raise httpx.ConnectError("down", request=request)
        if self.delay.get(request.url.host):
            await asyncio.sleep(self.delay[request.url.host])
        return await self.transports[request.url.host].handle_async_request(request)


def federation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cache: bool = True
               ) -> tuple[dict[str, Node], Router, Callable[[str], httpx.AsyncClient]]:
    apps: dict[str, FastAPI] = {}
    for nid, (region, children) in TREE.items():
        for k, v in {"GEOFED_RESULT_CACHE": "256" if cache else "0", "GEOFED_NODE_ID": nid, "GEOFED_URL": f"http://{nid}", "GEOFED_CHILDREN": children,
                     "GEOFED_REGION": str(ROOT / "regions" / f"{region}.geojson"),
                     "GEOFED_DATA_DIR": str(tmp_path / nid)}.items():
            monkeypatch.setenv(k, v)
        apps[nid] = create_app(Config())
    router = Router(apps)
    nodes: dict[str, Node] = {nid: app.state.node for nid, app in apps.items()}
    for n in nodes.values():
        n.http = httpx.AsyncClient(transport=router)
        for other in nodes.values():  # what gossip would do
            n.registry.merge([{**other.registry.me.to_dict(), "heartbeat": 1}])
    client: Callable[[str], httpx.AsyncClient] = lambda nid: httpx.AsyncClient(transport=router, base_url=f"http://{nid}")
    return nodes, router, client


DOCS = [
    {"title": "Kerstmarkt Vught", "body": "kerstmarkt op het Marktveld", "location": {"lat": 51.655, "lon": 5.29}},
    {"title": "Kerstmarkt Den Bosch", "body": "kerstmarkt op de Parade", "location": {"lat": 51.688, "lon": 5.304}},
    {"title": "Kerstmarkt Eindhoven", "body": "kerstmarkt", "location": {"lat": 51.44, "lon": 5.47}},
]


def test_only_crawl_nodes_store_and_aggregators_fan_out(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    nodes, router, client = federation(monkeypatch, tmp_path)

    async def go():
        # aggregators take no documents: a province cannot index on behalf of its crawl nodes
        for agg in ("nederland", "noord-brabant"):
            async with client(agg) as c:
                assert (await c.post("/documents/bulk", json=DOCS)).status_code == 403
        # a crawl node keeps only what lies in its own region, and passes nothing on
        async with client("vught") as c:
            r = (await c.post("/documents/bulk", json=DOCS)).json()
        assert r["stored"] == {"vught": 1}
        assert sorted(r["rejected"].values()) == ["belongs to s-hertogenbosch", "outside every crawl node"]
        async with client("s-hertogenbosch") as c:
            assert (await c.post("/documents", json=DOCS[1])).json()["stored"] == {"s-hertogenbosch": 1}
        assert nodes["nederland"].index.count() == nodes["noord-brabant"].index.count() == 0
        assert nodes["s-hertogenbosch"].index.count() == 1

        found: dict[str, tuple[set[str], set[str]]] = {}
        for nid in TREE:
            async with client(nid) as c:
                res = (await c.get("/search", params={"q": "kerstmarkt"})).json()
            found[nid] = ({h["title"] for h in res["hits"]}, set(res["nodes"]))
        both = {"Kerstmarkt Vught", "Kerstmarkt Den Bosch"}
        assert found["nederland"] == (both, {"vught", "s-hertogenbosch"})   # via Noord-Brabant
        assert found["noord-brabant"] == (both, {"vught", "s-hertogenbosch"})
        assert found["vught"] == ({"Kerstmarkt Vught"}, {"vught"})          # never asks higher levels
        assert found["s-hertogenbosch"] == ({"Kerstmarkt Den Bosch"}, {"s-hertogenbosch"})

        # a new document is found by the next search (no answer from before it, from a cache)
        async with client("vught") as c:
            await c.post("/documents", json={"title": "Kerstconcert", "body": "kerstmarkt en concert",
                                             "location": {"lat": 51.65, "lon": 5.3}})
        async with client("nederland") as c:
            res = (await c.get("/search", params={"q": "kerstmarkt"})).json()
        assert len(res["hits"]) == 3

        # a crawl node that does not answer makes the result partial, the rest still comes back
        router.down.add("s-hertogenbosch")
        async with client("noord-brabant") as c:
            res = (await c.get("/search", params={"q": "kerstmarkt"})).json()
        assert res["partial"] and res["nodes"]["s-hertogenbosch"]["status"].startswith("error")
        assert "Kerstmarkt Den Bosch" not in {h["title"] for h in res["hits"]} and len(res["hits"]) == 2

    asyncio.run(go())


def test_status_page_and_managing_children(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    nodes, router, client = federation(monkeypatch, tmp_path)

    def flat(tree: dict[str, Any], depth: int = 0) -> Iterator[tuple[int, dict[str, Any]]]:
        yield depth, tree
        for c in tree.get("children", []):
            yield from flat(c, depth + 1)

    async def go():
        async with client("noord-brabant") as nb, client("nederland") as nl, client("vught") as v:
            # a crawl node that never ran (no address) and one with an address that does not answer
            assert (await nb.post("/children", json={"id": "tilburg"})).status_code == 200
            assert (await nb.post("/children", json={"id": "breda", "name": "Gemeente Breda",
                                                     "url": "http://breda"})).status_code == 200
            router.down.add("s-hertogenbosch")
            tree = (await nl.get("/federation/status")).json()
            rows = {t["id"]: (d, t["status"]) for d, t in flat(tree)}
            assert rows == {"nederland": (0, "up"), "noord-brabant": (1, "up"), "vught": (2, "up"),
                            "s-hertogenbosch": (2, "down"), "tilburg": (2, "unknown"), "breda": (2, "down")}
            names = {t["id"]: t["name"] for _, t in flat(tree)}
            assert names["tilburg"] == "Tilburg" and names["vught"] == "Gemeente Vught"

            # searches still work, and say which crawl nodes were missing
            res = (await nl.get("/search", params={"q": "kerstmarkt"})).json()
            assert res["partial"] and res["nodes"]["vught"]["status"] == "ok"
            assert res["nodes"]["tilburg"]["status"] == "unknown"

            # the list is saved, refuses loops and bad ids, and only aggregators have one
            saved = json.loads((tmp_path / "noord-brabant" / "children.json").read_text())
            assert [c["id"] for c in saved["children"]] == ["vught", "s-hertogenbosch", "tilburg", "breda"]
            assert (await nb.post("/children", json={"id": "nederland"})).status_code == 400
            assert (await nb.post("/children", json={"id": "Den Bosch!"})).status_code == 400
            assert (await v.get("/children")).status_code == 400
            assert (await nb.delete("/children/tilburg")).status_code == 200
            assert (await nb.delete("/children/tilburg")).status_code == 404
            assert nodes["noord-brabant"].registry.me.children == ["vught", "s-hertogenbosch", "breda"]

    asyncio.run(go())


def test_a_node_manages_and_crawls_only_its_own_sites(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    nodes, _, client = federation(monkeypatch, tmp_path)

    async def go():
        site = {"url": "www.zinindenbosch.example", "crawl": False}
        async with client("noord-brabant") as nb, client("vught") as v, client("s-hertogenbosch") as b:
            # the province can neither add, list nor crawl a crawl node's sites…
            r = await nb.post("/regions/s-hertogenbosch/sites", json=site)
            assert r.status_code == 403 and "own node" in r.json()["detail"]
            assert (await nb.get("/regions/s-hertogenbosch/sites")).status_code == 403
            assert (await nb.post("/regions/noord-brabant/sites", json=site)).status_code == 403
            # …and neither can another crawl node
            assert (await v.post("/regions/s-hertogenbosch/sites", json=site)).status_code == 403
            # the crawl node itself can
            r = await b.post("/regions/s-hertogenbosch/sites", json=site)
            assert r.status_code == 200, r.text
            sid = r.json()["id"]
            assert (await v.post(f"/regions/s-hertogenbosch/sites/{sid}/crawl")).status_code == 403
        assert nodes["noord-brabant"].sites.sites == {} and len(nodes["s-hertogenbosch"].sites.sites) == 1

    asyncio.run(go())


def test_gossip_carries_digests_whose_size_does_not_depend_on_the_outline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A detailed outline (here 50 000 corners) is not sent around every second: its version is."""
    import math
    from geofed.federation import Peer, Registry
    from geofed.geo import Region
    ring = [[5.3 + 0.05 * math.cos(2 * math.pi * i / 50_000), 51.65 + 0.03 * math.sin(2 * math.pi * i / 50_000)]
            for i in range(50_000)]
    big = Region({"type": "Feature", "properties": {"name": "Gemeente Groot"},
                  "geometry": {"type": "Polygon", "coordinates": [ring + [ring[0]]]}})
    small = Region.from_bbox(big.bbox)
    sizes = [len(json.dumps(Registry(Peer("x", "http://x", r)).snapshot())) for r in (big, small)]
    assert abs(sizes[0] - sizes[1]) < 40 and sizes[0] < 600   # only the name differs
    entry = Registry(Peer("x", "http://x", big)).snapshot()[0]
    assert "region" not in entry and entry["name"] == "Gemeente Groot" and len(entry["region_v"]) == 16


def test_a_redrawn_and_renamed_region_reaches_every_node(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    nodes, router, _ = federation(monkeypatch, tmp_path)
    vught = nodes["vught"]
    b = vught.cfg.region.bbox
    w, s, e, n = b.min_lon + 0.01, b.min_lat + 0.01, b.max_lon - 0.01, b.max_lat - 0.01
    new = {"type": "Polygon", "coordinates": [[[w, s], [e, s], [e, n], [w, n], [w, s]]]}
    vught.area.update(new, "Gemeente Vught (nieuw)")
    sent: list[dict[str, Any]] = []
    real = router.handle_async_request

    async def spy(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/federation/gossip":
            sent.append(json.loads(request.content))
        return await real(request)
    router.handle_async_request = spy

    async def rounds(k: int) -> None:
        for _ in range(k):
            for node in nodes.values():
                node.registry.tick()
                node._refresh_self()
                # gossip only along the tree, so the news has to travel via noord-brabant
                for other in {"vught": ["noord-brabant"], "s-hertogenbosch": ["noord-brabant"],
                              "noord-brabant": ["nederland"], "nederland": []}[node.id]:
                    await node._gossip_with(f"http://{other}")
                await node._fetch_outlines()

    async def go() -> None:
        await rounds(2)          # noord-brabant hears of the new outline and fetches it from vught
        router.down.add("vught")  # then vught goes down: the others get it from noord-brabant
        await rounds(3)
    asyncio.run(go())
    for nid in ("nederland", "noord-brabant", "s-hertogenbosch"):
        p = nodes[nid].registry.peers["vught"]
        assert p.region.geojson == vught.cfg.region.geojson and p.name == "Gemeente Vught (nieuw)", nid
        assert not p.outdated
    assert sent and all("region" not in e for m in sent for e in m["peers"])


VUGHT, BOSCH = {"lat": 51.655, "lon": 5.29}, {"lat": 51.688, "lon": 5.304}


def _fill(nodes: dict[str, Node]) -> None:
    """Vught: 'zwemmen' is common there (low idf locally), Den Bosch: rare. Only the whole
    tree's statistics rank them fairly against each other."""
    for i in range(6):
        nodes["vught"].index.put({"id": f"v{i}", "title": f"Bericht {i}", "body": "zwemmen in het bad" +
                                  (" concert" if i == 0 else ""), "location": VUGHT}, "vught")
    nodes["vught"].index.put({"id": "v-leming", "title": "Leming", "body": "een leming", "location": VUGHT}, "vught")
    nodes["s-hertogenbosch"].index.put({"id": "b0", "title": "Zwemmen", "body": "zwemmen en een concert",
                                        "location": BOSCH}, "s-hertogenbosch")
    for i in range(1, 4):
        nodes["s-hertogenbosch"].index.put({"id": f"b{i}", "title": "Lezing", "body": "een lezing",
                                            "location": BOSCH}, "s-hertogenbosch")


def test_a_search_is_one_round_trip(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    nodes, router, client = federation(monkeypatch, tmp_path)
    _fill(nodes)
    asked: list[tuple[str, str]] = []
    real = router.handle_async_request

    async def spy(request: httpx.Request) -> httpx.Response:
        asked.append((request.url.host, request.url.path))
        return await real(request)
    router.handle_async_request = spy

    async def go() -> dict[str, Any]:
        async with client("nederland") as c:
            return (await c.get("/search", params={"q": "zwemmen concert"})).json()
    res = asyncio.run(go())
    internal = sorted(a for a in asked if a[1].startswith("/internal/"))
    assert internal == [("noord-brabant", "/internal/search"), ("s-hertogenbosch", "/internal/search"),
                        ("vught", "/internal/search")]   # no /internal/stats round first
    assert res["hits"] and all("_m" not in h for h in res["hits"])


def test_one_round_ranks_like_the_whole_trees_statistics(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The same hits and scores as the two-phase search (statistics first, then the query)."""
    from geofed.index import Stats, tokenize
    from geofed.node import InternalQuery, expand_query, word_forms
    nodes, _, client = federation(monkeypatch, tmp_path)
    _fill(nodes)
    nl = nodes["nederland"]

    async def go() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        terms = tokenize("zwemmen concert")
        q = InternalQuery(terms=terms, k=10, today="2026-12-05")
        st = await nl.tree_stats(q.model_copy(update={"expand": True}))
        stats = Stats.from_dict(st)
        groups, _, _ = expand_query(terms, st["variants"], stats, forms=word_forms(terms, lambda w: stats.df.get(w, 0)))
        old = await nl.tree_search(q.model_copy(update={"stats": stats.to_dict(), "groups": groups}))
        async with client("nederland") as c:
            new: dict[str, Any] = (await c.get("/search", params={"q": "zwemmen concert"})).json()
        return old["hits"], new["hits"]

    old, new = asyncio.run(go())
    order: Callable[[list[dict[str, Any]]], list[str]] = lambda hits: [h["id"] for h in sorted(hits, key=lambda h: (-round(h["score"], 5), h["id"]))]  # ties by id
    assert order(new) == order(old)
    assert all(abs(a["score"] - b["score"]) < 1e-5 for a, b in zip(new, old))
    assert new[0]["id"] == "b0"  # rare in Den Bosch, common in Vught: the whole tree decides


def test_spelling_variants_only_for_a_word_that_occurs_nowhere(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    nodes, _, client = federation(monkeypatch, tmp_path)
    _fill(nodes)

    async def search(q: str) -> dict[str, Any]:
        async with client("nederland") as c:
            return (await c.get("/search", params={"q": q})).json()

    # "lezing" is in Den Bosch: Vught (without it) tried "leming", but that is not what was meant
    res = asyncio.run(search("lezing"))
    assert {h["id"] for h in res["hits"]} == {"b1", "b2", "b3"} and res["spelling"] == {}
    # "concrt" is nowhere: its variant "concert" is used, and said
    res = asyncio.run(search("concrt"))
    assert {h["id"] for h in res["hits"]} == {"v0", "b0"} and res["spelling"] == {"concrt": ["concert"]}


def test_spelling_is_decided_with_the_whole_trees_counts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    nodes, _, client = federation(monkeypatch, tmp_path)
    vught, bosch = nodes["vught"].index, nodes["s-hertogenbosch"].index
    # "fietstocht" once in each crawl node: once locally, twice in the tree
    vught.put({"id": "vf", "title": "Fietstocht", "body": "fietstocht", "location": VUGHT}, "vught")
    bosch.put({"id": "bf", "title": "Fietstocht", "body": "fietstocht", "location": BOSCH}, "s-hertogenbosch")
    # "zwemles" once in the whole tree
    vught.put({"id": "vz", "title": "Zwemles", "body": "zwemles", "location": VUGHT}, "vught")
    # "kerstmarkt" 4 + 7 times, its typo "kerstmrakt" on one page in Vught
    for i in range(4):
        vught.put({"id": f"vk{i}", "title": "Kerstmarkt", "body": "kerstmarkt", "location": VUGHT}, "vught")
    for i in range(7):
        bosch.put({"id": f"bk{i}", "title": "Kerstmarkt", "body": "kerstmarkt", "location": BOSCH}, "s-hertogenbosch")
    vught.put({"id": "vt", "title": "Kerstmrakt", "body": "kerstmrakt", "location": VUGHT}, "vught")

    async def search(q: str) -> dict[str, Any]:
        async with client("nederland") as c:
            return (await c.get("/search", params={"q": q, "k": 50})).json()

    res = asyncio.run(search("fietstoct"))  # in two documents of the tree: a correction
    assert res["spelling"] == {"fietstoct": ["fietstocht"]} and {h["id"] for h in res["hits"]} == {"vf", "bf"}
    res = asyncio.run(search("zwemlas"))    # in one document only: never offered
    assert res["spelling"] == {} and res["hits"] == []
    assert {h["id"] for h in asyncio.run(search("zwemles"))["hits"]} == {"vz"}  # found as typed
    # the typo is 11 times rarer than the common spelling in the tree (4 times in Vught alone)
    res = asyncio.run(search("kerstmrakt"))
    assert res["spelling"] == {"kerstmrakt": ["kerstmarkt"]} and len(res["hits"]) == 12
    assert res["hits"][0]["id"] == "vt"  # the word as typed still ranks first


def test_a_name_in_a_crawl_nodes_region_is_the_preferred_correction(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    nodes, _, client = federation(monkeypatch, tmp_path)
    for i in range(3):
        nodes["vught"].index.put({"id": f"h{i}", "title": "Helvoirt", "body": "kermis in helvoirt",
                                  "location": VUGHT}, "vught")
    for i in range(8):  # more common, and as far from "helvort", but no place
        nodes["s-hertogenbosch"].index.put({"id": f"x{i}", "title": "Helvert", "body": "helvert",
                                            "location": BOSCH}, "s-hertogenbosch")

    async def search(q: str) -> dict[str, Any]:
        async with client("nederland") as c:
            return (await c.get("/search", params={"q": q, "k": 20})).json()

    assert asyncio.run(search("helvort"))["spelling"]["helvort"][0] == "helvert"
    nodes["vught"].places.update([{"name": "Vught", "strength": "strong"}, {"name": "Helvoirt", "strength": "strong"}])
    nodes["nederland"]._results.clear()  # the place list is no index write
    res = asyncio.run(search("helvort"))
    assert res["spelling"]["helvort"][0] == "helvoirt"
    assert {h["id"] for h in res["hits"][:3]} == {"h0", "h1", "h2"}


def test_stems_and_compounds_across_the_federation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    nodes, _, client = federation(monkeypatch, tmp_path)
    nodes["vught"].index.put_many([
        {"id": "v1", "title": "Kerstmarkt", "body": "kerstmarkt op het Marktveld", "location": VUGHT},
        {"id": "v2", "title": "Markten", "body": "alle markten van Vught", "location": VUGHT}], "vught")
    nodes["s-hertogenbosch"].index.put_many([
        {"id": "b1", "title": "Kerst", "body": "de kerst markt op de Parade", "location": BOSCH},
        {"id": "b2", "title": "Markt", "body": "markt elke woensdag", "location": BOSCH},
        {"id": "b3", "title": "Kerst", "body": "kerst in de Sint-Jan", "location": BOSCH}], "s-hertogenbosch")

    async def search(q: str) -> list[str]:
        async with client("nederland") as c:
            return [h["id"] for h in (await c.get("/search", params={"q": q, "k": 20})).json()["hits"]]

    ids = asyncio.run(search("kerst markt"))
    assert ids[0] == "b1" and "v1" in ids                 # Den Bosch's two words, then Vught's compound
    ids = asyncio.run(search("kerstmarkt"))
    assert ids[0] == "v1" and "b1" in ids
    ids = asyncio.run(search("markten"))
    assert ids[0] == "v2" and "b2" in ids                 # markt in Den Bosch for markten in Vught


def test_a_search_does_not_wait_for_a_slow_crawl_node(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    nodes, router, client = federation(monkeypatch, tmp_path, cache=False)  # the same search, every time asked
    _fill(nodes)

    async def go():
        async with client("nederland") as c:
            for _ in range(6):  # Noord-Brabant learns how long its crawl nodes usually take
                res = (await c.get("/search", params={"q": "zwemmen"})).json()
                assert not res["partial"]
            p95 = nodes["noord-brabant"].latency.p95("s-hertogenbosch")
            assert p95 is not None and p95 < 0.5

            router.delay["s-hertogenbosch"] = 1.5
            router.asked.clear()
            t0 = time.perf_counter()
            res = (await c.get("/search", params={"q": "zwemmen"})).json()
            took = time.perf_counter() - t0
        assert took < 1.0                                    # not the 1.5 s, nor the 2 s timeout
        assert res["partial"] and res["nodes"]["s-hertogenbosch"]["status"] == "slow"
        assert res["nodes"]["vught"]["status"] == "ok"
        assert {h["id"] for h in res["hits"]} == {f"v{i}" for i in range(6)}  # the others' hits
        # asked once more after its usual time, in case the first request got stuck
        assert router.asked.count(("s-hertogenbosch", "/internal/search")) == 2

        router.delay.clear()
        async with client("nederland") as c:
            res = (await c.get("/search", params={"q": "zwemmen"})).json()
        assert not res["partial"] and "b0" in {h["id"] for h in res["hits"]}

    asyncio.run(go())


def test_without_history_a_slow_crawl_node_gets_the_full_timeout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    nodes, router, client = federation(monkeypatch, tmp_path)
    _fill(nodes)

    async def go():
        router.delay["s-hertogenbosch"] = 0.7  # first search: nothing known about it yet
        async with client("noord-brabant") as c:
            res = (await c.get("/search", params={"q": "zwemmen"})).json()
        assert not res["partial"] and "b0" in {h["id"] for h in res["hits"]}
        assert router.asked.count(("s-hertogenbosch", "/internal/search")) == 1

    asyncio.run(go())


def test_a_crawl_node_that_is_always_slow_earns_more_time() -> None:
    lat = Latency()
    assert lat.deadlines("a", 2.0) == (None, None)  # too few answers: the full timeout
    for _ in range(40):
        lat.record("a", 0.02)
    assert lat.deadlines("a", 2.0) == (Latency.HEDGE_FLOOR, Latency.SLOW_FLOOR)
    lat.record("a", Latency.SLOW_FLOOR)  # one late answer barely counts
    assert lat.deadlines("a", 2.0) == (Latency.HEDGE_FLOOR, Latency.SLOW_FLOOR)
    budgets: list[float] = []
    for _ in range(4):  # but late every time: each search gives it more time ...
        give_up = lat.deadlines("a", 2.0)[1]
        assert give_up is not None
        budgets.append(give_up)
        lat.record("a", give_up)
    assert budgets == sorted(budgets) and budgets[-1] > budgets[0]
    for _ in range(50):
        lat.record("a", 1.5)
    assert lat.deadlines("a", 2.0) == (1.5, None)  # ... until it gets the full timeout again


def test_dismissed_suggestions_are_listed_and_can_be_put_back(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    nodes, _, client = federation(monkeypatch, tmp_path)
    for i in range(120):
        nodes["vught"].sites.suggestions[f"site{i}.example"] = {"url": f"https://site{i}.example/", "n": i, "from": []}

    async def go():
        async with client("vught") as c:
            r = (await c.get("/regions/vught/sites")).json()
            assert len(r["suggestions"]) == 120 and r["dismissed"] == []
            assert (await c.post("/regions/vught/sites/suggestions/dismiss", json={"host": "site3.example"})).status_code == 200
            r = (await c.get("/regions/vught/sites")).json()
            assert len(r["suggestions"]) == 119 and [x["host"] for x in r["dismissed"]] == ["site3.example"]
            assert (await c.post("/regions/vught/sites/suggestions/undismiss", json={"host": "site3.example"})).status_code == 200
            assert (await c.post("/regions/vught/sites/suggestions/undismiss", json={"host": "site3.example"})).status_code == 404
            r = (await c.get("/regions/vught/sites")).json()
            assert len(r["suggestions"]) == 120 and r["dismissed"] == []

    asyncio.run(go())


def test_a_repeated_search_is_answered_from_the_cache_until_a_crawl_node_changes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    nodes, router, client = federation(monkeypatch, tmp_path)
    _fill(nodes)
    fan_out: Callable[[], list[tuple[str, str]]] = lambda: [a for a in router.asked if a[1] == "/internal/search"]

    async def go():
        async with client("nederland") as c:
            first = await c.get("/search", params={"q": "zwemmen"})
            etag = first.headers["etag"]
            assert first.json()["etag"] and not first.json().get("cached")
            router.asked.clear()
            again = await c.get("/search", params={"q": "zwemmen"})
            assert again.json()["cached"] and fan_out() == []  # nothing below changed: no one asked
            assert again.json()["hits"] == first.json()["hits"] and again.headers["etag"] == etag
            # another k, sort or filter is another answer
            assert not (await c.get("/search", params={"q": "zwemmen", "k": 3})).json().get("cached")
            # the browser's copy is still good: 304, without searching
            router.asked.clear()
            r = await c.get("/search", params={"q": "zwemmen"}, headers={"If-None-Match": etag})
            assert r.status_code == 304 and r.headers["etag"] == etag and fan_out() == []

        # a write in one crawl node: Vught tells Noord-Brabant, Noord-Brabant tells Nederland
        async with client("vught") as c:
            await c.post("/documents", json={"id": "v-new", "title": "Zwembad open", "body": "zwemmen",
                                             "location": VUGHT})
        async with client("nederland") as c:
            router.asked.clear()
            r = await c.get("/search", params={"q": "zwemmen"}, headers={"If-None-Match": etag})
            assert r.status_code == 200 and r.headers["etag"] != etag and fan_out()
            assert "v-new" in {h["id"] for h in r.json()["hits"]} and not r.json().get("cached")
            assert (await c.get("/search", params={"q": "zwemmen"})).json()["cached"]
        # and a delete, in the other crawl node, the same
        async with client("s-hertogenbosch") as c:
            await c.delete("/documents/b0")
        async with client("nederland") as c:
            router.asked.clear()
            res = (await c.get("/search", params={"q": "zwemmen"})).json()
            assert fan_out() and "b0" not in {h["id"] for h in res["hits"]}

        # an answer without one of the crawl nodes is not kept: the next search asks again
        router.down.add("s-hertogenbosch")
        async with client("noord-brabant") as c:
            res = (await c.get("/search", params={"q": "lezing"})).json()
            assert res["partial"] and res["etag"] is None
            router.down.clear()
            router.asked.clear()
            res = (await c.get("/search", params={"q": "lezing"})).json()
            assert not res["partial"] and not res.get("cached") and fan_out()
            assert {h["id"] for h in res["hits"]} == {"b1", "b2", "b3"}

    asyncio.run(go())


def test_index_versions_only_go_forward(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    nodes, _, _ = federation(monkeypatch, tmp_path)
    reg = nodes["noord-brabant"].registry
    vught = reg.peers["vught"]
    boot = vught.index_v[0]  # when Vught started: its versions are (boot, writes since)
    entry: Callable[[int, list[int]], dict[str, Any]] = lambda hb, v: {**nodes["vught"].registry.me.to_digest(), "heartbeat": hb, "index_v": v}
    reg.merge([entry(5, [boot, 5])])
    assert vught.index_v == (boot, 5)
    assert not vught.newer_index([boot, 4])   # a push that arrives after a later one: ignored
    reg.merge([entry(6, [boot, 3])])          # old news in gossip
    assert vught.index_v == (boot, 5)
    assert vught.newer_index([boot + 1000, 0])  # restarted: its counter starts again, its boot is later
    assert vught.index_v == (boot + 1000, 0)
