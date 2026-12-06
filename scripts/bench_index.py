"""Benchmark the index backends: python scripts/bench_index.py [n ...] [--backend memory|sqlite]

Synthetic documents spread over a crawl node's region (Zipf-like words, a few compounds, 80% with a
position, a third events or news). Reports build time, startup time (opening the stored
index again), memory (resident set) and the time per query for the usual kinds of search.
"""
import argparse
import datetime as dt
import gc
import os
import random
import resource
import shutil
import sys
import tempfile
import time
from collections.abc import Iterator
from typing import Any

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from geofed.geo import BBox  # noqa: E402
from geofed.index import LocalIndex, Stats, open_index  # noqa: E402
from geofed.index_sqlite import SqliteIndex  # noqa: E402
from geofed.node import expand_query, form_candidates, word_forms  # noqa: E402

TODAY = dt.date(2026, 12, 5)


def rss_mb() -> float:
    with open("/proc/self/statm") as f:
        return int(f.read().split()[1]) * resource.getpagesize() / 1e6


def documents(n: int, vocab: int = 60_000) -> Iterator[dict[str, Any]]:
    rnd = random.Random(1)
    letters = "aaabcdeeeefghiijklmnnoopqrrssttuvwz"
    words = ["".join(rnd.choices(letters, k=rnd.randrange(4, 12))) for _ in range(vocab)]
    words[:6] = ["kermis", "markt", "zondag", "adventszondag", "kerstmarkt", "concert"]
    cum: list[float] = []
    total = 0.0
    for i in range(vocab):
        total += 1 / (i + 1)
        cum.append(total)
    for i in range(n):
        doc: dict[str, Any] = {"id": f"d{i}", "title": " ".join(rnd.choices(words, cum_weights=cum, k=4)),
               "body": " ".join(rnd.choices(words, cum_weights=cum, k=40)), "url": f"https://v.example/{i}"}
        r = rnd.random()
        if r < 0.2:
            doc["kind"], doc["date"] = "event", (TODAY + dt.timedelta(days=rnd.randrange(-60, 200))).isoformat()
        elif r < 0.35:
            doc["kind"], doc["date"] = "news", (TODAY - dt.timedelta(days=rnd.randrange(0, 700))).isoformat()
        if rnd.random() < 0.8:
            doc["location"] = {"lat": rnd.uniform(51.60, 51.70), "lon": rnd.uniform(5.20, 5.40)}
        yield doc


def query(ix: LocalIndex | SqliteIndex, terms: list[str], expand: bool = True, **kw: Any) -> list[dict[str, Any]]:
    stats: Stats | None = None
    groups: list[list[tuple[str, float]]] | None = None
    if expand and terms:
        variants = ix.variants(terms, {"vught"})
        stats = ix.stats(terms + [v for vs in variants.values() for v in vs] + sorted(form_candidates(terms)), {"vught"})
        groups, _, _ = expand_query(terms, variants, stats, forms=word_forms(terms, lambda w: stats.df.get(w, 0)))
    return ix.search(terms, stats, owners={"vught"}, groups=groups, k=30, today=TODAY, **kw)


QUERIES: dict[str, dict[str, Any]] = {
    "common word": dict(terms=["kermis"]),
    "two words": dict(terms=["markt", "zondag"]),
    "typo, expanded": dict(terms=["adventzondag"]),
    "word + small box": dict(terms=["concert"], bbox=BBox(5.30, 51.650, 5.31, 51.656)),
    "box only": dict(terms=[], bbox=BBox(5.30, 51.650, 5.31, 51.656)),
    "events, soonest": dict(terms=[], kind="event", sort="soonest"),
    "news, newest": dict(terms=[], kind="news", sort="newest"),
}


def run(n: int, backend: str) -> None:
    d = tempfile.mkdtemp(prefix="geofed-bench-")
    try:
        gc.collect()
        before = rss_mb()
        t = time.perf_counter()
        ix = open_index(d, backend)
        batch: list[dict[str, Any]] = []
        for doc in documents(n):
            batch.append(doc)
            if len(batch) == 5000:
                ix.put_many(batch, "vught")
                batch = []
        if batch:
            ix.put_many(batch, "vught")
        build = time.perf_counter() - t
        ix.close()
        del ix
        gc.collect()
        t = time.perf_counter()
        ix = open_index(d, backend)
        start = time.perf_counter() - t
        mem = rss_mb() - before
        disk = sum(os.path.getsize(os.path.join(d, f)) for f in os.listdir(d)) / 1e6
        print(f"\n{backend}, {n:,} documents: build {build:.0f} s, startup {start:.1f} s, "
              f"memory +{mem:.0f} MB, disk {disk:.0f} MB")
        for name, q in QUERIES.items():
            q = dict(q)
            query(ix, **q)  # warm up
            reps = 5
            t = time.perf_counter()
            for _ in range(reps):
                query(ix, **q)
            print(f"  {name:20s} {(time.perf_counter() - t) / reps * 1000:8.1f} ms")
    finally:
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("n", nargs="*", type=int, default=[100_000])
    ap.add_argument("--backend", choices=["memory", "sqlite"], action="append")
    a = ap.parse_args()
    for n in a.n:
        for backend in a.backend or ["memory", "sqlite"]:
            run(n, backend)
