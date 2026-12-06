"""Starting a node with nothing set up, setting it up, and joining the federation."""
import asyncio
import json
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from geofed.node import Config, Node, create_app

ROOT = Path(__file__).resolve().parent.parent
VUGHT = json.loads((ROOT / "regions" / "vught.geojson").read_text())


class Router(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        self.t: dict[str, httpx.ASGITransport] = {}

    def add(self, host: str, app: FastAPI) -> None:
        self.t[host] = httpx.ASGITransport(app=app)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.host not in self.t:
            raise httpx.ConnectError("no such host", request=request)
        return await self.t[request.url.host].handle_async_request(request)


def start(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, router: Router, nid: str | None, host: str, role: str,
          region: str | None = None, domain: str | None = None) -> tuple[Node, httpx.AsyncClient]:
    env = {"GEOFED_URL": f"http://{host}", "GEOFED_ROLE": role, "GEOFED_DATA_DIR": str(tmp_path / host),
           "GEOFED_NODE_ID": nid or "", "GEOFED_REGION": region or "", "GEOFED_DOMAIN": domain or ""}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    for k in ("GEOFED_CHILDREN", "GEOFED_SEEDS", "GEOFED_CRAWL_CONFIG", "GEOFED_ADMIN_PASSWORD"):
        monkeypatch.delenv(k, raising=False)
    app = create_app(Config())
    router.add(host, app)
    node: Node = app.state.node
    node.http = httpx.AsyncClient(transport=router)
    return node, httpx.AsyncClient(transport=router, base_url=f"http://{host}")


async def gossip_round(*nodes: Node) -> None:
    """What the gossip loop does each second, without the waiting."""
    for n in nodes:
        n.registry.tick()
        n.registry.hidden = not n.ready
        if n.ready:
            n._refresh_self()
            for u in {p.url for p in n.registry.peers.values()} | {n.membership.parent_url or ""}:
                if u and u != n.cfg.url:
                    await n._gossip_with(u)
            if not n.is_leaf:
                n.children.admit_by_name()


def test_a_new_node_waits_for_its_region(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    router = Router()
    node, c = start(monkeypatch, tmp_path, router, "vught", "vught.test", "crawl")

    async def go():
        async with c:
            s = (await c.get("/settings")).json()
            assert s["node"] == {"id": "vught", "role": "crawl", "ready": False, "url": "http://vught.test"}
            assert (await c.get("/region")).json()["configured"] is False
            # nothing gets in, nothing gets crawled, and it stays out of gossip
            r = (await c.post("/documents", json={"title": "x", "body": "y"})).json()
            assert "not set up" in str(r)
            site = (await c.post("/regions/vught/sites", json={"url": "https://vught.example"})).json()
            assert site["state"] != "queued"
            assert (await c.post("/regions/vught/sites/crawl")).status_code == 400
            node.registry.hidden = not node.ready
            assert node.registry.snapshot() == []
            # a name alone doesn't set it up
            await c.put("/region", json={"name": "Gemeente Vught"})
            assert not node.ready
            # an outline does
            r = await c.put("/region", json={"geojson": VUGHT})
            assert r.status_code == 200 and r.json()["configured"] and node.ready
            assert (await c.post("/regions/vught/sites/crawl")).status_code == 200

    asyncio.run(go())


def test_joining_an_aggregator(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    router = Router()
    region = str(ROOT / "regions" / "vught.geojson")
    nb, nbc = start(monkeypatch, tmp_path, router, "noord-brabant", "nb.test", "aggregator",
                    str(ROOT / "regions" / "noord-brabant.geojson"))
    nl, nlc = start(monkeypatch, tmp_path, router, "nederland", "nl.test", "aggregator",
                    str(ROOT / "regions" / "nederland.geojson"))
    vu, vuc = start(monkeypatch, tmp_path, router, "vught", "vught.test", "crawl", region)
    # boxtel still says "gemeente", the crawl node's role before: read as "crawl"
    _, oc = start(monkeypatch, tmp_path, router, "boxtel", "boxtel.test", "gemeente", region)

    async def go():
        # nothing can hang under a crawl node
        r = await oc.put("/federation/parent", json={"url": "http://vught.test"})
        assert r.status_code == 400 and "laagste niveau" in r.json()["detail"]
        assert (await vuc.post("/children", json={"id": "boxtel"})).status_code == 400
        # wrong addresses are refused
        assert (await vuc.put("/federation/parent", json={"url": "http://nowhere.test"})).status_code == 400
        assert (await vuc.put("/federation/parent", json={"url": "http://vught.test"})).status_code == 400

        # vught asks noord-brabant; noord-brabant asks nederland (aggregator under aggregator)
        r = await vuc.put("/federation/parent", json={"url": "http://nb.test/"})
        assert r.status_code == 200 and r.json()["url"] == "http://nb.test"
        assert (await nbc.put("/federation/parent", json={"url": "http://nl.test"})).status_code == 200
        await gossip_round(vu, nb, nl)
        assert (await vuc.get("/federation/parent")).json()["state"] == "requested"
        req = (await nbc.get("/children")).json()["requests"]
        assert [x["id"] for x in req] == ["vught"] and req[0]["role"] == "crawl"
        assert [x["id"] for x in (await nlc.get("/children")).json()["requests"]] == ["noord-brabant"]

        # without a domain the parent's operator decides
        assert (await nbc.post("/children", json={"id": "vught"})).status_code == 200
        assert (await nlc.post("/children", json={"id": "noord-brabant"})).status_code == 200
        await gossip_round(vu, nb, nl, vu)
        p = (await vuc.get("/federation/parent")).json()
        assert p["state"] == "member" and p["parent"]["id"] == "noord-brabant"
        assert (await nbc.get("/children")).json()["requests"] == []

        # searching from the top reaches the new crawl node
        await vuc.post("/documents", json={"title": "Kerstmarkt Vught", "body": "kerstmarkt op het Marktveld",
                                          "location": {"lat": 51.655, "lon": 5.29}})
        hits = (await nlc.get("/search", params={"q": "kerstmarkt"})).json()["hits"]
        assert [h["title"] for h in hits] == ["Kerstmarkt Vught"]

        # removed: it doesn't come back as a request by itself
        await nbc.delete("/children/vught")
        await gossip_round(vu, nb)
        assert (await nbc.get("/children")).json()["requests"] == []
        assert (await vuc.get("/federation/parent")).json()["state"] == "requested"

    asyncio.run(go())


def test_under_a_domain_the_name_is_the_permission(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    router = Router()
    d = "geofed.test"
    nb, _ = start(monkeypatch, tmp_path, router, None, f"noord-brabant.{d}", "aggregator",
                    str(ROOT / "regions" / "noord-brabant.geojson"), domain=d)
    vu, vuc = start(monkeypatch, tmp_path, router, None, f"vught.noord-brabant.{d}", "crawl",
                    str(ROOT / "regions" / "vught.geojson"), domain=d)

    async def go():
        assert vu.id == "vught" and nb.id == "noord-brabant"  # ids follow from the names
        p = (await vuc.get("/federation/parent")).json()
        assert p["derived"] and p["url"] == f"http://noord-brabant.{d}"
        assert (await vuc.put("/federation/parent", json={"url": "http://x.test"})).status_code in (400, 401)
        await gossip_round(vu, nb, nb)  # nb adds vught, then tells it in its next round
        assert nb.children.ids == ["vught"]
        assert (await vuc.get("/federation/parent")).json()["state"] == "member"

    asyncio.run(go())


def test_a_restarted_node_is_believed_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """After a restart a node's heartbeat must beat the one its peers remember."""
    router = Router()
    nb, _ = start(monkeypatch, tmp_path, router, "noord-brabant", "nb.test", "aggregator",
                  str(ROOT / "regions" / "noord-brabant.geojson"))
    vu, _ = start(monkeypatch, tmp_path, router, "vught", "vught.test", "crawl",
                  str(ROOT / "regions" / "vught.geojson"))

    async def go():
        for _ in range(5):
            vu.registry.tick()
        await vu._gossip_with("http://nb.test")
        before = nb.registry.peers["vught"].heartbeat
        # restart: a new process with the same data dir
        vu2, _ = start(monkeypatch, tmp_path, router, "vught", "vught.test", "crawl",
                       str(ROOT / "regions" / "vught.geojson"))
        vu2.registry.tick()
        nb.registry.peers["vught"].updated_at -= 100      # long silent: down
        assert not nb.registry.is_alive(nb.registry.peers["vught"])
        await vu2._gossip_with("http://nb.test")
        assert nb.registry.peers["vught"].heartbeat > before
        assert nb.registry.is_alive(nb.registry.peers["vught"])

    asyncio.run(go())
