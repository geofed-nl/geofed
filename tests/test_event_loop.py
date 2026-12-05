"""Index work and page parsing run in worker threads: while a gemeente searches or crawls, its
event loop keeps answering (gossip heartbeats go on, so it is never wrongly marked down)."""
import asyncio
import threading
import time
from pathlib import Path

import httpx
import pytest

import geofed.crawler.crawl as crawl
from geofed.index import RWLock
from geofed.node import Config, InternalQuery, Node
from geofed.sites import SiteIn, SiteManager

ROOT = Path(__file__).resolve().parent.parent
BUSY = 0.3  # seconds of CPU work


def busy(seconds=BUSY):
    end = time.perf_counter() + seconds
    while time.perf_counter() < end:
        sum(range(200))


async def longest_pause(work):
    """The longest the event loop went without running a 5 ms ticker, while `work` ran."""
    gaps, done = [], False

    async def ticker():
        last = time.perf_counter()
        while not done:
            await asyncio.sleep(0.005)
            now = time.perf_counter()
            gaps.append(now - last)
            last = now

    t = asyncio.create_task(ticker())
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
def node(tmp_path, monkeypatch):
    monkeypatch.setenv("GEOFED_NODE_ID", "vught")
    monkeypatch.setenv("GEOFED_REGION", str(ROOT / "regions" / "vught.geojson"))
    monkeypatch.setenv("GEOFED_DATA_DIR", str(tmp_path))
    n = Node(Config())
    n.sites = SiteManager(n, n.cfg.sites_file, {"per_host_delay_s": 0, "concurrency": 2},
                          client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return n


def test_the_loop_keeps_running_during_a_heavy_search(node, monkeypatch):
    real = node.index.search

    def slow_search(*a, **kw):
        busy()
        return real(*a, **kw)
    monkeypatch.setattr(node.index, "search", slow_search)

    async def go():
        await node.ingest([{"id": "k", "title": "Kermis", "body": "kermis", "url": "https://v.example/k"}], adopt=False)
        return await longest_pause(node.tree_search(InternalQuery(terms=["kermis"], k=5)))

    pause, res = asyncio.run(go())
    assert [h["id"] for h in res["hits"]] == ["k"]
    assert pause < BUSY / 3


def test_the_loop_keeps_running_during_a_crawl(node, monkeypatch):
    real = crawl.extract

    def slow_extract(*a, **kw):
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
    assert pause < 0.1                                     # ... without holding up the loop


def test_searches_read_at_the_same_time_and_a_write_waits_for_them():
    lock, inside, order = RWLock(), [], []
    both = threading.Barrier(2, timeout=2)

    def reader(name):
        with lock.read():
            inside.append(name)
            both.wait()          # only passes when both readers are in at once
            time.sleep(0.05)
            order.append(f"{name} done")

    def writer():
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
