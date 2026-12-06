"""What the operator sees about the node itself: GET /admin/system."""
import asyncio
from pathlib import Path

import httpx
import pytest

from geofed.node import Config, Node, create_app

ROOT = Path(__file__).resolve().parent.parent


def test_versions_storage_and_searches_for_the_operator_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for k, v in {"GEOFED_NODE_ID": "vught", "GEOFED_URL": "http://vught", "GEOFED_COMMIT": "abc1234def5678",
                 "GEOFED_REGION": str(ROOT / "regions" / "vught.geojson"), "GEOFED_DATA_DIR": str(tmp_path)}.items():
        monkeypatch.setenv(k, v)
    app = create_app(Config())
    node: Node = app.state.node

    async def go():
        node.http = httpx.AsyncClient()
        await node.ingest([{"id": "z1", "title": "Zwembad", "body": "zwembad vught",
                            "location": {"lat": 51.655, "lon": 5.29}}])
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://vught") as c:
            r = await c.get("/search", params={"q": "zwembad"})
            await c.get("/search", params={"q": "zwembad"})                                   # from the cache
            await c.get("/search", params={"q": "zwembad"}, headers={"If-None-Match": r.headers["etag"]})
            x = (await c.get("/admin/system")).json()
            node.admin.set_password("geheim wachtwoord")  # with a password: only after logging in
            locked = await c.get("/admin/system")
            opened = await c.get("/admin/system", headers={"Authorization": "Bearer geheim wachtwoord"})
        await node.http.aclose()
        return x, locked, opened

    x, locked, opened = asyncio.run(go())
    assert x["software"]["commit"] == "abc1234def56" and x["software"]["libraries"]["fastapi"]
    assert x["storage"]["index"] in ("memory", "sqlite") and x["storage"]["documents"] == 1
    assert any(f["name"] == "node.sqlite" for f in x["storage"]["files"]) and x["storage"]["bytes"] > 0
    assert x["process"]["memory_mb"] > 0 and x["process"]["uptime_s"] >= 0
    s = x["search"]
    assert (s["searches"], s["cached"], s["not_modified"], s["measured"]) == (3, 1, 1, 1) and s["median_ms"] >= 0
    assert s["cache"]["entries"] == 1
    assert x["crawl"]["sites"] >= 0 and x["crawl"]["running"] == [] and x["crawl"]["user_agent"]
    assert locked.status_code == 401 and opened.status_code == 200
