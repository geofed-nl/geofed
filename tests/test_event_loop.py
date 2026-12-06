"""Index work and page parsing run in worker threads: while a crawl node searches or crawls, its
event loop keeps answering (gossip heartbeats go on, so it is never wrongly marked down)."""
import asyncio
import sqlite3
import sys
import threading
import time
import traceback
from collections.abc import Awaitable
from pathlib import Path
from typing import Any

import httpx
import pytest

import geofed.crawler.crawl as crawl
from geofed.index import RWLock
from geofed.node import Config, InternalQuery, Node
from geofed.sites import SiteIn, SiteManager

ROOT = Path(__file__).resolve().parent.parent
BUSY = 0.3  # seconds of CPU work


def busy(seconds: float = BUSY) -> None:
    end = time.perf_counter() + seconds
    while time.perf_counter() < end:
        sum(range(200))


STALL = {"stack": ""}  # where the loop was during the longest pause (for the failure message)


async def longest_pause[T](work: Awaitable[T]) -> tuple[float, T]:
    """The longest the event loop went without running a 5 ms ticker, while `work` ran. A
    watchdog thread notes where the loop thread was when it had not ticked for 30 ms."""
    gaps: list[float] = []
    done, last = False, [time.perf_counter()]
    loop_thread, worst = threading.get_ident(), [0.0]

    async def ticker() -> None:
        while not done:
            await asyncio.sleep(0.005)
            now = time.perf_counter()
            gaps.append(now - last[0])
            last[0] = now

    def watchdog() -> None:
        while not done:
            time.sleep(0.01)
            gap = time.perf_counter() - last[0]
            if gap > 0.03 and gap > worst[0] and (frame := sys._current_frames().get(loop_thread)):
                worst[0] = gap
                STALL["stack"] = "".join(traceback.format_stack(frame)[-8:])

    STALL["stack"] = ""
    t = asyncio.create_task(ticker())
    threading.Thread(target=watchdog, daemon=True).start()
    await asyncio.sleep(0.02)
    result = await work
    done = True
    await t
    return max(gaps), result


PAGE = ('<html><head><title>Kermis</title></head><body><h1>Kermis in Vught</h1>'
        '<p>De kermis is op het Marktveld.</p><a href="/b">b</a></body></html>')


def handler(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/robots.txt":
        return httpx.Response(404)
    return httpx.Response(200, text=PAGE.replace("/b", request.url.path + "x"), headers={"content-type": "text/html"})


@pytest.fixture
def node(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Node:
    monkeypatch.setenv("GEOFED_NODE_ID", "vught")
    monkeypatch.setenv("GEOFED_REGION", str(ROOT / "regions" / "vught.geojson"))
    monkeypatch.setenv("GEOFED_DATA_DIR", str(tmp_path))
    n = Node(Config())
    n.sites = SiteManager(n, n.cfg.sites_file, {"per_host_delay_s": 0, "concurrency": 2},
                          client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return n


def test_the_loop_keeps_running_during_a_heavy_search(node: Node, monkeypatch: pytest.MonkeyPatch) -> None:
    real = node.index.search

    def slow_search(*a: Any, **kw: Any) -> list[dict[str, Any]]:
        busy()
        return real(*a, **kw)
    monkeypatch.setattr(node.index, "search", slow_search)

    async def go():
        await node.ingest([{"id": "k", "title": "Kermis", "body": "kermis", "url": "https://v.example/k"}], adopt=False)
        return await longest_pause(node.tree_search(InternalQuery(terms=["kermis"], k=5)))

    pause, res = asyncio.run(go())
    assert [h["id"] for h in res["hits"]] == ["k"]
    assert pause < BUSY / 3


def test_the_loop_keeps_running_during_a_crawl(node: Node, monkeypatch: pytest.MonkeyPatch) -> None:
    real = crawl.extract

    def slow_extract(*a: Any, **kw: Any) -> Any:
        busy(0.15)
        return real(*a, **kw)
    monkeypatch.setattr(crawl, "extract", slow_extract)

    async def go():
        node.http = httpx.AsyncClient()
        s = node.sites.add(SiteIn(url="v.example", max_pages=4))
        pause, _ = await longest_pause(node.sites.tasks[s["id"]])
        return pause, node.sites.get(s["id"])

    pause, s = asyncio.run(go())
    assert s["state"] == "done" and len(s["doc_ids"]) >= 3  # several pages were parsed ...
    assert pause < 0.1, f"the loop stood still {pause:.2f} s, here:\n{STALL['stack']}"  # ... without holding up the loop


@pytest.mark.parametrize("backend", ["memory", "sqlite"])
def test_a_crawl_does_no_sqlite_work_on_the_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str) -> None:
    """The crawl state and (on SQLite) the index are read and written in worker threads: a
    slow disk (a checkpoint, an fsync) can then never hold up the loop."""
    on_loop: list[str] = []
    watching, loop_thread = [False], threading.get_ident()
    real_connect = sqlite3.connect

    def connect(*a: Any, **kw: Any) -> sqlite3.Connection:
        db = real_connect(*a, **kw)
        db.set_trace_callback(lambda sql: on_loop.append(sql) if watching[0]
                              and threading.get_ident() == loop_thread else None)
        return db
    monkeypatch.setattr(sqlite3, "connect", connect)
    monkeypatch.setenv("GEOFED_INDEX", backend)
    monkeypatch.setenv("GEOFED_NODE_ID", "vught")
    monkeypatch.setenv("GEOFED_REGION", str(ROOT / "regions" / "vught.geojson"))
    monkeypatch.setenv("GEOFED_DATA_DIR", str(tmp_path))
    n = Node(Config())
    n.sites = SiteManager(n, n.cfg.sites_file, {"per_host_delay_s": 0, "concurrency": 2},
                          client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))

    async def go():
        n.http = httpx.AsyncClient()
        s = n.sites.add(SiteIn(url="v.example", max_pages=4))
        watching[0] = True
        await n.sites.tasks[s["id"]]
        n.sites.start(s["id"])                  # again: now with a stored state and documents
        await n.sites.tasks[s["id"]]
        watching[0] = False
        return n.sites.get(s["id"])

    s = asyncio.run(go())
    assert s["state"] == "done" and s["doc_ids"]
    assert on_loop == [], on_loop[:5]


def test_searches_read_at_the_same_time_and_a_write_waits_for_them() -> None:
    lock = RWLock()
    inside: list[str] = []
    order: list[str] = []
    both = threading.Barrier(2, timeout=2)

    def reader(name: str) -> None:
        with lock.read():
            inside.append(name)
            both.wait()          # only passes when both readers are in at once
            time.sleep(0.05)
            order.append(f"{name} done")

    def writer() -> None:
        with lock.write():
            order.append("write")

    readers = [threading.Thread(target=reader, args=(n,)) for n in "ab"]
    for r in readers:
        r.start()
    while len(inside) < 2:
        time.sleep(0.001)
    w = threading.Thread(target=writer)
    w.start()
    for t in readers + [w]:
        t.join(2)
    assert sorted(inside) == ["a", "b"] and order[-1] == "write"
