"""Federation membership, the region hierarchy and write routing.

Two kinds of node:

* **Crawl nodes** (leaves) hold an index: the documents located in their region.
* **Aggregator nodes** (a province, a country) hold no documents. They list their
  child regions, and a search on them asks every child for results, live, each time.
  A child can itself be an aggregator, so Nederland → Noord-Brabant → Vught works.

The role is "crawl" or "aggregator". "gemeente", the crawl node's role before, is still
accepted (from GEOFED_ROLE and from peers that run an older version) and read as "crawl".

Membership uses a small gossip protocol: every node keeps a heartbeat counter
that it bumps each round, and pushes its view of all peers to a few random
peers. A peer is considered alive while its heartbeat keeps rising; there is
no central registry, so any node can join through any seed.

Gossip carries a digest of each peer, not its outline: an outline can be tens of
kilobytes, and a whole country of them would be megabytes every second. The digest
has the outline's version (a hash) and its bounding box; a node fetches the outline
itself (GET /federation/region/{id}) only when that version changes.
"""
from __future__ import annotations

import hashlib
import json
import random
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, cast

from .geo import BBox, Region

CRAWL, AGGREGATOR = "crawl", "aggregator"
ROLES = (CRAWL, AGGREGATOR)
OLD_ROLES = {"gemeente": CRAWL}  # names of before, still accepted


def role_of(role: str | None, has_children: bool = False) -> str:
    """A role as given (by GEOFED_ROLE or a peer) → "crawl" or "aggregator". Empty: an
    aggregator if it has children, else a crawl node. An unknown role is kept as it is."""
    if not role:
        return AGGREGATOR if has_children else CRAWL
    return OLD_ROLES.get(role, role)


@dataclass
class Peer:
    id: str
    url: str
    region: Region
    heartbeat: int = 0
    updated_at: float = 0.0  # local monotonic time the heartbeat last increased
    extent: BBox | None = None  # bbox of the data the peer actually holds
    doc_count: int = 0
    children: list[str] = field(default_factory=list[str])  # aggregators: ids of the regions below
    role: str = ""  # "crawl" (holds an index) or "aggregator"; "" = infer from children
    parent: str = ""  # the address of the aggregator this node asked to join ("" = none)
    region_v: str = ""  # the version of the peer's current outline (as gossip says)
    outline_v: str = ""  # the version of the outline held here ("" = only its bounding box so far)
    label: str = ""  # the region's name as gossip says, until the outline is here
    source: str = ""  # a node that told us about this peer: a second place to fetch the outline
    retry_at: float = 0.0  # fetching the outline failed: not again before this (monotonic)
    # a crawl node's index version: (when it started, in ms; writes since). It only goes up, also
    # over a restart; (0, 0) = not known. Result caches use it (see Node.search)
    index_v: tuple[int, int] = (0, 0)
    # the colours its operator set for its region and its results on the map ({"region": "#rrggbb",
    # "hit": …}, either may be missing: the theme's): an aggregator draws each region in its own
    colors: dict[str, str] = field(default_factory=dict[str, str])

    def newer_index(self, v: Iterable[int] | None) -> bool:
        """Take an index version from gossip or a push, if it is newer than the one known."""
        v = tuple(v or (0, 0))
        if len(v) == 2 and v > self.index_v:
            self.index_v = (int(v[0]), int(v[1]))
            return True
        return False

    def __post_init__(self) -> None:
        self.role = role_of(self.role, bool(self.children))
        if not self.region_v:  # made from a full outline
            self.region_v = self.outline_v = region_version(self.region.geojson)

    def set_region(self, region: Region) -> None:
        self.region = region
        self.region_v = self.outline_v = region_version(region.geojson)

    @property
    def outdated(self) -> bool:
        """Gossip knows a newer outline than the one held here."""
        return self.outline_v != self.region_v

    @property
    def is_leaf(self) -> bool:
        return self.role == CRAWL

    @property
    def name(self) -> str:
        """The region's display name, from its GeoJSON (falls back to the id)."""
        g = self.region.geojson or {}
        feats: list[dict[str, Any]] = g.get("features") or [g]
        own: str | None = next((props["name"] for f in feats
                                if (props := f.get("properties")) and props.get("name")), None)
        return (own if own and not self.outdated else None) or self.label or own or self.id

    def to_digest(self) -> dict[str, Any]:
        """What gossip carries: everything but the outline, whose size has no bound."""
        return {"id": self.id, "url": self.url, "heartbeat": self.heartbeat, "doc_count": self.doc_count,
                "extent": self.extent.to_list() if self.extent else None,
                "children": self.children, "role": self.role, "parent": self.parent,
                "name": self.name, "region_v": self.region_v, "bbox": self.region.bbox.to_list(),
                "index_v": list(self.index_v), "colors": self.colors}

    def to_dict(self) -> dict[str, Any]:
        return {**self.to_digest(), "region": self.region.geojson}

    def covers(self, b: BBox) -> bool:
        """Could this peer (or the regions below it) hold documents inside b?"""
        return self.region.intersects_bbox(b) or bool(self.extent and self.extent.intersects(b))


COLOR = re.compile(r"^#[0-9a-f]{6}$")


def peer_colors(raw: Any) -> dict[str, str]:
    """A peer's colours as gossip says them: only "region" and "hit", only as #rrggbb (they go
    into the page's map and styles)."""
    if not isinstance(raw, dict):
        return {}
    given = cast("dict[str, Any]", raw)
    return {k: v.lower() for k in ("region", "hit") if isinstance(v := given.get(k), str) and COLOR.match(v.lower())}


