"""Joining the federation: which aggregator this node hangs under.

A new node starts on its own. Its operator sets its region and then names its parent:
the aggregator directly above it (a province above a crawl node, Nederland above a
province). The node then gossips with the parent and tells everyone whom it asked:
the parent sees the request on its status page and adds the node as a child.

* Crawl nodes are the lowest level: nothing can hang under them, so a
  crawl node is never accepted as a parent.
* Aggregators can hang under aggregators, as deep as needed.
* Under a domain (GEOFED_DOMAIN) the parent follows from the name:
  vught.noord-brabant.geofed.nl hangs under noord-brabant.geofed.nl. The DNS record
  that put the node there is the permission, so the parent adds it by itself.

Saved as parent.json in the data dir.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

import httpx

if TYPE_CHECKING:
    from .node import Node


class MembershipError(ValueError):
    pass


def same_node(a: str, b: str) -> bool:
    """Do two addresses name the same node (ignoring case, a trailing slash, default ports)?"""
    def norm(u: str) -> tuple[str, str, int | None]:
        p = urlsplit((u or "").strip().rstrip("/"))
        port = p.port or {"http": 80, "https": 443}.get(p.scheme)
        return p.scheme, (p.hostname or "").lower(), port
    return bool(a and b) and norm(a) == norm(b)


class Membership:
    def __init__(self, node: Node, path: str | None):
        self.node = node
        self.path = Path(path) if path else None
        self.data: dict[str, Any] = {"parent": None}
        if self.path and self.path.exists():
            self.data.update(json.loads(self.path.read_text(encoding="utf-8")))
        self._publish()

    @property
    def derived(self) -> bool:
        return self.node.domain.enabled

    @property
    def parent_url(self) -> str | None:
        return self.node.domain.parent_url() if self.derived else self.data.get("parent")

    def _publish(self) -> None:
        self.node.registry.me.parent = self.parent_url or ""

    def _save(self) -> None:
        self._publish()
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data), encoding="utf-8")
        tmp.replace(self.path)

    async def ask(self, url: str) -> dict[str, Any]:
        """Who is at this address? Its id, name and role, from its own peer list."""
        try:
            r = await self.node.client.get(f"{url}/federation/peers", timeout=5)
            r.raise_for_status()
            j = cast(dict[str, Any], r.json())
            me: dict[str, Any] = next(p for p in j["peers"] if p["id"] == j["self"])
        except (httpx.HTTPError, ValueError, KeyError, StopIteration):
            raise MembershipError(f"op {url} antwoordt geen geofed-node")
        return me

    async def set_parent(self, url: str) -> dict[str, Any]:
        if self.derived:
            raise MembershipError("in een federatie met een domein volgt de bovenliggende node uit de naam")
        url = (url or "").strip().rstrip("/")
        if not re.match(r"^https?://[^/\s]+$", url):
            raise MembershipError("adres: bijvoorbeeld https://noord-brabant.example.nl (zonder pad)")
        if same_node(url, self.node.cfg.url):
            raise MembershipError("een node kan niet onder zichzelf hangen")
        them = await self.ask(url)
        if them.get("role") != "aggregator":
            raise MembershipError(f"{them.get('id')} is een crawl-node: dat is het laagste niveau, "
                                  "daaronder kunnen geen nodes hangen. Kies een aggregatie-node.")
        if them.get("id") == self.node.id:
            raise MembershipError(f"de node op {url} heeft dezelfde id als deze ({self.node.id})")
        self.data["parent"] = url
        self._save()
        return self.info()

    def clear(self) -> dict[str, Any]:
        if self.derived:
            raise MembershipError("in een federatie met een domein volgt de bovenliggende node uit de naam")
        self.data["parent"] = None
        self._save()
        return self.info()

    def info(self) -> dict[str, Any]:
        url = self.parent_url
        reg = self.node.registry
        p = next((x for x in reg.peers.values() if x is not reg.me and same_node(x.url, url or "")), None)
        state = ("none" if not url else "waiting" if p is None or not reg.is_alive(p)
                 else "member" if self.node.id in p.children else "requested")
        return {"url": url, "derived": self.derived, "state": state,
                "parent": {"id": p.id, "name": p.name, "alive": reg.is_alive(p), "role": p.role} if p else None}
