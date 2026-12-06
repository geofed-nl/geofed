"""One domain for the whole federation, with nested names that follow the tree:

    geofed.nl                        the root (Nederland)
    noord-brabant.geofed.nl          a region below it
    vught.noord-brabant.geofed.nl    a crawl node below that (f.i. Vught)

GEOFED_DOMAIN is the federation's domain. Whoever controls its DNS decides who runs
which name, so the domain is the anchor of trust:

* a parent calls each child at <child id>.<its own name>, never at an address that
  gossip or anyone else supplies, so nobody can take over a crawl node by claiming its id;
* gossip is only taken from nodes whose address lies under the domain and whose first
  name label is their id (or the root, at the domain itself).

The names also give the tree, so gossip stays near each node: a node knows (and is told
about) itself, the nodes below it, its parent and its parent's other children. The root
knows everyone. A crawl node does not carry the whole country in every gossip message.

Without GEOFED_DOMAIN (a test setup on one machine) addresses come from gossip and
from the child list, as before.
"""
from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit


class DomainError(ValueError):
    pass


class Domain:
    def __init__(self, base: str | None, own_url: str, own_id: str):
        self.base = (base or "").strip().lower().strip(".") or None
        parts = urlsplit(own_url)
        self.scheme = parts.scheme or "https"
        self.host = (parts.hostname or "").lower()
        self.port = parts.port
        if self.base and not self.name_ok(self.host, own_id):
            raise DomainError(
                f"GEOFED_URL {own_url!r} does not fit GEOFED_DOMAIN {self.base!r}: node {own_id!r} must be at "
                f"{self.base} (the root) or at {own_id}.<its parent's name>, e.g. {own_id}.{self.base}")

    @property
    def enabled(self) -> bool:
        return self.base is not None

    def name_ok(self, host: str, node_id: str) -> bool:
        """Is this the right kind of name for this node: the domain itself (the root),
        or a name under it whose first label is the node's id? Without a domain any name is."""
        base = self.base
        if base is None:
            return True
        host = (host or "").lower()
        if host == base:
            return True
        return host.endswith("." + base) and host.split(".", 1)[0] == node_id

    def child_url(self, child_id: str) -> str:
        """Where a child lives: one label below this node's own name."""
        port = f":{self.port}" if self.port else ""
        return f"{self.scheme}://{child_id}.{self.host}{port}"

    def parent_url(self) -> str | None:
        """Where this node's parent lives: its own name minus the first label (none for the root)."""
        if not self.enabled or self.host == self.base:
            return None
        port = f":{self.port}" if self.port else ""
        return f"{self.scheme}://{self.host.split('.', 1)[1]}{port}"

    def is_child_url(self, url: str, child_id: str) -> bool:
        """Is this address exactly one name below this node, with the child's id as that name?"""
        p = urlsplit(url or "")
        return (p.scheme == self.scheme and (p.hostname or "").lower() == f"{child_id}.{self.host}"
                and p.port == self.port)

    def in_scope(self, url: str, viewer: str | None = None) -> bool:
        """Is the node at url one the node at viewer (default: this node) keeps track of: the
        viewer itself, a node below it, its parent or a sibling? The root sees the whole tree;
        without a domain every node sees every other, as before."""
        if not self.enabled:
            return True
        me = (urlsplit(viewer).hostname or "").lower() if viewer else self.host
        host = (urlsplit(url or "").hostname or "").lower()
        if me == self.base:
            return True  # the root
        parent = me.split(".", 1)[1] if "." in me else ""
        return (host == me or host.endswith("." + me)          # itself and its subtree
                or host == parent                              # its parent
                or (host.split(".", 1)[1] if "." in host else "") == parent)  # a sibling

    def accepts(self, entry: dict[str, Any]) -> bool:
        """Gossip about a node is believed only if its address fits the domain."""
        if not self.enabled:
            return True
        parts = urlsplit(entry.get("url") or "")
        return parts.scheme == self.scheme and self.name_ok(parts.hostname or "", entry.get("id", ""))
