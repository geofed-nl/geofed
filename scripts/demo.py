"""Start a small Dutch federation on localhost:

    nederland (:8001)            aggregator: asks Noord-Brabant
    └─ noord-brabant (:8002)     aggregator: asks its crawl nodes
       ├─ s-hertogenbosch (:8003)  crawl node: holds an index
       └─ vught (:8004)            crawl node: holds an index

    python scripts/demo.py --keep --data ./data   # keep documents and site lists between runs
    python scripts/demo.py                        # start, show the tree, run a query, stop
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent.parent
# (node id, port, child regions). Only nodes without children (crawl nodes) store documents.
# Noord-Brabant also lists crawl nodes that are not running yet: they show as offline on
# its status page until someone starts them. After the first run the province keeps its own
# list (data/noord-brabant/children.json), edited on the status page.
PLANNED = ["boxtel", "sint-michielsgestel", "heusden", "oisterwijk", "tilburg", "eindhoven",
           "breda", "helmond", "oss"]
NODES: list[tuple[str, int, list[str]]] = [("nederland", 8001, ["noord-brabant"]),
         ("noord-brabant", 8002, ["s-hertogenbosch", "vught", *PLANNED]),
         ("s-hertogenbosch", 8003, []),
         ("vught", 8004, [])]


def start_cluster(data_root: str) -> dict[str, subprocess.Popen[bytes]]:
    procs: dict[str, subprocess.Popen[bytes]] = {}
    seed = f"http://127.0.0.1:{NODES[0][1]}"
    for name, port, children in NODES:
        env = {**os.environ, "GEOFED_NODE_ID": name, "GEOFED_URL": f"http://127.0.0.1:{port}",
               "GEOFED_REGION": str(ROOT / "regions" / f"{name}.geojson"),
               "GEOFED_CHILDREN": ",".join(children),
               "GEOFED_SEEDS": seed, "GEOFED_DATA_DIR": f"{data_root}/{name}",
               "GEOFED_CRAWL_CONFIG": str(ROOT / "crawl" / "vught.json"),  # crawl settings for manual sites
               "GEOFED_LOG": "WARNING", "PYTHONPATH": str(ROOT)}
        procs[name] = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "geofed.server:app", "--port", str(port),
             "--log-level", "warning"], env=env, cwd=ROOT)
    return procs


def wait_converged(n: int, timeout: float = 20) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if all(httpx.get(f"http://127.0.0.1:{p}/health").json()["peers_alive"] == n
                   for _, p, _ in NODES):
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.3)
    raise RuntimeError("cluster did not converge")


def main() -> None:
    keep = "--keep" in sys.argv
    data = sys.argv[sys.argv.index("--data") + 1] if "--data" in sys.argv else None
    root = str(Path(data).resolve()) if data else tempfile.mkdtemp(prefix="geofed-")
    print("node data in", root)
    procs = start_cluster(root)
    try:
        wait_converged(len(NODES))
        for name, port, _ in NODES:
            h = httpx.get(f"http://127.0.0.1:{port}/health").json()
            what = f"asks {', '.join(h['children'])}" if h["children"] else f"{h['docs']} documents"
            print(f"  {name:<16} :{port}  {h['type']:<10}  {what}")
        def q(port: int, **p: Any) -> dict[str, Any]:
            return httpx.get(f"http://127.0.0.1:{port}/search", params=p, timeout=10).json()
        for name, port, _ in NODES:
            r = q(port, q="kerst", k=3)
            print(f"\n'kerst' on {name}: {len(r['hits'])} hits in {r['took_ms']} ms, "
                  f"asked {sorted(r['nodes'])}, partial={r['partial']}")
            for h in r["hits"]:
                print(f"    {h['score']:7.3f}  {h['title'][:60]:<60} {h['owner']}")
        if keep:
            print("\nfederation running — http://127.0.0.1:8001 (Nederland) … :8004 (Vught)  (Ctrl+C to stop)")
            while True:
                time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        for p in procs.values():
            if p.poll() is None:
                p.terminate()


if __name__ == "__main__":
    main()
