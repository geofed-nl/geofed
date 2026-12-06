"""The missed log: searches that found nothing or little, per day, and what was searched next."""
import asyncio
import datetime as dt
from pathlib import Path

import httpx
import pytest

from geofed.missed import MAX_PER_DAY, MissedLog
from geofed.node import Config, Node, create_app
from geofed.nodedb import NodeDB

ROOT = Path(__file__).resolve().parent.parent
DAY = dt.date(2026, 12, 5)


def test_counted_per_query_with_what_came_next_and_kept_for_30_days() -> None:
    log = MissedLog(NodeDB(None))
    log.record("Zwembat!", 0, today=DAY)
    log.record("zwembat", 0, today=DAY)
    log.record("zwembad openingstijden", 2, today=DAY)          # a few hits: missed too
    log.record("zwembad", 14, prev="zwembat", today=DAY)        # found: not in the log, but as what came next
    log.record("kermis", 20, today=DAY)
    log.record("kermis", 20, prev="nooit gezocht", today=DAY)   # prev must be a missed search itself
    log.record("", 0, prev="zwembat", today=DAY)
    top = log.top(today=DAY)
    assert top["queries"] == [
        {"query": "zwembat", "searches": 2, "zero": 2, "next": [{"query": "zwembad", "times": 1}]},
        {"query": "zwembad openingstijden", "searches": 1, "zero": 0, "next": []}]
    # 30 days later the first day is gone
    log.record("zwembat", 0, today=DAY + dt.timedelta(days=29))
    assert log.top(today=DAY + dt.timedelta(days=29))["queries"][0]["searches"] == 3
    log.record("bieb", 0, today=DAY + dt.timedelta(days=30))
    later = log.top(today=DAY + dt.timedelta(days=30))["queries"]
    assert [(q["query"], q["searches"], q["next"]) for q in later] == [("bieb", 1, []), ("zwembat", 1, [])]
    assert log.db.run(lambda db: db.execute("SELECT min(day) FROM missed").fetchone()[0]) > DAY.isoformat()


def test_a_flood_of_new_queries_stops_at_the_daily_limit() -> None:
    log = MissedLog(NodeDB(None))
    log.db.transaction(lambda db: db.executemany("INSERT INTO missed VALUES (?, ?, 1, 1)",
                                                  [(DAY.isoformat(), f"q{i}") for i in range(MAX_PER_DAY)]))
    log.record("nieuw", 0, today=DAY)
    log.record("q7", 0, today=DAY)  # one already there is still counted
    rows = dict(log.db.run(lambda db: db.execute("SELECT query, n FROM missed").fetchall()))
    assert "nieuw" not in rows and rows["q7"] == 2


def test_the_search_fills_the_log_and_the_operator_reads_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for k, v in {"GEOFED_NODE_ID": "vught", "GEOFED_URL": "http://vught",
                 "GEOFED_REGION": str(ROOT / "regions" / "vught.geojson"), "GEOFED_DATA_DIR": str(tmp_path)}.items():
        monkeypatch.setenv(k, v)
    app = create_app(Config())
    node: Node = app.state.node

    async def go():
        node.http = httpx.AsyncClient()
        await node.ingest([{"id": f"z{i}", "title": "Zwembad De Vijf Eiken", "body": "zwembad vught",
                            "location": {"lat": 51.655, "lon": 5.29}} for i in range(5)])
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://vught") as c:
            assert len((await c.get("/search", params={"q": "speeltuin"})).json()["hits"]) == 0
            r = await c.get("/search", params={"q": "speeltuin"})
            assert (await c.get("/search", params={"q": "speeltuin"},
                                headers={"If-None-Match": r.headers["etag"]})).status_code == 304  # still counted
            await c.get("/search", params={"q": "zwembad", "prev": "speeltuin"})
            await c.get("/search", params={"q": "speeltuin", "bbox": "5.2,51.6,5.4,51.7"})  # an area: not a miss of the node
            await c.get("/search", params={"kind": "event"})                               # no words: nothing to log
            await node.missed.db.flush_async()
            out = (await c.get("/admin/missed")).json()
        await node.http.aclose()
        return out

    got = asyncio.run(go())
    assert got["queries"] == [{"query": "speeltuin", "searches": 3, "zero": 3, "next": [{"query": "zwembad", "times": 1}]}]


def test_an_aggregator_keeps_its_log_through_a_restart(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for k, v in {"GEOFED_NODE_ID": "noord-brabant", "GEOFED_CHILDREN": "vught",
                 "GEOFED_DATA_DIR": str(tmp_path)}.items():
        monkeypatch.setenv(k, v)
    node: Node = create_app(Config()).state.node
    assert node.cfg.role == "aggregator" and node.missed.db.path == str(tmp_path / "node.sqlite")
    node.missed.record("speeltuin", 0, today=DAY)
    again: Node = create_app(Config()).state.node  # restarted
    assert again.missed.top(today=DAY)["queries"][0]["query"] == "speeltuin"