def region_version(geojson: dict[str, Any] | None) -> str:
    """A short hash of an outline: it changes when the outline (or its name) does."""
    raw = json.dumps(geojson, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


class Registry:
    def __init__(self, me: Peer, fail_after: float = 8.0):
        self.me = me
        self.me.updated_at = time.monotonic()
        # Start counting from the clock (milliseconds), not from 0: a restarted node must
        # count higher than before, or its peers ignore it as old news and think it is down.
        # One tick per gossip round never catches up with the clock, so this always holds.
        self.me.heartbeat = max(self.me.heartbeat, time.time_ns() // 1_000_000)
        self.peers: dict[str, Peer] = {me.id: me}
        self.fail_after = fail_after
        self.accept: Callable[[dict[str, Any]], bool] = lambda entry: True  # which gossip to believe (see domain.py)
        # which nodes the node at viewer (None: this one) keeps track of (see domain.py)
        self.scope: Callable[[str, str | None], bool] = lambda url, viewer=None: True
        self.hidden = False  # a node that is not set up yet keeps itself out of gossip

    # ---- membership ---------------------------------------------------
    def tick(self) -> None:
        self.me.heartbeat += 1
        self.me.updated_at = time.monotonic()

    def merge(self, entries: list[dict[str, Any]], source: str = "") -> None:
        """Gossip from a node at source: digests (an outline's version and bbox), or full entries
        with the outline itself (older nodes, tests)."""
        now = time.monotonic()
        for e in entries:
            if e["id"] == self.me.id or not self.accept(e) or not self.scope(e.get("url") or "", None):
                continue
            p = self.peers.get(e["id"])
            if p is None:
                if e.get("region"):
                    p = Peer(e["id"], e["url"], Region(e["region"]), e["heartbeat"], now)
                else:  # its bounding box until the outline is fetched
                    p = Peer(e["id"], e["url"], Region.from_bbox(BBox(*e["bbox"])), e["heartbeat"], now,
                             region_v=e.get("region_v") or "?", outline_v="")
                self.peers[p.id] = p
            elif e["heartbeat"] > p.heartbeat:
                p.heartbeat, p.updated_at, p.url = e["heartbeat"], now, e["url"]
                if e.get("region") and region_version(e["region"]) != p.outline_v:
                    p.set_region(Region(e["region"]))
                elif e.get("region_v") and e["region_v"] != p.region_v:
                    p.region_v, p.retry_at = e["region_v"], 0.0  # redrawn: fetch the new outline
                    if not p.outline_v and e.get("bbox"):
                        p.region = Region.from_bbox(BBox(*e["bbox"]))
            else:
                continue
            p.label = e.get("name") or p.label
            p.source = source or p.source
            p.extent = BBox(*e["extent"]) if e.get("extent") else None
            p.doc_count = e.get("doc_count", 0)
            p.children = list(e.get("children") or [])
            p.role = role_of(e.get("role"), bool(p.children))
            p.parent = e.get("parent") or ""
            p.newer_index(e.get("index_v"))
            p.colors = peer_colors(e.get("colors"))

    def is_alive(self, p: Peer) -> bool:
        return p.id == self.me.id or time.monotonic() - p.updated_at < self.fail_after

    def alive(self) -> list[Peer]:
        return [p for p in self.peers.values() if self.is_alive(p)]

    def snapshot(self, to: str | None = None) -> list[dict[str, Any]]:
        """What this node gossips: a digest of every peer it knows, or of those the node at
        `to` keeps track of (so the root does not send the whole country to every province)."""
        return [p.to_digest() for p in self.peers.values()
                if not (self.hidden and p is self.me) and (to is None or self.scope(p.url, to))]

    def outdated(self) -> list[Peer]:
        """Peers whose current outline is not here yet, and may be fetched now."""
        now = time.monotonic()
        return [p for p in self.peers.values() if p is not self.me and p.outdated and p.retry_at <= now]

    def gossip_targets(self, fanout: int = 3) -> list[Peer]:
        others = [p for p in self.peers.values() if p.id != self.me.id]
        return random.sample(others, min(fanout, len(others)))

    # ---- hierarchy ------------------------------------------------------
    def leaves(self) -> list[Peer]:
        return sorted((p for p in self.peers.values() if p.is_leaf), key=lambda p: p.id)

    def leaves_under(self, p: Peer, _seen: set[str] | None = None) -> list[str]:
        """Ids of the crawl nodes in p's subtree (p itself if it is one). Unknown children
        are skipped; a cycle in the configuration cannot loop forever."""
        seen: set[str] = _seen if _seen is not None else set()
        if p.id in seen:
            return []
        seen.add(p.id)
        if p.is_leaf:
            return [p.id]
        out: list[str] = []
        for c in p.children:
            if c in self.peers:
                out += self.leaves_under(self.peers[c], seen)
        return out

    # ---- which crawl node a location belongs to ------------------------
    def owner_for_point(self, lat: float, lon: float) -> Peer | None:
        """The crawl node whose region contains the point (the smallest, should outlines
        overlap), alive or not. None when no crawl node covers it: aggregators never store."""
        inside = [p for p in self.leaves() if p.region.contains(lat, lon)]
        return min(inside, key=lambda p: (p.region.area, p.id)) if inside else None
