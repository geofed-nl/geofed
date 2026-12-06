"""One domain for the federation (nested names) and the admin login."""
import asyncio
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from geofed.admin import COOKIE, Admin
from geofed.domain import Domain, DomainError
from geofed.node import Config, Node, create_app

ROOT = Path(__file__).resolve().parent.parent
D = "geofed.test"
TREE = {  # id: (region file, children, host)
    "nederland": ("nederland", "noord-brabant", D),
    "noord-brabant": ("noord-brabant", "vught", f"noord-brabant.{D}"),
    "vught": ("vught", "", f"vught.noord-brabant.{D}"),
}


# ---------------------------------------------------------------- Domain
def test_names_follow_the_tree() -> None:
    nb = Domain(D, f"https://noord-brabant.{D}", "noord-brabant")
    assert nb.enabled and nb.child_url("vught") == f"https://vught.noord-brabant.{D}"
    assert Domain(D, f"https://{D}", "nederland").child_url("noord-brabant") == f"https://noord-brabant.{D}"
    assert Domain(D, f"http://{D}:8001", "nederland").child_url("x") == f"http://x.{D}:8001"
    assert nb.name_ok(f"vught.noord-brabant.{D}", "vught") and nb.name_ok(D, "nederland")
    assert not nb.name_ok(f"vught.noord-brabant.{D}", "tilburg")   # first label is the id
    assert not nb.name_ok(f"vught.{D}.evil.example", "vught")     # not under the domain
    assert not nb.name_ok(f"vughtgeofed.test", "vughtgeofed")
    assert nb.accepts({"id": "vught", "url": f"https://vught.noord-brabant.{D}"})
    assert not nb.accepts({"id": "vught", "url": "https://10.0.0.7:8000"})
    assert not nb.accepts({"id": "vught", "url": f"http://vught.noord-brabant.{D}"})  # wrong scheme
    assert Domain(None, "http://anything:8000", "x").accepts({"id": "y", "url": "http://z"})  # no domain: open


def test_a_node_must_live_at_its_name() -> None:
    with pytest.raises(DomainError):
        Domain(D, "https://10.0.0.7:8000", "vught")
    with pytest.raises(DomainError):
        Domain(D, f"https://tilburg.noord-brabant.{D}", "vught")


# ---------------------------------------------------------------- Admin
def test_admin_password_and_sessions(tmp_path: Path) -> None:
    a = Admin(str(tmp_path / "admin.json"), public=False)
    assert not a.required and a.allowed(None, None)        # test setup: open
    with pytest.raises(ValueError):
        a.set_password("kort")
    a.set_password("een lang wachtwoord")
    assert a.required and not a.allowed(None, None)
    assert a.check_password("een lang wachtwoord") and not a.check_password("fout wachtwoord")
    s = a.new_session()
    assert a.session_ok(s) and not a.session_ok(s[:-1] + ("0" if s[-1] != "0" else "1"))
    assert not a.session_ok("1." + s.split(".")[1])          # expiry can't be changed
    assert a.allowed(None, "Bearer een lang wachtwoord") and not a.allowed(None, "Bearer fout")
    assert oct(os.stat(tmp_path / "admin.json").st_mode & 0o777) == "0o600"
    # a running node picks up a password set with the command; old sessions end
    b = Admin(str(tmp_path / "admin.json"), public=False)
    os.utime(tmp_path / "admin.json", (1, 1))
    b.set_password("nog een ander wachtwoord")
    assert not a.session_ok(s) and a.check_password("nog een ander wachtwoord")
    assert Admin(None, public=True).required                   # a public federation always asks


# ---------------------------------------------------------------- nodes with a domain
class Router(httpx.AsyncBaseTransport):
    def __init__(self, apps: dict[str, FastAPI]) -> None:
        self.t = {host: httpx.ASGITransport(app=app) for host, app in apps.items()}
        self.asked: list[str] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(request.url.host)
        if request.url.host not in self.t:
            raise httpx.ConnectError("no such host", request=request)
        return await self.t[request.url.host].handle_async_request(request)


