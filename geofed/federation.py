"""Federation membership, the region hierarchy and write routing.

Two kinds of node:

* **Gemeente nodes** (leaves) hold an index: the documents located in their region.
* **Aggregator nodes** (a province, a country) hold no documents. They list their
  child regions, and a search on them asks every child for results, live, each time.
  A child can itself be an aggregator, so Nederland → Noord-Brabant → Vught works.

Membership uses a small gossip protocol: every node keeps a heartbeat counter
that it bumps each round, and pushes its view of all peers to a few random
peers. A peer is considered alive while its heartbeat keeps rising; there is
no central registry, so any node can join through any seed.
"""
from __future__ import annotations

import random
import time
from dataclasses import dataclass, field

from .geo import BBox, Region


@dataclass
class Peer:
    id: str
    url: str
    region: Region
    heartbeat: int = 0
    updated_at: float = 0.0  # local monotonic time the heartbeat last increased
    extent: BBox | None = None  # bbox of the data the peer actually holds
    doc_count: int = 0
    children: list[str] = field(default_factory=list)  # aggregators: ids of the regions below
    role: str = ""  # "gemeente" (holds an index) or "aggregator"; "" = infer from children
    parent: str = ""  # the address of the aggregator this node asked to join ("" = none)

    def __post_init__(self) -> None:
        self.role = self.role or ("aggregator" if self.children else "gemeente")

    @property
    def is_leaf(self) -> bool:
        return self.role == "gemeente"

    @property
    def name(self) -> str:
        """The region's display name, from its GeoJSON (falls back to the id)."""
        g = self.region.geojson or {}
        feats = g.get("features") or [g]
        return next((f.get("properties", {}).get("name") for f in feats
                     if (f.get("properties") or {}).get("name")), self.id)

    def to_dict(self) -> dict:
        return {"id": self.id, "url": self.url, "region": self.region.geojson,
                "heartbeat": self.heartbeat, "doc_count": self.doc_count,
                "extent": self.extent.to_list() if self.extent else None,
                "children": self.children, "role": self.role, "parent": self.parent}

    def covers(self, b: BBox) -> bool:
        """Could this peer (or the regions below it) hold documents inside b?"""
        return self.region.intersects_bbox(b) or bool(self.extent and self.extent.intersects(b))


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
        self.accept = lambda entry: True  # which gossip to believe (see domain.py)
        self.hidden = False  # a node that is not set up yet keeps itself out of gossip

    # ---- membership ---------------------------------------------------
    def tick(self) -> None:
        self.me.heartbeat += 1
        self.me.updated_at = time.monotonic()

    def merge(self, entries: list[dict]) -> None:
        now = time.monotonic()
        for e in entries:
            if e["id"] == self.me.id or not self.accept(e):
                continue
            p = self.peers.get(e["id"])
            if p is None:
                p = Peer(e["id"], e["url"], Region(e["region"]), e["heartbeat"], now)
                self.peers[p.id] = p
            elif e["heartbeat"] > p.heartbeat:
                p.heartbeat, p.updated_at, p.url = e["heartbeat"], now, e["url"]
                if e["region"] != p.region.geojson:
                    p.region = Region(e["region"])
            else:
                continue
            p.extent = BBox(*e["extent"]) if e.get("extent") else None
            p.doc_count = e.get("doc_count", 0)
            p.children = list(e.get("children") or [])
            p.role = e.get("role") or ("aggregator" if p.children else "gemeente")
            p.parent = e.get("parent") or ""

    def is_alive(self, p: Peer) -> bool:
        return p.id == self.me.id or time.monotonic() - p.updated_at < self.fail_after

    def alive(self) -> list[Peer]:
        return [p for p in self.peers.values() if self.is_alive(p)]

    def snapshot(self) -> list[dict]:
        return [p.to_dict() for p in self.peers.values() if not (self.hidden and p is self.me)]

    def gossip_targets(self, fanout: int = 3) -> list[Peer]:
        others = [p for p in self.peers.values() if p.id != self.me.id]
        return random.sample(others, min(fanout, len(others)))

    # ---- hierarchy ------------------------------------------------------
    def leaves(self) -> list[Peer]:
        return sorted((p for p in self.peers.values() if p.is_leaf), key=lambda p: p.id)

    def leaves_under(self, p: Peer, _seen: set[str] | None = None) -> list[str]:
        """Ids of the gemeente nodes in p's subtree (p itself if it is one). Unknown children
        are skipped; a cycle in the configuration cannot loop forever."""
        seen = _seen if _seen is not None else set()
        if p.id in seen:
            return []
        seen.add(p.id)
        if p.is_leaf:
            return [p.id]
        out = []
        for c in p.children:
            if c in self.peers:
                out += self.leaves_under(self.peers[c], seen)
        return out

    # ---- which gemeente a location belongs to ---------------------------
    def owner_for_point(self, lat: float, lon: float) -> Peer | None:
        """The gemeente whose region contains the point (the smallest, should outlines
        overlap), alive or not. None when no gemeente covers it: aggregators never store."""
        inside = [p for p in self.leaves() if p.region.contains(lat, lon)]
        return min(inside, key=lambda p: (p.region.area, p.id)) if inside else None
