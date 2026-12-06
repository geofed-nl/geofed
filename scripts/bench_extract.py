"""Measure the extractor on saved pages, and check that a change extracts the same.

    python scripts/bench_extract.py fetch URLS.json DIR   # save pages (1 per second), once
    python scripts/bench_extract.py save DIR              # remember what extract() makes of them
    python scripts/bench_extract.py DIR                   # pages/s, and the pages that now differ

DIR holds the pages (*.html) and index.json ({file: url}). Pages of other websites are not
ours to publish: keep DIR out of the repository.
"""
import dataclasses
import datetime as dt
import hashlib
import json
import os
import pickle
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from geofed.crawler.extract import extract  # noqa: E402

TODAY = dt.date(2026, 12, 5)  # fixed, so dates extract the same on any day


def fetch(urls_file: str, d: str) -> None:
    import httpx
    from geofed.sites import crawl_settings
    os.makedirs(d, exist_ok=True)
    index: dict[str, str] = {}
    with httpx.Client(headers={"User-Agent": crawl_settings()["user_agent"]}, follow_redirects=True,
                      timeout=15) as c:
        for u in json.load(open(urls_file)):
            try:
                r = c.get(u)
            except httpx.HTTPError:
                continue
            if r.status_code == 200 and "html" in r.headers.get("content-type", ""):
                name = hashlib.sha1(u.encode()).hexdigest()[:12] + ".html"
                with open(os.path.join(d, name), "w") as f:
                    f.write(r.text)
                index[name] = str(r.url)
            time.sleep(1)
    json.dump(index, open(os.path.join(d, "index.json"), "w"))
    print(len(index), "pages saved")


def run(d: str, save: bool) -> None:
    index = json.load(open(os.path.join(d, "index.json")))
    pages = [(n, open(os.path.join(d, n)).read(), u) for n, u in index.items()]
    t = time.perf_counter()
    out = {n: dataclasses.asdict(extract(html, url, TODAY)) for n, html, url in pages}
    took = time.perf_counter() - t
    size = sum(len(h) for _, h, _ in pages) / 1e6
    print(f"{len(pages)} pages, {size:.1f} MB: {len(pages) / took:.0f} pages/s, {took / len(pages) * 1000:.1f} ms a page")
    ref = os.path.join(d, "reference.pkl")
    if save:
        pickle.dump(out, open(ref, "wb"))
        print("saved as the reference")
    elif os.path.exists(ref):
        old = pickle.load(open(ref, "rb"))
        differ = [n for n in old if n in out and old[n] != out[n]]
        for n in differ[:10]:
            fields = [k for k in old[n] if old[n][k] != out[n][k]]
            print(f"  differs: {index[n]} ({', '.join(fields)})")
        print(f"{len(old) - len(differ)}/{len(old)} pages extract the same as the reference")


if __name__ == "__main__":
    a = sys.argv[1:]
    if a[:1] == ["fetch"] and len(a) == 3:
        fetch(a[1], a[2])
    elif a[:1] == ["save"] and len(a) == 2:
        run(a[1], True)
    elif len(a) == 1:
        run(a[0], False)
    else:
        sys.exit(__doc__)