def federation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, password: str = "beheer wachtwoord"
               ) -> tuple[dict[str, Node], Router, Callable[[str], httpx.AsyncClient]]:
    apps: dict[str, FastAPI] = {}
    for nid, (region, children, host) in TREE.items():
        for k, v in {"GEOFED_NODE_ID": nid, "GEOFED_URL": f"http://{host}", "GEOFED_CHILDREN": children,
                     "GEOFED_REGION": str(ROOT / "regions" / f"{region}.geojson"), "GEOFED_DOMAIN": D,
                     "GEOFED_DATA_DIR": str(tmp_path / nid), "GEOFED_ADMIN_PASSWORD": password}.items():
            monkeypatch.setenv(k, v)
        monkeypatch.delenv("GEOFED_CRAWL_CONFIG", raising=False)
        apps[host] = create_app(Config())
    router = Router(apps)
    nodes: dict[str, Node] = {a.state.node.id: a.state.node for a in apps.values()}
    for n in nodes.values():
        n.http = httpx.AsyncClient(transport=router)
    client: Callable[[str], httpx.AsyncClient] = lambda host: httpx.AsyncClient(transport=router, base_url=f"http://{host}")
    return nodes, router, client


def test_wrong_url_for_the_domain_stops_the_node(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in {"GEOFED_NODE_ID": "vught", "GEOFED_URL": "http://10.0.0.7:8000", "GEOFED_DOMAIN": D,
                 "GEOFED_REGION": str(ROOT / "regions" / "vught.geojson"), "GEOFED_DATA_DIR": str(tmp_path)}.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(DomainError):
        create_app(Config())


def test_parents_call_children_at_their_name_and_ignore_foreign_gossip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    nodes, router, client = federation(monkeypatch, tmp_path)
    vught_host = f"vught.noord-brabant.{D}"

    async def go():
        # an impostor gossips that it is vught, at an address of its own: not believed
        nodes["noord-brabant"].registry.merge([{**nodes["vught"].registry.me.to_dict(), "heartbeat": 5,
                                                 "url": "http://evil.example"}])
        assert "vught" not in nodes["noord-brabant"].registry.peers
        # the real one is
        nodes["noord-brabant"].registry.merge([{**nodes["vught"].registry.me.to_dict(), "heartbeat": 5}])
        assert nodes["noord-brabant"].registry.peers["vught"].url == f"http://{vught_host}"

        async with client(f"vught.noord-brabant.{D}") as c:
            pw = {"authorization": "Bearer beheer wachtwoord"}
            doc = {"title": "Kerstmarkt Vught", "body": "kerstmarkt op het Marktveld",
                   "location": {"lat": 51.655, "lon": 5.29}}
            assert (await c.post("/documents", json=doc)).status_code == 401
            assert (await c.post("/documents", json=doc, headers=pw)).status_code in (200, 201)

        router.asked.clear()
        async with client(D) as c:
            r = (await c.get("/search", params={"q": "kerstmarkt"})).json()
        assert any("Kerstmarkt" in h["title"] for h in r["hits"])
        assert "evil.example" not in router.asked
        assert f"noord-brabant.{D}" in router.asked and vught_host in router.asked

        # a child's address can't be set by hand when there is a domain
        async with client(f"noord-brabant.{D}") as c:
            pw = {"authorization": "Bearer beheer wachtwoord"}
            await c.post("/children", json={"id": "vught", "url": "http://evil.example"}, headers=pw)
            assert nodes["noord-brabant"].children.url_of("vught") == f"http://{vught_host}"

    asyncio.run(go())


def test_login_in_the_browser(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, client = federation(monkeypatch, tmp_path)

    async def go():
        async with client(f"vught.noord-brabant.{D}") as c:
            s = (await c.get("/admin/session")).json()
            assert s == {"required": True, "has_password": True, "logged_in": False, "domain": D,
                         "child_suffix": f"vught.noord-brabant.{D}"}
            assert (await c.get("/search", params={"q": "x"})).status_code == 200     # reading stays public
            assert (await c.get("/settings")).status_code == 200
            assert (await c.put("/settings", json={"name": "Team"})).status_code == 401
            assert (await c.post("/admin/login", json={"password": "fout wachtwoord"})).status_code == 401
            r = await c.post("/admin/login", json={"password": "beheer wachtwoord"})
            assert r.status_code == 200 and COOKIE in r.cookies
            assert (await c.get("/admin/session")).json()["logged_in"] is True
            assert (await c.put("/settings", json={"name": "Team"})).status_code == 200
            await c.post("/admin/logout")
            c.cookies.clear()
            assert (await c.put("/settings", json={"name": "Team"})).status_code == 401

    asyncio.run(go())


def test_a_public_node_without_password_refuses_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, client = federation(monkeypatch, tmp_path, password="")

    async def go():
        async with client(f"vught.noord-brabant.{D}") as c:
            r = await c.put("/settings", json={"name": "Team"})
            assert r.status_code == 401 and "set-password" in r.json()["detail"]

    asyncio.run(go())


# ---------------------------------------------------------------- gossip stays near each node
BIG = {  # id: (region, children, host): Nederland → two provinces → crawl nodes
    "nederland": (str(ROOT / "regions" / "nederland.geojson"), "noord-brabant,limburg", D),
    "noord-brabant": (str(ROOT / "regions" / "noord-brabant.geojson"), "vught,boxtel,oss", f"noord-brabant.{D}"),
    "limburg": ("5.6,50.75,6.25,51.75", "venlo,roermond", f"limburg.{D}"),
    "vught": (str(ROOT / "regions" / "vught.geojson"), "", f"vught.noord-brabant.{D}"),
    "boxtel": ("5.27,51.56,5.37,51.62", "", f"boxtel.noord-brabant.{D}"),
    "oss": ("5.4,51.7,5.6,51.82", "", f"oss.noord-brabant.{D}"),
    "venlo": ("6.08,51.32,6.25,51.45", "", f"venlo.limburg.{D}"),
    "roermond": ("5.9,51.15,6.05,51.25", "", f"roermond.limburg.{D}"),
}


def big_federation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                   tree: dict[str, tuple[str, str, str]]) -> dict[str, FastAPI]:
    apps: dict[str, FastAPI] = {}
    for nid, (region, children, host) in tree.items():
        for k, v in {"GEOFED_NODE_ID": nid, "GEOFED_URL": f"http://{host}", "GEOFED_CHILDREN": children,
                     "GEOFED_REGION": region, "GEOFED_DOMAIN": D, "GEOFED_DATA_DIR": str(tmp_path / nid),
                     "GEOFED_ADMIN_PASSWORD": "beheer wachtwoord"}.items():
            monkeypatch.setenv(k, v)
        monkeypatch.delenv("GEOFED_CRAWL_CONFIG", raising=False)
        apps[host] = create_app(Config())
    return apps


def test_gossip_stays_with_the_parent_the_siblings_and_the_subtree(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    apps = big_federation(monkeypatch, tmp_path, BIG)
    router = Router(apps)
    nodes: dict[str, Node] = {a.state.node.id: a.state.node for a in apps.values()}
    sent: dict[str, list[int]] = {}
    real = router.handle_async_request

    async def spy(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/federation/gossip":
            sent.setdefault(request.url.host, []).append(len(json.loads(request.content)["peers"]))
        return await real(request)
    router.handle_async_request = spy
    for n in nodes.values():
        n.http = httpx.AsyncClient(transport=router)

    async def rounds(k: int) -> None:
        for _ in range(k):
            for node in list(nodes.values()):
                node.registry.tick()
                node._refresh_self()
                targets = {p.url for p in node.registry.gossip_targets(fanout=10)}
                if node.membership.parent_url:
                    targets.add(node.membership.parent_url)
                for url in targets - {node.cfg.url}:
                    await node._gossip_with(url)
                if not node.is_leaf:
                    node.children.admit_by_name()

    asyncio.run(rounds(4))
    known = {nid: set(n.registry.peers) for nid, n in nodes.items()}
    assert known["vught"] == {"vught", "boxtel", "oss", "noord-brabant"}         # itself, siblings, parent
    assert known["venlo"] == {"venlo", "roermond", "limburg"}
    assert known["noord-brabant"] == {"noord-brabant", "vught", "boxtel", "oss", "nederland", "limburg"}
    assert known["nederland"] == set(BIG)                                         # the root: everyone
    # what a province is sent by the root: only what it keeps track of, not the other subtree
    assert max(sent[f"noord-brabant.{D}"]) <= len(known["noord-brabant"])

    # searches still reach every crawl node from the root, and a province finds its own
    async def search(host: str, q: str) -> dict[str, Any]:
        async with httpx.AsyncClient(transport=router, base_url=f"http://{host}") as c:
            return (await c.get("/search", params={"q": q})).json()
    pw = {"authorization": "Bearer beheer wachtwoord"}

    async def put() -> None:
        for host, doc in ((f"venlo.limburg.{D}", {"title": "Kermis Venlo", "body": "kermis", "location": {"lat": 51.37, "lon": 6.17}}),
                          (f"vught.noord-brabant.{D}", {"title": "Kermis Vught", "body": "kermis", "location": {"lat": 51.655, "lon": 5.29}})):
            async with httpx.AsyncClient(transport=router, base_url=f"http://{host}") as c:
                assert (await c.post("/documents", json=doc, headers=pw)).status_code in (200, 201)
    asyncio.run(put())
    assert {h["title"] for h in asyncio.run(search(D, "kermis"))["hits"]} == {"Kermis Venlo", "Kermis Vught"}
    assert {h["title"] for h in asyncio.run(search(f"noord-brabant.{D}", "kermis"))["hits"]} == {"Kermis Vught"}

    # a crawl node that joins under a province shows up at the root
    more = big_federation(monkeypatch, tmp_path, {"cuijk": ("5.85,51.68,5.95,51.75", "", f"cuijk.noord-brabant.{D}")})
    router.t.update({h: httpx.ASGITransport(app=a) for h, a in more.items()})
    cuijk: Node = next(iter(more.values())).state.node
    cuijk.http = httpx.AsyncClient(transport=router)
    nodes["cuijk"] = cuijk
    asyncio.run(rounds(4))
    assert "cuijk" in nodes["noord-brabant"].children.ids and "cuijk" in nodes["nederland"].registry.peers
    assert "cuijk" not in nodes["venlo"].registry.peers and "cuijk" in nodes["vught"].registry.peers


def test_which_nodes_a_node_keeps_track_of() -> None:
    vught = Domain(D, f"https://vught.noord-brabant.{D}", "vught")
    at: Callable[[str], str] = lambda name: f"https://{name}"
    for name, seen in ((f"vught.noord-brabant.{D}", True), (f"boxtel.noord-brabant.{D}", True),  # itself, a sibling
                       (f"noord-brabant.{D}", True), (D, False),                                  # its parent, not the root
                       (f"limburg.{D}", False), (f"venlo.limburg.{D}", False)):                   # another subtree
        assert vught.in_scope(at(name)) is seen, name
    province = Domain(D, f"https://noord-brabant.{D}", "noord-brabant")
    assert all(province.in_scope(at(n)) for n in (D, f"limburg.{D}", f"vught.noord-brabant.{D}"))
    assert not province.in_scope(at(f"venlo.limburg.{D}"))
    root = Domain(D, f"https://{D}", "nederland")
    assert root.in_scope(at(f"venlo.limburg.{D}")) and not root.in_scope(at(f"venlo.limburg.{D}"), viewer=at(f"vught.noord-brabant.{D}"))
    assert Domain(None, "http://127.0.0.1:8004", "vught").in_scope("http://127.0.0.1:8001")  # no domain: everyone
