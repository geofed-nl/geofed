"""What the operator sees about the node itself (GET /admin/system): the software and its
versions, where and how it stores, the process, the searches since it started, the
federation and the crawls. Read when asked; nothing here is kept or sent anywhere."""
from __future__ import annotations

import os
import platform
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
from importlib import metadata
from pathlib import Path
from collections.abc import Collection
from typing import TYPE_CHECKING, Any

from . import __version__

if TYPE_CHECKING:
    from .node import Node

LIBRARIES = ("fastapi", "starlette", "uvicorn", "httpx", "pydantic", "snowballstemmer")
ROOT = Path(__file__).resolve().parent.parent


def commit() -> str | None:
    """The commit this code is from: GEOFED_COMMIT (set when the image is built), else asked
    of git when running from a checkout."""
    if os.environ.get("GEOFED_COMMIT"):
        return os.environ["GEOFED_COMMIT"][:12]
    if not (ROOT / ".git").exists():
        return None
    try:
        out = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--short=12", "HEAD"],
                             capture_output=True, text=True, timeout=2)
        return out.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def software() -> dict[str, Any]:
    libs: dict[str, str | None] = {}
    for name in LIBRARIES:
        try:
            libs[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            libs[name] = None
    return {"geofed": __version__, "commit": commit(), "python": platform.python_version(),
            "sqlite": sqlite3.sqlite_version, "platform": f"{platform.system()} {platform.machine()}",
            "libraries": libs}


def memory_mb() -> float | None:
    """Resident memory of this process (Linux: /proc; elsewhere the peak instead)."""
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return round(int(line.split()[1]) / 1024, 1)
    except OSError:
        pass
    try:
        import resource
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return round(peak / (1024 * 1024 if sys.platform == "darwin" else 1024), 1)
    except (ImportError, OSError):
        return None


def files(data_dir: str | None) -> list[dict[str, Any]]:
    if not data_dir or not os.path.isdir(data_dir):
        return []
    out: list[dict[str, Any]] = []
    for e in os.scandir(data_dir):
        if e.is_file():
            out.append({"name": e.name, "bytes": e.stat().st_size})
    return sorted(out, key=lambda f: -f["bytes"])


def percentile(values: Collection[float], p: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    return round(s[min(len(s) - 1, int(p * len(s)))], 1)


def info(node: Node) -> dict[str, Any]:
    cfg = node.cfg
    t = os.times()
    took = list(node.took)
    data_files = files(cfg.data_dir)
    out: dict[str, Any] = {
        "software": software(),
        "node": {"id": node.id, "role": cfg.role, "url": cfg.url, "domain": cfg.domain},
        "storage": {"index": "none" if not node.is_leaf else cfg.index_backend, "data_dir": cfg.data_dir,
                    "files": data_files, "bytes": sum(f["bytes"] for f in data_files),
                    "documents": node.index.count({node.id}) if node.is_leaf else 0},
        "process": {"pid": os.getpid(), "uptime_s": round(time.time() - node.started),
                    "memory_mb": memory_mb(), "cpu_s": round(t.user + t.system, 1),
                    "threads": threading.active_count()},
        "search": {**{k: node.counts.get(k, 0) for k in ("searches", "cached", "not_modified", "partial")},
                   "median_ms": round(statistics.median(took), 1) if took else None,
                   "p95_ms": percentile(took, 0.95), "measured": len(took),
                   "cache": {"entries": node.cached_results, "size": cfg.result_cache,
                             "ttl_s": node.RESULT_TTL}},
        "federation": {"peers": len(node.registry.peers), "alive": len(node.registry.alive()),
                       "gossip_interval_s": cfg.gossip_interval, "timeout_s": cfg.timeout,
                       "children": [{"id": c, "p95_ms": round(p * 1000, 1) if (p := node.latency.p95(c)) else None}
                                    for c in node.children.ids]},
    }
    if node.is_leaf:
        pages = node.sites.db.run(lambda db: db.execute("SELECT count(*) FROM pages").fetchone()[0])
        out["crawl"] = {"sites": len(node.sites.sites), "running": sorted(node.sites.running),
                        "pages": pages, "user_agent": node.settings.user_agent()}
    return out

