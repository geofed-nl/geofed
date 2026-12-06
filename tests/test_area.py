"""A node's own region: renamed, its outline edited or uploaded, and reset to the original."""
import asyncio
from pathlib import Path

import httpx
import pytest

from geofed.node import Config, Node, create_app

ROOT = Path(__file__).resolve().parent.parent
SQUARE = [[5.25, 51.62], [5.33, 51.62], [5.33, 51.68], [5.25, 51.68], [5.25, 51.62]]  # around Vught
INSIDE, OUTSIDE = {"lat": 51.65, "lon": 5.29}, {"lat": 51.70, "lon": 5.29}


def make(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    for k, v in {"GEOFED_NODE_ID": "vught", "GEOFED_URL": "http://vught", "GEOFED_CHILDREN": "",
                 "GEOFED_REGION": str(ROOT / "regions" / "vught.geojson"),
                 "GEOFED_DATA_DIR": str(tmp_path)}.items():
        monkeypatch.setenv(k, v)
    app = create_app(Config())
    return app, httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://vught")


def test_rename_edit_upload_and_reset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, c = make(tmp_path, monkeypatch)
    node: Node = app.state.node
    original = node.registry.me.name

    async def go():
        async with c:
            r = (await c.get("/region")).json()
            assert r["custom"] is False and r["name"] == original and r["vertices"] > 3

            # renaming: the name every node shows (it travels in the region, by gossip)
            r = await c.put("/region", json={"name": "  Gemeente   Vught-Helvoirt "})
            assert r.status_code == 200 and r.json()["name"] == "Gemeente Vught-Helvoirt"
            assert node.registry.me.name == "Gemeente Vught-Helvoirt"
            assert node.registry.me.to_dict()["region"]["properties"]["name:nl"] == "Gemeente Vught-Helvoirt"

            # bad outlines are refused and change nothing
            before = node.cfg.region.geojson
            for bad in ({"type": "Point", "coordinates": [5.3, 51.6]},
                        {"type": "Polygon", "coordinates": [[[5.2, 51.6], [5.3, 51.6]]]},
                        {"type": "Polygon", "coordinates": [[[51.6, 95.2], [51.7, 5.3], [51.6, 5.4], [51.6, 95.2]]]},
                        {"type": "Polygon", "coordinates": [[["a", 1], [2, 3], [4, 5]]]},
                        {"type": "Teapot"}):
                assert (await c.put("/region", json={"geojson": bad})).status_code == 400, bad
            assert node.cfg.region.geojson == before

            # an uploaded FeatureCollection (with a label point) becomes the outline; the name stays
            upload = {"type": "FeatureCollection", "features": [
                {"type": "Feature", "properties": {"name": "iets anders"}, "geometry": {"type": "Polygon", "coordinates": [SQUARE[:-1]]}},
                {"type": "Feature", "properties": {}, "geometry": {"type": "Point", "coordinates": [5.29, 51.65]}}]}
            r = (await c.put("/region", json={"geojson": upload})).json()
            assert r["vertices"] == 4 and r["polygons"] == 1 and r["name"] == "Gemeente Vught-Helvoirt"
            assert r["geojson"]["geometry"]["coordinates"][0][-1] == SQUARE[0]  # ring closed

            # documents follow the new outline
            res = (await c.post("/documents/bulk", json=[{"title": "binnen", "location": INSIDE},
                                                         {"title": "erbuiten", "location": OUTSIDE}])).json()
            assert res["stored"] == {"vught": 1} and list(res["rejected"].values()) == ["outside every crawl node"]

        # saved: a restart keeps outline and name
        again = Node(Config())
        assert again.area.custom and again.registry.me.name == "Gemeente Vught-Helvoirt"
        assert again.cfg.region.contains(**INSIDE) and not again.cfg.region.contains(**OUTSIDE)

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://vught") as c2:
            r = (await c2.delete("/region")).json()
        assert r["custom"] is False and r["name"] == original
        assert not (tmp_path / "region.geojson").exists()

    asyncio.run(go())


def test_gossip_carries_the_new_region(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, _ = make(tmp_path, monkeypatch)
    node: Node = app.state.node
    node.area.update({"type": "Polygon", "coordinates": [SQUARE]}, "Vught (proef)")
    for k, v in {"GEOFED_NODE_ID": "noord-brabant", "GEOFED_CHILDREN": "vught",
                 "GEOFED_REGION": str(ROOT / "regions" / "noord-brabant.geojson"),
                 "GEOFED_DATA_DIR": str(tmp_path / "nb")}.items():
        monkeypatch.setenv(k, v)
    nb = Node(Config())
    nb.registry.merge([{**node.registry.me.to_dict(), "heartbeat": 5}])
    assert nb.registry.peers["vught"].name == "Vught (proef)"
    assert nb.children.name_of("vught") == "Vught (proef)"
    owner = nb.registry.owner_for_point(**INSIDE)
    assert owner is not None and owner.id == "vught"
