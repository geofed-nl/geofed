"""The child regions of an aggregator node, editable at runtime.

Each entry is a region directly below this one: a gemeente, or another aggregator.
The list is saved in the aggregator's data dir (children.json); GEOFED_CHILDREN only
seeds it the first time. A child's address normally comes from gossip; an entry can
also carry a URL, so a child that has not joined the gossip yet can still be asked.
Removing a child only takes it out of this list: the child node and its data stay.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from pydantic import BaseModel, Field

ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


class ChildIn(BaseModel):
    id: str = Field(min_length=1, max_length=63)
    name: str = Field("", max_length=120)
    url: str | None = Field(None, max_length=300)


class ChildError(ValueError):
    pass


def default_name(cid: str) -> str:
    """'sint-michielsgestel' → 'Gemeente Sint-Michielsgestel' (until the node tells its own name)."""
    special = {"s-hertogenbosch": "'s-Hertogenbosch"}
    return "Gemeente " + special.get(cid, "-".join(w.capitalize() for w in cid.split("-")))


class ChildManager:
    def __init__(self, node, path: str | None, initial: list[str]):
        self.node = node
        self.path = Path(path) if path else None
        self.entries: dict[str, dict] = {}
        if self.path and self.path.exists():
            for e in json.loads(self.path.read_text(encoding="utf-8")):
                self.entries[e["id"]] = e
        else:
            for cid in initial:
                self.entries[cid] = {"id": cid, "name": "", "url": None, "added": time.time()}
            self.save()
        self._publish()

    @property
    def ids(self) -> list[str]:
        return list(self.entries)

    def _publish(self) -> None:
        # gossip carries the new list to every node, so searches elsewhere see it too
        self.node.registry.me.children = self.ids

    def save(self) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(list(self.entries.values()), ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.path)

    def url_of(self, cid: str) -> str | None:
        """Where to reach a child. In a federation with a domain: always one name below this
        node (vught.noord-brabant.geofed.nl), whatever anyone claims. Otherwise its gossiped
        address, else the URL configured here."""
        if self.node.domain.enabled:
            return self.node.domain.child_url(cid)
        p = self.node.registry.peers.get(cid)
        return p.url if p else (self.entries.get(cid) or {}).get("url")

    def name_of(self, cid: str) -> str:
        e = self.entries.get(cid) or {}
        p = self.node.registry.peers.get(cid)
        return e.get("name") or (p.name if p and p.name != cid else default_name(cid))

    def upsert(self, body: ChildIn) -> dict:
        cid = body.id.strip().lower()
        if not ID.match(cid):
            raise ChildError("id: lowercase letters, digits and hyphens, e.g. 'sint-michielsgestel'")
        if cid == self.node.id:
            raise ChildError("a region cannot be its own child")
        reg = self.node.registry
        if cid in reg.peers and self.node.id in reg.leaves_under(reg.peers[cid]) + _all_below(reg, cid):
            raise ChildError(f"{cid!r} lies above {self.node.id!r}; that would make a loop")
        url = (body.url or "").strip().rstrip("/") or None
        if self.node.domain.enabled:
            url = None  # the address follows from the name: <id>.<this node's name>
        if url and not re.match(r"^https?://", url):
            raise ChildError("url must start with http:// or https://")
        old = self.entries.get(cid, {})
        self.entries[cid] = {"id": cid, "name": body.name.strip(), "url": url,
                             "added": old.get("added", time.time())}
        self.save()
        self._publish()
        return self.entries[cid]

    def remove(self, cid: str) -> dict:
        e = self.entries.pop(cid)  # KeyError → 404
        self.save()
        self._publish()
        return e


def _all_below(reg, cid: str, seen: set[str] | None = None) -> list[str]:
    """Every region id below cid (aggregators included), to refuse loops."""
    seen = seen if seen is not None else set()
    p = reg.peers.get(cid)
    out = []
    for c in (p.children if p else []):
        if c not in seen:
            seen.add(c)
            out += [c] + _all_below(reg, c, seen)
    return out
