"""The crawl list of a crawl node: one list of websites, crawled by the node itself.

Every entry is the same kind of thing, however it got there: added on the Sites page,
imported once from the crawl config's seeds (GEOFED_CRAWL_CONFIG and its .seeds.json,
when the config's "name" is this node), or created for a website whose documents
arrived from the command-line crawler. After that the list is what counts: the config
is not read again, and every entry can be edited, crawled and removed in the same way.

An entry is either
* local (default, "Lokale website"): the whole website is crawled and every page
  belongs to this node's region, placed at the site's pin or address, else the whole region;
* general (local false, "Algemene website", e.g. nos.nl): the website is not crawled.
  Only articles found for the region's place names in its news sitemap, its feeds and
  an optional section page (the entry's scope) are fetched (crawler/lookup.py), and kept
  if they are about the region (places.py), at region level.

No crawl ever leaves its website. Links from local websites to other websites are
collected as suggestions, which the operator can add to the list or dismiss.

Removing an entry deletes its documents and keeps the site out (also out of
command-line crawls) until it is added again or allowed again.

OpenStreetMap (osm.py, import_osm): the places in the region that link to a website. An
entry gets the places that link to it ("osm_places"); a website not in the list yet becomes
a suggestion carrying them, and adding it carries them over. Contact details and opening
hours come from two sources: the crawl (the website itself) and OSM. The crawl's win; OSM's
fill the gaps, and where they differ both are shown (contact_of).

The list is kept in the node database (nodedb.py: node.sqlite in the folder of
GEOFED_SITES_FILE, default <GEOFED_DATA_DIR>/sites.json). A sites.json found there is taken
over when the node starts (renamed to sites.json.imported); stored() gives the list in the
same shape, e.g. for a backup.
Crawl settings come from the "crawl" section of GEOFED_CRAWL_CONFIG if set.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sqlite3
import time
import uuid
from collections import Counter
from collections.abc import Iterable, Mapping
from pathlib import Path
from urllib.parse import urlsplit
from typing import TYPE_CHECKING, Any, Callable, cast

import httpx
from pydantic import AliasChoices, BaseModel, Field

from .osm import contact_of_tags
from .sitetypes import MAIN_KEYS, TypeError_, clean, clean_osm, clean_tags, crawl_profiles, from_tags, known, profile
from .crawler.lookup import candidates
from .crawler.crawl import Crawler
from .nodedb import NodeDB, dumps, imported
from .crawler.state import CrawlState, CrawlStore
from .crawler.discover import SiteSeed
from .crawler.extract import normalize_url
from .crawler.geoparse import Gazetteer, PinnedPlacer, PlaceListPlacer

if TYPE_CHECKING:
    from .osm import Place
    from .crawler.crawl import CrawlStats
    from .geo import Region
    from .index import Doc
    from .node import Node

log = logging.getLogger("geofed.sites")

DEFAULT_CRAWL: dict[str, Any] = {
    "max_sites": 1, "max_pages_per_site": 50, "max_depth": 3,
    "min_relevance": 1, "per_host_delay_s": 1.0, "concurrency": 4,
    "timeout_s": 15, "max_bytes": 2_000_000, "user_agent": "geofed-crawler/0.1", "skip_hosts": [],
}


# links to these are everywhere and never a website of the region: not suggested
NOT_SUGGESTED = ("facebook.com", "instagram.com", "twitter.com", "x.com", "linkedin.com", "youtube.com",
                 "youtu.be", "tiktok.com", "pinterest.com", "whatsapp.com", "google.com", "goo.gl", "apple.com",
                 "microsoft.com", "wikipedia.org", "wikimedia.org", "openstreetmap.org", "list-manage.com",
                 "mailchimp.com", "wordpress.org", "wordpress.com", "w3.org", "schema.org", "cloudflare.com",
                 "vimeo.com", "spotify.com", "flickr.com", "t.me", "threads.net", "bsky.app")


class SiteIn(BaseModel):
    url: str
    name: str = ""
    lat: float | None = Field(default=None, ge=-90, le=90)
    lon: float | None = Field(default=None, ge=-180, le=180)
    max_pages: int | None = Field(default=None, ge=1, le=5000)
    scope: str | None = None   # only crawl paths under this prefix, e.g. /nieuws
    local: bool = True         # False: a general website (nos.nl): only articles about this region
    # what it is, as OpenStreetMap says (sitetypes.py): its object and tags ("amenity=doctors; …" too)
    osm: str | None = None     # node/123, way/…, relation/… or its openstreetmap.org link
    tags: dict[str, str] | str = {}
    # crawl profiles set by hand: website, business, news, events; none: they follow from the
    # tags. "types" is the old name (older keys are still read, sitetypes.OLD).
    profiles: list[str] = Field(default=[], validation_alias=AliasChoices("profiles", "types"))
    crawl: bool = True         # start crawling right away


class SiteEdit(BaseModel):
    """Change an entry; fields left out stay as they are. lat/lon null: back to the centre."""
    name: str | None = None
    local: bool | None = None
    osm: str | None = None
    tags: dict[str, str] | str | None = None
    profiles: list[str] | None = Field(default=None, validation_alias=AliasChoices("profiles", "types"))
    max_pages: int | None = Field(default=None, ge=1, le=5000)
    scope: str | None = None
    lat: float | None = Field(default=None, ge=-90, le=90)
    lon: float | None = Field(default=None, ge=-180, le=180)


class ProposalIn(BaseModel):
    """A website a visitor proposes (public): only listed for the operator, never fetched."""
    url: str = Field(max_length=300)
    name: str = Field("", max_length=120)
    note: str = Field("", max_length=500)
    website: str = Field("", max_length=300)  # a hidden field: people leave it empty, form-filling bots do not


PROPOSALS_PER_HOUR = 30   # new proposals accepted per hour, from everyone together
PROPOSALS_WAITING = 200   # proposals at most waiting for the operator
PROPOSAL_NOTES = 5        # the last notes kept per website


class Busy(Exception):
    """Too many proposals just now: try again later."""


# why a suggestion was dismissed (the operator picks one; the labels are dismiss.reason.<code>
# in the locale files). "other" needs a note.
DISMISS_REASONS = ("broad", "brand", "elsewhere", "platform", "webmaker", "cookies", "cdn",
                   "dead", "duplicate", "other")


class SiteError(ValueError):
    pass


def _crawl_config() -> dict[str, Any]:
    path = os.environ.get("GEOFED_CRAWL_CONFIG")
    return json.loads(Path(path).read_text(encoding="utf-8")) if path and Path(path).exists() else {}


def crawl_settings() -> dict[str, Any]:
    return {**DEFAULT_CRAWL, **_crawl_config().get("crawl", {})}


def config_seeds() -> list[dict[str, Any]]:
    """The seed sites of the crawl config: its "seeds" list and the discovered .seeds.json."""
    path = os.environ.get("GEOFED_CRAWL_CONFIG")
    out = list(_crawl_config().get("seeds", []))
    seeds_file = Path(path).with_suffix(".seeds.json") if path else None
    if seeds_file and seeds_file.exists():
        out += json.loads(seeds_file.read_text(encoding="utf-8"))
    return out


def host_of(url: str | None) -> str:
    h = (urlsplit(url or "").hostname or "").lower()
    return h[4:] if h.startswith("www.") else h


def venue_gazetteer(region: Region, node_id: str | None = None) -> Gazetteer | None:
    """The crawl config's place names and postcodes, if that config is about this region
    (its "name" is this node, or its region file is this region): used to place pages of
    regional sites and to drop events whose venue is elsewhere."""
    cfg = _crawl_config()
    if not cfg.get("gazetteer"):
        return None
    if not (node_id and cfg.get("name") == node_id):  # the outline may have been edited since
        rf = cfg.get("region_file")
        if not rf or not Path(rf).exists() or json.loads(Path(rf).read_text(encoding="utf-8")) != region.geojson:
            return None
    return Gazetteer(cfg["gazetteer"], region)


def name_gazetteer(node: Node) -> Gazetteer:
    """Without a crawl config for this node: its region's own name (without "Gemeente ") as the
    only place name, so a page about the region can still be told from one that is not."""
    name = node.registry.me.name
    for prefix in ("Gemeente ", "gemeente "):
        name = name.removeprefix(prefix)
    # recognised by name only: a page that names the region is about it, but that gives no position
    return Gazetteer({"places": {name: None}}, node.cfg.region)


EVIDENCE = ("geo:jsonld", "geo:postcode")  # a page that says where it is (coordinates, postcode)
# (a postal address the crawler found on the site is stronger still: see "address" on an entry)
AREA_VERSION = 1  # sites.json written since locations are only set from clear evidence



def tags_of(d: Doc) -> list[str]:
    tags: list[str] = d.data.get("tags") or []
    return tags


def name_of(url: str) -> str:
    """The host as written, www. included."""
    return (urlsplit(url).hostname or url).lower()


def why_nothing(s: dict[str, Any], stats: CrawlStats) -> str:
    """Why a crawl fetched no page at all, from what went wrong most often."""
    host = name_of(s["url"])
    tried = list(stats.other_name.values())
    also = f" Ook {name_of(tried[0])} lukt niet." if tried else ""
    if not stats.failures:
        return "Geen pagina's opgehaald: site onbereikbaar of geen HTML."
    reason = stats.failures.most_common(1)[0][0]
    status = reason[5:] if reason.startswith("http ") else ""
    if reason == "cloudflare":
        return ("De beveiliging van de site (Cloudflare) houdt de crawler tegen: de pagina's geven HTTP 403 "
                "met een controle die alleen een browser doorstaat. robots.txt staat de crawler wel toe. "
                "Alleen de beheerder van de site kan hem toelaten.")
    if status in ("401", "403"):
        return (f"De website weigert de crawler (HTTP {status} op de pagina's): de beveiliging van de site "
                "blokkeert hem. robots.txt staat hem wel toe. Alleen de beheerder van de site kan de crawler toelaten.")
    if status == "429":
        return "De website vraagt de crawler te wachten (HTTP 429, te veel verzoeken). De volgende ronde probeert hij het opnieuw."
    if status.startswith("5"):
        return f"De server van de site geeft een fout (HTTP {status}). Waarschijnlijk tijdelijk: de volgende ronde probeert hij het opnieuw."
    if status in ("404", "410"):
        return f"De startpagina bestaat niet (HTTP {status}). Klopt het adres nog?"
    if status:
        return f"De site geeft HTTP {status} in plaats van een pagina."
    return {
        "dns": f"De domeinnaam {host} bestaat niet (meer): de site is opgeheven of het adres klopt niet.{also}",
        "tls-name": f"Het certificaat van de site hoort niet bij {host}, dus een veilige verbinding lukt niet.{also}",
        "tls": "Het certificaat van de site is ongeldig (verlopen of niet vertrouwd): een veilige verbinding lukt niet.",
        "timeout": "De site antwoordt niet op tijd.",
        "connect": "Geen verbinding met de site: de server antwoordt niet.",
        "dropped": "De server van de site verbreekt de verbinding zonder antwoord. Misschien tijdelijk: de volgende ronde probeert hij het opnieuw.",
        "not html": "De startpagina is geen HTML-pagina.",
    }.get(reason, "Geen pagina's opgehaald: site onbereikbaar of geen HTML.")

class SiteManager:
    def __init__(self, node: "Node", path: str | None, crawl_cfg: dict[str, Any] | None = None,
                 client_factory: Callable[[], httpx.AsyncClient] | None = None, parallel: int = 2):
        self.node = node
        self.path = Path(path) if path else None
        self.crawl_cfg = {**crawl_settings(), **(crawl_cfg or {})}  # overrides on top of defaults
        self.client_factory = client_factory
        self.sites: dict[str, dict[str, Any]] = {}
        self.excluded: list[dict[str, Any]] = []          # removed sites: {url, host, scope, name, at}
        self.suggestions: dict[str, dict[str, Any]] = {}  # websites linked from local sites: host -> {url, n, from, at}
        self.dismissed: dict[str, dict[str, Any]] = {}  # suggestions turned down: host -> {reason, note, at}
        self.config_imported = False            # the config's seeds are copied into the list once
        self.area_version = AREA_VERSION
        self.osm_import: dict[str, Any] | None = None  # what the last OpenStreetMap import found
        self.doc_site: dict[str, str] = {}      # document id → site id
        self.running: dict[str, Crawler] = {}
        self.tasks: dict[str, asyncio.Task[None]] = {}
        self._sem = asyncio.Semaphore(parallel)
        # the list and what each website's crawls found (pages, validators, documents): the node
        # database, node.sqlite next to sites.json
        self.db = NodeDB.beside(self.path)
        self.crawl_store = CrawlStore(db=self.db)
        self._written: dict[str, Any] = {"sites": {}, "docs": {}, "excluded": None, "suggestions": {},
                               "dismissed": {}, "meta": {}}  # what the database holds
        if self.path and self.path.exists():  # a sites.json: taken over
            raw: Any = json.loads(self.path.read_text(encoding="utf-8"))
            # older files: just the list of manual sites
            data: dict[str, Any] = {"sites": raw} if isinstance(raw, list) else raw
            self.db.transaction(lambda db: [db.execute(f"DELETE FROM {t}") for t in
                                            ("sites", "site_docs", "excluded", "suggestions", "dismissed")])
            self._take(data)
            for s in self.sites.values():
                if "crawl_state" in s:  # from when sites.json held them
                    self._crawl_state(s)
            self._save()
            self.db.flush()
            imported(self.path)
        elif self.path:
            data = self.stored()
            # entries from before OSM tags: converted by _take, then written once in the new shape
            old = {x["id"] for x in data["sites"] if "types" in x}
            old_excluded = any("types" in e for e in data["excluded"])
            self._take(data)
            self._written = self._snapshot()
            if old or old_excluded:
                for sid in old:
                    self._written["sites"].pop(sid, None)
                if old_excluded:
                    self._written["excluded"] = None
                self._save()

    def _take(self, data: dict[str, Any]) -> None:
        """The list as stored (sites.json's shape) → this manager's state."""
        sites = data.get("sites", [])
        # files from before the single list: config seeds were in it already
        self.config_imported = data.get("config_imported", any(s.get("source") == "config" for s in sites))
        for s in sites:
            if s.get("state") in ("queued", "crawling"):
                s["state"] = "interrupted"
            _from_types(s)
            s.pop("source", None)
            s.setdefault("local", True)
            s.setdefault("host", host_of(s["url"]))
            self.sites[s["id"]] = s
            for d in s.get("doc_ids", []):
                self.doc_site[d] = s["id"]
        self.excluded = [_from_types({k: v for k, v in e.items() if k != "source"}) for e in data.get("excluded", [])]
        self.area_version = data.get("area_version", 0)
        self.osm_import = data.get("osm_import")
        self.suggestions = data.get("suggestions", {})
        dismissed: list[str] | dict[str, dict[str, Any]] = data.get("dismissed", {})  # a list: before the reasons
        self.dismissed = {h: {} for h in dismissed} if isinstance(dismissed, list) else dict(dismissed)

    def stored(self) -> dict[str, Any]:
        """The list as the database holds it, in the shape sites.json had."""
        def read(db: sqlite3.Connection) -> dict[str, Any]:
            docs: dict[str, list[str]] = {}
            for site, doc in db.execute("SELECT site, doc FROM site_docs ORDER BY rowid"):
                docs.setdefault(site, []).append(doc)
            sites: list[dict[str, Any]] = []
            for sid, value in db.execute("SELECT id, value FROM sites ORDER BY rowid"):
                s = json.loads(value)
                s["doc_ids"] = docs.get(sid, [])
                sites.append(s)
            meta = {k: json.loads(v) for k, v in db.execute("SELECT key, value FROM meta")}
            return {"sites": sites,
                    "excluded": [json.loads(v) for (v,) in db.execute("SELECT value FROM excluded ORDER BY pos")],
                    "config_imported": meta.get("config_imported", False),
                    "area_version": meta.get("area_version", 0),
                    "osm_import": meta.get("osm_import"),
                    "suggestions": {h: json.loads(v) for h, v in
                                    db.execute("SELECT host, value FROM suggestions ORDER BY rowid")},
                    "dismissed": {h: json.loads(v) if v else {} for h, v in
                                  db.execute("SELECT host, value FROM dismissed ORDER BY host")}}
        return self.db.run(read)

    def _crawl_state(self, s: dict[str, Any], revisit_hours: dict[str, Any] | None = None) -> CrawlState:
        """A website's crawl state from the store (one still in its entry is moved there first)."""
        legacy = s.pop("crawl_state", None)
        return CrawlState(data=legacy, store=self.crawl_store, scope=s["id"], revisit_hours=revisit_hours)

    async def _crawl_state_async(self, s: dict[str, Any], revisit_hours: dict[str, Any] | None = None) -> CrawlState:
        """_crawl_state, with the store read in a worker thread (not on the event loop)."""
        if s.get("crawl_state") is not None:  # still in its entry: moved to the store, once
            return self._crawl_state(s, revisit_hours)
        stored = await self.crawl_store.load_async(s["id"])
        return CrawlState(store=self.crawl_store, scope=s["id"], revisit_hours=revisit_hours, stored=stored)

    def _docs(self, ids: Iterable[str]) -> list[Doc]:
        """These documents from the index (missing ones left out). On SQLite these are queries:
        from async code, call it in a worker thread."""
        return [d for d in (self.node.index.docs.get(i) for i in ids) if d is not None]

    # ---- storage ------------------------------------------------------
    def _snapshot(self) -> dict[str, Any]:
        """What the database should hold, in the shape _save compares (made on the loop)."""
        sites, docs = {}, {}
        for sid, s in self.sites.items():
            v = {k: x for k, x in s.items() if k not in ("doc_ids", "crawl_state")}
            sites[sid] = (s["url"], s.get("host"), s.get("name"), int(bool(s.get("local"))),
                          s.get("state"), s.get("last_crawl"), dumps(v))
            docs[sid] = tuple(s.get("doc_ids", ()))
        return {"sites": sites, "docs": docs, "excluded": dumps(self.excluded),
                "suggestions": {h: dumps(v) for h, v in self.suggestions.items()},
                "dismissed": {h: dumps(v) for h, v in self.dismissed.items()},
                "meta": {"config_imported": self.config_imported, "area_version": self.area_version,
                         "osm_import": self.osm_import}}

    def _save(self) -> None:
        """Write what changed since the last save: the websites whose entry changed, the
        documents they gained or lost, and the small lists. On the event loop the writing is
        done by the database's writer thread (in order), so the loop never waits for a disk."""
        if not self.path:
            return
        now, was = self._snapshot(), self._written
        self._written = now
        gone = [sid for sid in was["sites"] if sid not in now["sites"]]
        changed = [(sid, *row) for sid, row in now["sites"].items() if was["sites"].get(sid) != row]
        doc_adds: list[tuple[str, str]] = []
        doc_dels: list[tuple[str, str]] = []
        for sid, ids in now["docs"].items():
            old = was["docs"].get(sid, ())
            if ids == old:
                continue
            if ids[:len(old)] == old:                      # the usual case: documents added
                doc_adds += [(sid, d) for d in ids[len(old):]]
            else:
                keep, had = set(ids), set(old)
                doc_dels += [(sid, d) for d in had - keep]
                doc_adds += [(sid, d) for d in ids if d not in had]
        excluded: list[dict[str, Any]] | None = json.loads(now["excluded"]) if now["excluded"] != was["excluded"] else None
        sug_put = [(h, json.loads(v).get("n"), v) for h, v in now["suggestions"].items()
                   if was["suggestions"].get(h) != v]
        sug_del = [(h,) for h in was["suggestions"] if h not in now["suggestions"]]
        dis_put = [(h, v) for h, v in now["dismissed"].items() if was["dismissed"].get(h) != v]
        dis_del = [(h,) for h in was["dismissed"] if h not in now["dismissed"]]
        meta = {k: v for k, v in now["meta"].items() if was["meta"].get(k, object()) != v}

        def write(db: sqlite3.Connection) -> None:
            db.executemany("DELETE FROM sites WHERE id = ?", [(sid,) for sid in gone])
            db.executemany("DELETE FROM site_docs WHERE site = ?", [(sid,) for sid in gone])
            db.executemany("INSERT INTO sites (id, url, host, name, local, state, last_crawl, value) "
                           "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (id) DO UPDATE SET url = excluded.url, "
                           "host = excluded.host, name = excluded.name, local = excluded.local, "
                           "state = excluded.state, last_crawl = excluded.last_crawl, value = excluded.value",
                           changed)
            db.executemany("DELETE FROM site_docs WHERE site = ? AND doc = ?", doc_dels)
            db.executemany("INSERT OR IGNORE INTO site_docs VALUES (?, ?)", doc_adds)
            if excluded is not None:
                db.execute("DELETE FROM excluded")
                db.executemany("INSERT INTO excluded VALUES (?, ?, ?)",
                               [(i, e.get("host"), dumps(e)) for i, e in enumerate(excluded)])
            db.executemany("INSERT INTO suggestions VALUES (?, ?, ?) ON CONFLICT (host) DO UPDATE "
                           "SET n = excluded.n, value = excluded.value", sug_put)
            db.executemany("DELETE FROM suggestions WHERE host = ?", sug_del)
            db.executemany("INSERT INTO dismissed VALUES (?, ?) ON CONFLICT (host) DO UPDATE "
                           "SET value = excluded.value", dis_put)
            db.executemany("DELETE FROM dismissed WHERE host = ?", dis_del)
            for k, v in meta.items():
                NodeDB.set_meta(db, k, v)

        if gone or changed or doc_adds or doc_dels or excluded is not None or sug_put or sug_del \
                or dis_put or dis_del or meta:
            self.db.write(write)

    def public(self, s: dict[str, Any]) -> dict[str, Any]:
        out = {k: v for k, v in s.items() if k not in ("doc_ids", "crawl_state")}
        out["doc_count"] = len(s.get("doc_ids", []))
        out["osm"], out["tags"], out["profiles"] = s.get("osm"), s.get("tags") or {}, s.get("profiles") or []
        out["crawl_profiles"] = crawl_profiles(s)  # those set by hand, else from the tags
        out["tag_profiles"] = from_tags(s.get("tags") or {})  # what the tags alone lead to
        out["osm_places"] = s.get("osm_places") or []
        out["contact"] = contact_of(s)  # per field: the crawl's, else OpenStreetMap's
        p = self._profile(s)
        out["profile"] = {"max_pages": s.get("max_pages") or p["max_pages"], "max_depth": p["max_depth"],
                          "every_h": p["every_h"]}
        out["next_crawl"] = (s["last_crawl"] + p["every_h"] * 3600
                             if p["every_h"] and s.get("last_crawl") else None)
        if s["id"] in self.running:
            out["stats"] = dict(self.running[s["id"]].stats.__dict__)
        main = self.alias_of(s)
        out["alias_of"] = {"id": main["id"], "name": main.get("name") or main["host"], "host": main["host"]} if main else None
        return out

    def list(self, operator: bool = True) -> list[dict[str, Any]]:
        """The crawl list. Visitors see what each website is (its tags), not how it is crawled."""
        out: list[dict[str, Any]] = []
        for s in sorted(self.sites.values(), key=lambda s: ((s.get("name") or s["host"]).lower(), s["added"])):
            p = self.public(s)
            p["same_as"] = self.same_as(s)
            if not operator:
                for k in OPERATOR_ONLY:
                    p.pop(k, None)
            out.append(p)
        return out

    def alias_of(self, s: dict[str, Any]) -> dict[str, Any] | None:
        """The entry this one redirects to: then this one is an alias, and is not indexed itself."""
        o = next((x for x in self.same_as(s) if x["how"] == "redirects"), None)
        return self.sites.get(o["id"]) if o else None

    def same_as(self, s: dict[str, Any]) -> list[dict[str, Any]]:
        """The other entries that are the same website: one redirects to the other, both redirect
        to the same address, or they share a host (http/https, with/without www). Entries limited
        to a path (a section of a big site) are their own thing."""
        def hosts(x: dict[str, Any]) -> set[str]:
            return {x["host"], *x.get("aliases", [])}
        if s.get("scope") or s.get("local") is False:
            return []
        out: list[dict[str, Any]] = []
        for o in self.sites.values():
            if o["id"] == s["id"] or o.get("scope") or o.get("local") is False:
                continue
            # this one redirects there: by its own crawl, or as the other one remembers
            to = o["host"] in s.get("aliases", []) or s["host"] in o.get("redirected_from", [])
            back = s["host"] in o.get("aliases", []) or o["host"] in s.get("redirected_from", [])
            if not (to or back or hosts(s) & hosts(o)):
                continue
            how = "redirects" if to else "redirected" if back else "same"
            out.append({"id": o["id"], "name": o.get("name") or o["host"], "host": o["host"], "how": how})
        return out

    # ---- which site a document belongs to -------------------------------
    def _match(self, url: str | None) -> dict[str, Any] | None:
        """The site a URL belongs to: same host, the longest matching scope first."""
        host, path = host_of(url), urlsplit(url or "").path or "/"
        cands = [s for s in self.sites.values() if s["host"] == host
                 and (not s.get("scope") or path.startswith(s["scope"]))]
        return max(cands, key=lambda s: len(s.get("scope") or ""), default=None)

    def is_excluded(self, url: str | None) -> bool:
        host, path = host_of(url), urlsplit(url or "").path or "/"
        return any(e["host"] == host and (not e.get("scope") or path.startswith(e["scope"]))
                   for e in self.excluded)

    def _new_site(self, url: str, name: str = "", local: bool = True,
                  lat: float | None = None, lon: float | None = None, scope: str | None = None,
                  max_pages: int | None = None, state: str = "new", profiles: list[str] | None = None,
                  tags: dict[str, str] | None = None, osm: str | None = None) -> dict[str, Any]:
        # no position unless one is known: then the site is about the whole region
        pinned = lat is not None and lon is not None
        s: dict[str, Any] = {"id": uuid.uuid4().hex[:10], "url": url, "host": host_of(url), "name": name,
             "local": local, "lat": round(lat, 6) if lat is not None and lon is not None else None,
             "lon": round(lon, 6) if lat is not None and lon is not None else None,
             "pinned": pinned, "max_pages": max_pages, "scope": scope, "osm": osm, "tags": tags or {},
             "profiles": profiles or [], "added": time.time(),
             "state": state, "last_crawl": None, "last_stats": None, "error": None, "doc_ids": []}
        self.sites[s["id"]] = s
        return s

    def _attach(self, s: dict[str, Any], doc_id: str) -> None:
        old = self.doc_site.get(doc_id)
        if old == s["id"]:
            return
        if old in self.sites:
            ids = self.sites[old].setdefault("doc_ids", [])
            if doc_id in ids:
                ids.remove(doc_id)
        s.setdefault("doc_ids", []).append(doc_id)
        self.doc_site[doc_id] = s["id"]

    def adopt(self, docs: list[dict[str, Any]]) -> None:
        """Documents that arrived without a site (e.g. from the command-line crawler): attach
        each to the entry for its website, creating one if needed."""
        changed = False
        for d in docs:
            if d["id"] in self.doc_site or not d.get("url"):
                continue
            s = self._match(d["url"])
            if s is None:
                url: str = d["url"]
                parts = urlsplit(url)
                s = self._new_site(f"{parts.scheme}://{parts.netloc}/", state="done",
                                   local="mentions" not in (d.get("tags") or []))
            self._attach(s, d["id"])
            changed = True
        if changed:
            self._save()

    def sync(self) -> None:
        """At startup: copy the crawl config's seeds into the list (once), and give every
        document in the index that no entry claims an entry for its website."""
        if not self.node.is_leaf:
            return
        # the config's seeds, if the config is for this node (its "name" is this node's id);
        # like the crawler, a seed is regional unless it says "local"
        if not self.config_imported and _crawl_config().get("name") == self.node.id:
            for seed in config_seeds():
                url = normalize_url(seed["url"])
                if not url or self.is_excluded(url) or any(x["url"] == url for x in self.sites.values()):
                    continue
                self._new_site(url, seed.get("name") or seed.get("note") or "", bool(seed.get("local", False)),
                               seed.get("lat"), seed.get("lon"), seed.get("scope"), seed.get("max_pages"),
                               **_described(seed))
            self.config_imported = True
        with self.node.index.reading():  # documents may be written from a worker thread
            orphans: list[dict[str, Any]] = [d.data for i, d in self.node.index.docs.items()
                       if d.owner == self.node.id and i not in self.doc_site]
        self.adopt(orphans)
        for s in self.sites.values():  # documents already there: crawled before, from the command line
            if s["state"] == "new" and s.get("doc_ids"):
                s["state"] = "done"
        if self.area_version < AREA_VERSION:
            self._to_area()
        for s in self.sites.values():
            if not s.get("pinned") and not s.get("located"):
                self._locate(s)
        self._save()

    def _locate(self, s: dict[str, Any], docs: list[Doc] | None = None) -> None:
        """An entry without a pin gets a position only if its own pages clearly say where the
        website is: the same coordinates or postcode on its home page, or on several pages.
        Otherwise it has none: the website is about the whole region. docs: its documents,
        already looked up (in a worker thread, by a crawl)."""
        if s.get("address") and s.get("lat") is not None:  # its own postal address, found and looked up
            s["located"] = True
            return
        if docs is None:
            docs = self._docs(s.get("doc_ids", []))
        docs = [d for d in docs if d.has_location]
        pts = Counter((d.lat, d.lon) for d in docs if any(t in EVIDENCE for t in tags_of(d)))
        home = next((d for d in docs if normalize_url(d.data.get("url") or "") == s["url"]
                     and any(t in EVIDENCE for t in tags_of(d))), None)
        point, n = pts.most_common(1)[0] if pts else (None, 0)
        if home is not None:
            point, n = (home.lat, home.lon), max(n, 2)
        if point and n >= 2 and s.get("local", True):
            s["lat"], s["lon"] = point
        elif (place := primary_place(s)) and s.get("local", True):
            # its own pages don't say, OpenStreetMap does: the one place that links to it
            s["lat"], s["lon"] = place["lat"], place["lon"]
            s["located"] = True
            return
        else:
            s["lat"] = s["lon"] = None
        s["located"] = bool(s.get("doc_ids"))  # looked at; done again after the next crawl

    def _to_area(self) -> None:
        """Once, for data from before: pages that were put at a position only for lack of one
        (the region's centre, or an unpinned site's spot) become about the whole region."""
        centre = tuple(round(c, 6) for c in self.node.cfg.region.centroid())
        unpinned = {s["id"] for s in self.sites.values() if not s.get("pinned")}
        changed = 0
        for d in list(self.node.index.docs.values()):
            tags = tags_of(d)
            guessed = ("geo:region" in tags                                             # the centre, for lack of a place
                       or ("geo:pin" in tags and self.doc_site.get(d.id) in unpinned)        # an unpinned site's default spot
                       or ("geo:site" in tags and d.lat is not None and d.lon is not None
                           and (round(d.lat, 6), round(d.lon, 6)) == centre))
            if guessed and d.has_location:
                data = {**d.data, "location": None,
                        "tags": [("geo:area" if t in ("geo:pin", "geo:region") else t) for t in tags]}
                self.node.index.put(data, d.owner)
                changed += 1
        for s in self.sites.values():
            if not s.get("pinned"):
                s["located"] = False
        if changed:
            log.info("%d documents without a clear position are now about the whole region", changed)
        self.area_version = AREA_VERSION

    # ---- editing ------------------------------------------------------
    def _owns(self, lat: float, lon: float) -> bool:
        # inside our own polygon, and not inside a smaller overlapping crawl node's region (that one would own it)
        owner = self.node.registry.owner_for_point(lat, lon)
        return self.node.cfg.region.contains(lat, lon) and owner is not None and owner.id == self.node.id

    def _crawl_node_only(self) -> None:
        if not self.node.is_leaf:
            raise SiteError(f"{self.node.id!r} is an aggregator: crawls run on the crawl node for that region")

    def add(self, body: SiteIn) -> dict[str, Any]:
        self._crawl_node_only()
        raw = body.url.strip()
        url = normalize_url(raw if "://" in raw else "https://" + raw)
        if not url:
            raise SiteError(f"not a crawlable http(s) URL: {body.url!r}")
        if any(s["url"] == url for s in self.sites.values()):
            raise SiteError(f"{url} is already in the list for {self.node.id}")
        self._check_pin(body.lat, body.lon)
        # adding a site overrides an earlier removal of it
        self.excluded = [e for e in self.excluded if e["host"] != host_of(url)]
        profiles, tags, osm = self._profiles(body.profiles), self._tags(body.tags), self._osm(body.osm)
        s = self._new_site(url, body.name.strip(), body.local, body.lat, body.lon,
                           _scope(body.scope), body.max_pages, profiles=profiles, tags=tags, osm=osm)
        sugg = self.suggestions.get(suggestion_key(url)) or self.suggestions.get(host_of(url))
        if sugg and sugg.get("osm"):  # suggested by OpenStreetMap: what it knows comes along
            self._attach_osm(s, sugg["osm"], sugg.get("osm_at") or time.time())
        if self.alias_of(s):  # an address another entry is known to be reachable at: not indexed
            s["state"] = "alias"
        self._save()
        if body.crawl and self.node.ready and s["state"] != "alias":  # not set up yet: the list waits for the region
            self.start(s["id"])
        return self.public(s)

    def _check_pin(self, lat: float | None, lon: float | None) -> None:
        if (lat is None) != (lon is None):
            raise SiteError("give both lat and lon, or neither")
        if lat is None or lon is None:
            return
        if not self._owns(lat, lon):
            owner = self.node.registry.owner_for_point(lat, lon)
            where = (f"belongs to region {owner.id!r}" if owner and owner.id != self.node.id
                     else "lies outside the region")
            raise SiteError(f"point {lat:.5f},{lon:.5f} {where}, not {self.node.id!r}; "
                            "pick a location inside this region")

    def edit(self, site_id: str, body: SiteEdit) -> dict[str, Any]:
        """Change an entry's settings; they apply from its next crawl."""
        self._crawl_node_only()
        s = self.get(site_id)
        given = body.model_fields_set
        if "name" in given:
            s["name"] = (body.name or "").strip()
        before = (s.get("local", True), s.get("pinned"), s.get("lat"), s.get("lon"))
        if "local" in given and body.local is not None:
            s["local"] = body.local
        if "max_pages" in given:
            s["max_pages"] = body.max_pages
        if "profiles" in given and body.profiles is not None:
            s["profiles"] = self._profiles(body.profiles)  # how it is crawled: from its next crawl on
        if "tags" in given:
            s["tags"] = self._tags(body.tags)
        if "osm" in given:
            s["osm"] = self._osm(body.osm)
        if "scope" in given:
            s["scope"] = _scope(body.scope)
        if given & {"lat", "lon"}:
            self._check_pin(body.lat, body.lon)
            if body.lat is not None and body.lon is not None:  # both or neither: checked above
                s.update(lat=round(body.lat, 6), lon=round(body.lon, 6), pinned=True, located=True)
                s.pop("address", None)  # a pin set by hand replaces an address found by crawling
            else:  # no pin: the website's own address if its pages give one, else the whole region
                s.update(pinned=False)
                self._locate(s)
        if (s.get("local", True), s.get("pinned"), s.get("lat"), s.get("lon")) != before:
            # where pages go has changed: the next crawl indexes every page again, unchanged ones too
            s.pop("crawl_state", None)
            self.crawl_store.clear(s["id"])
        self._save()
        return self.public(s)

    def get(self, site_id: str) -> dict[str, Any]:
        if site_id not in self.sites:
            raise KeyError(site_id)
        return self.sites[site_id]

    async def remove(self, site_id: str, keep_docs: bool = False) -> dict[str, Any]:
        s = self.get(site_id)
        task = self.tasks.pop(site_id, None)
        if task and not task.done():
            task.cancel()  # and wait until its last save is written, before the state goes
            await asyncio.gather(task, return_exceptions=True)
        removed = 0
        if not keep_docs:
            for doc_id in s.get("doc_ids", []):
                await self.node.delete_everywhere(doc_id)
                removed += 1
        for doc_id in s.get("doc_ids", []):
            self.doc_site.pop(doc_id, None)
        # so a command-line crawl does not bring it back
        # (its settings are kept, so "Weer toestaan" can put it back as it was)
        self.excluded.append({"url": s["url"], "host": s["host"], "scope": s.get("scope"),
                              "name": s.get("name", ""), "local": s.get("local", True),
                              "max_pages": s.get("max_pages"), "profiles": s.get("profiles") or [],
                              "tags": s.get("tags") or {}, "osm": s.get("osm"),
                              "pin": [s["lat"], s["lon"]] if s.get("pinned") else None,
                              "error": s.get("error"), "at": time.time()})
        del self.sites[site_id]
        await self.crawl_store.clear_async(site_id)
        self._save()
        return {"removed": site_id, "docs_removed": removed}

    def include(self, url: str) -> dict[str, Any]:
        """"Weer toestaan": lift the exclusion and put the site back in the crawl list, with the
        settings it had (not crawled yet: its pages were deleted when it was removed)."""
        e = next((x for x in self.excluded if x["url"] == url), None)
        if e is None:
            raise KeyError(url)
        self.excluded.remove(e)
        s = next((x for x in self.sites.values() if x["url"] == url), None)
        if s is None:
            pin = e.get("pin") or [None, None]
            s = self._new_site(url, e.get("name", ""), e.get("local", True), pin[0], pin[1],
                               e.get("scope"), e.get("max_pages"), **_described(e))
            s["error"] = e.get("error")  # why its last crawl failed, until the next crawl
        self._save()
        return {"included": url, "site": self.public(s)}

    def forget(self, url: str) -> dict[str, Any]:
        """"Definitief verwijderen": drop the record of a removed site. It is no longer listed
        nor blocked: a later crawl that comes across it may index it again."""
        before = len(self.excluded)
        self.excluded = [e for e in self.excluded if e["url"] != url]
        if len(self.excluded) == before:
            raise KeyError(url)
        self._save()
        return {"forgotten": url}

    @staticmethod
    def _profiles(profiles: Any) -> list[str]:
        try:
            return clean(profiles)
        except TypeError_ as exc:
            raise SiteError(str(exc))

    @staticmethod
    def _tags(tags: Any) -> dict[str, str]:
        try:
            return clean_tags(tags)
        except TypeError_ as exc:
            raise SiteError(str(exc))

    @staticmethod
    def _osm(ref: str | None) -> str | None:
        try:
            return clean_osm(ref)
        except TypeError_ as exc:
            raise SiteError(str(exc))

    def _profile(self, s: dict[str, Any]) -> dict[str, Any]:
        p = profile(crawl_profiles(s), self.crawl_cfg)
        if not s.get("local", True) and not p["every_h"]:
            p["every_h"] = 24  # a general website: looked up daily (a sitemap and a feed, cheap)
        return p

    # ---- suggestions: other websites that local websites link to
    def _known_host(self, host: str) -> bool:
        return (any(x["host"] == host or host in x.get("redirected_from", []) for x in self.sites.values())
                or any(e["host"] == host for e in self.excluded)
                or host in self.dismissed or any(host == h or host.endswith("." + h) for h in NOT_SUGGESTED))

    def _known_key(self, key: str) -> bool:
        """A suggestion that isn't one: its website (or its page, for a page key) is in the list,
        removed, dismissed or never suggested."""
        if "/" not in key:
            return self._known_host(key)
        host, url = key.split("/", 1)[0], f"https://{key}"
        return (key in self.dismissed or host in self.dismissed or self._match(url) is not None
                or self.is_excluded(url) or any(host == h or host.endswith("." + h) for h in NOT_SUGGESTED)
                or any(host in x.get("redirected_from", []) and not x.get("scope") for x in self.sites.values()))

    def _collect(self, s: dict[str, Any], found: dict[str, dict[str, Any]]) -> None:
        for host, f in found.items():
            # a dismissed website is not suggested, but which sites link to it is still kept up
            # to date (the Genegeerd tab shows it, and Terugzetten brings it back as it is now)
            if self._known_host(host) and host not in self.dismissed:
                continue
            e = self.suggestions.setdefault(host, {"url": f["url"], "n": 0, "from": [], "at": time.time()})
            e["n"] += f["n"]
            if s["id"] not in e["from"]:
                e["from"].append(s["id"])

    async def _probe_suggestions(self, user_agent: str, limit: int = 10) -> None:
        """A suggested website that only redirects to an entry in the list (bezoekvught.nl →
        visitvught.nl) is that entry under another name: one HEAD request per suggestion, once,
        and it becomes a remembered alias of the entry instead of a suggestion."""
        todo = [h for h, e in sorted(self.suggestions.items(), key=lambda kv: -kv[1].get("n", 0))
                if "/" not in h and not e.get("probed") and not self._known_host(h)][:limit]
        if not todo:
            return
        client = self.client_factory() if self.client_factory else httpx.AsyncClient(
            timeout=self.crawl_cfg["timeout_s"], headers={"User-Agent": user_agent})
        try:
            for host in todo:
                e = self.suggestions[host]
                e["probed"] = time.time()
                try:
                    r = await client.head(e["url"], follow_redirects=True)
                except httpx.HTTPError:
                    continue
                final = host_of(str(r.url))
                main = next((x for x in self.sites.values() if final != host and not x.get("scope")
                             and x.get("local", True) and (x["host"] == final or final in x.get("aliases", []))), None)
                if main:
                    main.setdefault("redirected_from", []).append(host)
                    self.suggestions.pop(host, None)
                    log.info("suggested %s redirects to %s: remembered as its alias", host, main["host"])
        finally:
            await client.aclose()

    def _suggestion(self, host: str, e: dict[str, Any]) -> dict[str, Any]:
        names = [self.sites[i].get("name") or self.sites[i]["host"] for i in e.get("from", []) if i in self.sites]
        out = {"host": host, "url": e.get("url") or f"https://{host}", "links": e.get("n", 0), "from": names}
        if e.get("visitor"):  # proposed by visitors: how often, the name they gave, their notes
            out["visitor"] = e["visitor"]
        if e.get("osm"):  # in OpenStreetMap: the places that link to it
            out["osm"] = e["osm"]
        if e.get("scope"):  # a page of a website: added, only it and what is under it is crawled
            out["scope"] = e["scope"]
        return out

    # ---- OpenStreetMap: the places in the region that link to a website (osm.py)
    def _attach_osm(self, s: dict[str, Any], places: list[Place], at: float) -> None:
        """An entry gets the OSM places that link to it. With one place and nothing set by hand,
        its object, tags and name come from it, and without a pin its position too."""
        s["osm_places"], s["osm_at"] = [dict(p) for p in places], at
        if len(places) == 1:
            p = places[0]
            if not s.get("osm"):
                s["osm"] = p["osm"]
                if not s.get("tags"):
                    s["tags"] = dict(p["tags"])
            if not s.get("name") and p["name"]:
                s["name"] = p["name"]
        if not s.get("pinned"):
            self._locate(s)

    def import_osm(self, places: list[Place], outside: int = 0) -> dict[str, Any]:
        """Places from OpenStreetMap, grouped by what they link to: a website, or a page of one
        (a chain's branch page, ah.nl/winkel/8648). The entry in the list that covers the link
        (the longest matching scope) gets its places; anything else becomes (or stays) a
        suggestion carrying them, unless it was dismissed or removed: a page as a suggestion of
        its own, added with its path as scope. Places gone from OSM since the last import are
        dropped."""
        self._crawl_node_only()
        now = time.time()
        by_key: dict[str, list[Place]] = {}
        for p in places:
            by_key.setdefault(suggestion_key(p["url"]), []).append(p)
        counts: Counter[str] = Counter()
        targets: dict[str, list[Place]] = {}
        for key, ps in by_key.items():
            ps = sorted(ps, key=lambda p: (not p["name"], p["name"], p["osm"]))[:MAX_PLACES]
            url, host = ps[0]["url"], host_of(ps[0]["url"])
            entry = self._match(url) or next(
                (x for x in self.sites.values() if host in x.get("redirected_from", []) and not x.get("scope")), None)
            if entry:
                targets.setdefault(entry["id"], []).extend(ps)
                counts["sites"] += 1
            elif self._known_key(key):  # dismissed, removed, or a website never suggested (facebook.com)
                counts["skipped"] += 1
            else:
                e = self.suggestions.get(key)
                counts["suggested_new" if e is None else "suggested"] += 1
                if e is None:
                    e = self.suggestions[key] = {"url": url, "n": 0, "from": [], "at": now}
                if "/" in key:
                    e["scope"] = page_scope(url)
                e["osm"], e["osm_at"] = [dict(p) for p in ps], now
        for sid, ps in targets.items():  # an entry covering several links (a website and its pages)
            unique = list({p["osm"]: p for p in ps}.values())
            self._attach_osm(self.sites[sid], sorted(unique, key=lambda p: (not p["name"], p["name"], p["osm"]))[:MAX_PLACES], now)
        for x in self.sites.values():  # no longer in OSM (or no longer linking to it)
            if x.get("osm_places") and x["id"] not in targets:
                x.pop("osm_places")
                counts["gone"] += 1
        for h, e in list(self.suggestions.items()):
            if e.get("osm") and h not in by_key:
                e.pop("osm")
                e.pop("osm_at", None)
                counts["gone"] += 1
                if not e.get("n") and not e.get("from") and not e.get("visitor"):  # nothing else suggests it
                    del self.suggestions[h]
        self.osm_import = {"at": now, "places": len(places), "websites": len(by_key), "outside": outside,
                           "sites": counts["sites"], "suggested_new": counts["suggested_new"],
                           "suggested": counts["suggested"] + counts["suggested_new"],
                           "skipped": counts["skipped"], "gone": counts["gone"]}
        self._save()
        return self.osm_import

    def suggestion_list(self) -> list[dict[str, Any]]:
        """Every suggestion (the page shows them in pages, so its count is the real one); the
        ones visitors proposed first."""
        out = [self._suggestion(h, e) for h, e in self.suggestions.items() if not self._known_key(h)]
        return sorted(out, key=lambda x: (-("visitor" in x), -len(x["from"]), -x["links"], x["host"]))

    def propose(self, body: ProposalIn) -> dict[str, Any]:
        """A visitor proposes a website: it joins the suggestions, marked as proposed, for the
        operator to add or turn down. Nothing is fetched on a visitor's word. "status":
        "listed": in the crawl list already (also as an alias of an entry); "again": proposed
        before, counted once more; "known": turned down (Genegeerd) or removed (Uitgesloten)
        before, it stays there but the proposal counts; "received": a new proposal."""
        self._crawl_node_only()
        raw = body.url.strip()
        url = normalize_url(raw if "://" in raw else "https://" + raw)
        host = host_of(url) if url else ""
        name = (urlsplit(url).hostname or "") if url else ""
        if not url or "." not in name or name.endswith(".") or name == "localhost" \
                or re.fullmatch(r"[\d.]+|\[?[0-9a-f:]+\]?", name):
            raise SiteError("Dat lijkt geen webadres; bijvoorbeeld www.vught.nl")
        if body.website:  # the hidden field was filled in: a bot, thanked like anyone
            return {"status": "received", "host": host}
        listed = next((x for x in self.sites.values()
                       if x["host"] == host or host in x.get("redirected_from", []) or host in x.get("aliases", [])), None)
        if listed:
            listed = self.alias_of(listed) or listed  # an alias entry: the website it stands for
            return {"status": "listed", "host": host, "name": listed.get("name") or listed["host"]}
        removed = next((x for x in self.excluded if x["host"] == host), None)
        if removed is not None or host in self.dismissed:
            # the operator decided before: it stays where it is, but they see that visitors want it
            target = removed if removed is not None else self.suggestions.setdefault(
                host, {"url": url, "n": 0, "from": [], "at": time.time(), "probed": time.time()})
            self._count(target, body)
            return {"status": "known", "host": host}
        e = self.suggestions.get(host)
        if e and e.get("visitor"):
            self._count(e, body)
            return {"status": "again", "host": host}
        # a new proposal: within the limits
        now = time.time()
        self._proposed = [t for t in getattr(self, "_proposed", []) if now - t < 3600]
        waiting = sum(1 for h, x in self.suggestions.items() if x.get("visitor") and not self._known_host(h))
        if len(self._proposed) >= PROPOSALS_PER_HOUR or waiting >= PROPOSALS_WAITING:
            raise Busy()
        self._proposed.append(now)
        if e is None:
            # never asked by the server: the address is only shown to the operator
            e = self.suggestions[host] = {"url": url, "n": 0, "from": [], "at": time.time(), "probed": time.time()}
        self._count(e, body)
        return {"status": "received", "host": host}

    def _count(self, e: dict[str, Any], body: ProposalIn) -> None:
        """One more visitor wants this website: how often, the name they gave, their notes."""
        v = e.setdefault("visitor", {"times": 0, "notes": []})
        v["times"] = v.get("times", 0) + 1
        v["at"] = time.time()
        if body.name.strip() and not v.get("name"):
            v["name"] = body.name.strip()
        if body.note.strip():
            v["notes"] = (v.get("notes", []) + [body.note.strip()])[-PROPOSAL_NOTES:]
        self._save()

    def dismissed_list(self) -> list[dict[str, Any]]:
        """The suggestions the operator turned down, so they can be put back."""
        return sorted(({**self._suggestion(h, self.suggestions.get(h, {})), **why}
                       for h, why in self.dismissed.items()), key=lambda x: x["host"])

    def dismiss(self, host: str, reason: str | None = None, note: str = "") -> dict[str, Any]:
        """No longer suggested, and why (one of DISMISS_REASONS, and a note). What was found
        about it is kept, for "Terugzetten". Dismissing it again changes the reason."""
        host, note = _key(host), note.strip()
        if reason is not None and reason not in DISMISS_REASONS:
            raise SiteError(f"onbekende reden: {reason}")
        if reason == "other" and not note:
            raise SiteError("Schrijf bij 'Anders' waarom je deze website negeert.")
        why: dict[str, Any] = {"at": time.time()}
        if reason:
            why["reason"] = reason
        if note:
            why["note"] = note
        self.dismissed[host] = why
        self._save()
        return {"dismissed": host, **why}

    def undismiss(self, host: str) -> dict[str, Any]:
        """A dismissed suggestion back among the suggestions."""
        host = _key(host)
        if host not in self.dismissed:
            raise KeyError(host)
        del self.dismissed[host]
        self._save()
        return {"undismissed": host}

    def site_of_doc(self, doc_id: str) -> dict[str, Any]:
        """What the website a document comes from is (shown with search results): its OSM tags,
        and for a place (a business, a town hall, a library: is_place) the place itself (place_card)."""
        sid = self.doc_site.get(doc_id)
        s = self.sites.get(sid) if sid is not None else None
        if not s:
            return {"site_tags": {}}
        out: dict[str, Any] = {"site_tags": s.get("tags") or {}}
        if is_place(s):  # shown as the place: contact details, opening hours
            out["site_place"] = place_card(s)
        return out

    # ---- the schedule: a site with a crawl profile is crawled again when it says so, and a crawl
    # a restart cut off (queued or running then: "interrupted") is taken up again, with or without
    # a profile; one cut off before its first crawl would otherwise never get any pages
    def due(self, now: float | None = None) -> list[str]:
        now = now or time.time()
        out: list[str] = []
        for sid, s in self.sites.items():
            busy = sid in self.tasks and not self.tasks[sid].done()
            if busy or self.alias_of(s):
                continue
            every = self._profile(s)["every_h"]
            if s.get("state") == "interrupted" or (
                    every and s.get("last_crawl") and now - s["last_crawl"] >= every * 3600):
                out.append(sid)
        return out

    async def schedule_loop(self, every_s: float = 300) -> None:
        """Start the crawls that are due (unchanged pages are skipped cheaply), every few minutes."""
        while True:
            await asyncio.sleep(every_s)
            try:
                if self.node.is_leaf and self.node.ready:
                    for sid in self.due():
                        self.start(sid, force=False)
            except Exception:
                log.exception("scheduled crawls failed")

    # ---- crawling -----------------------------------------------------
    def _ready(self) -> None:
        if not self.node.ready:
            raise SiteError("deze node is nog niet ingesteld: kies eerst zijn gebied bij Instellingen")

    def start(self, site_id: str, force: bool = True) -> dict[str, Any]:
        """force: check every known page now. Still incremental: unchanged pages answer
        304 or hash the same and are not re-indexed; gone pages are removed."""
        self._crawl_node_only()
        self._ready()
        s = self.get(site_id)
        if site_id in self.tasks and not self.tasks[site_id].done():
            return self.public(s)
        main = self.alias_of(s)
        if main:
            raise SiteError(f"{s['host']} stuurt door naar {main['host']}, dat al in de lijst staat: "
                            "die wordt geïndexeerd, deze niet")
        s["state"], s["error"] = "queued", None
        s.pop("notice", None)
        self._save()
        self.tasks[site_id] = asyncio.create_task(self._crawl(s, force))
        return self.public(s)

    def start_all(self) -> dict[str, Any]:
        """Crawl every entry of the list (a few at a time); entries already running are left alone."""
        self._crawl_node_only()
        self._ready()
        started = [sid for sid in list(self.sites)
                   if not (sid in self.tasks and not self.tasks[sid].done()) and not self.alias_of(self.sites[sid])
                   and self.start(sid, force=False)]
        return {"started": len(started)}

    async def _delete_ids(self, ids: list[str]) -> None:
        for doc_id in ids:
            await self.node.delete_everywhere(doc_id)

    async def _crawl(self, s: dict[str, Any], force: bool = True) -> None:
        async with self._sem:
            s["state"] = "crawling"
            self._save()
            local = bool(s.get("local", True))
            others = {x["host"] for x in self.sites.values() if x["id"] != s["id"] and x["host"] != s["host"]}
            # this website only (+ pages it embeds): the other entries are crawled by their own entry,
            # excluded websites not at all (an excluded section, like /lokaal/helvoirt, is not the whole site)
            cfg: dict[str, Any] = {"crawl": {**self.crawl_cfg, "max_sites": 1, "other_hosts": sorted(others),
                             "skip_hosts": sorted(set(self.crawl_cfg.get("skip_hosts", []))
                                                  | {e["host"] for e in self.excluded if not e.get("scope")})}}
            if getattr(self.node, "settings", None):
                cfg["crawl"]["user_agent"] = self.node.settings.user_agent()  # as the node's owner set it
            # local: pages default to the site's location; regional: only pages about the region
            # (a site with no known position has none: the crawler may find its address on the home page)
            # its crawl profiles decide how deep, how many pages, which links first and how often pages are revisited
            prof = self._profile(s)
            cfg["crawl"]["max_depth"] = prof["max_depth"]
            cfg["crawl"]["focus"] = prof["focus"]
            venues = venue_gazetteer(self.node.cfg.region, self.node.id)
            gaz = venues or name_gazetteer(self.node)
            client = self.client_factory() if self.client_factory else None
            lookup = None
            if local:
                seeds = [SiteSeed(s["url"], s["name"], s["lat"], s["lon"], source="list", local=True,
                                  scope=s["scope"], max_pages=s["max_pages"] or prof["max_pages"])]
                placer = PinnedPlacer((s["lat"], s["lon"]) if s.get("pinned") else None, self._owns)
            else:
                # a general website: only the articles found for this region's names, no links followed
                matcher = self.node.places.matcher()
                ua = cfg["crawl"].get("user_agent") or self.crawl_cfg["user_agent"]
                probe = client or httpx.AsyncClient(timeout=self.crawl_cfg["timeout_s"], headers={"User-Agent": ua})
                try:
                    # the section page: the entry's scope, or the path of its URL (omroepbrabant.nl/lokaal/vught)
                    site_url: str = s["url"]
                    path = urlsplit(site_url).path
                    section = s.get("scope") or (path if path not in ("", "/") else None)
                    urls, lookup = await candidates(probe, s["url"], section, matcher)
                finally:
                    if probe is not client:
                        await probe.aclose()
                limit = s["max_pages"] or prof["max_pages"]
                seeds = [SiteSeed(u, s["name"], source="list", local=False, max_pages=limit) for u in urls]
                cfg["crawl"]["max_depth"] = 0
                placer = PlaceListPlacer(matcher, self._owns)

            async def sink(docs: list[dict[str, Any]]) -> None:
                r = await self.node.ingest(docs, adopt=False)
                for d in docs:  # embedded pages (another host) belong to this site too
                    if d["id"] not in r["rejected"]:
                        self._attach(s, d["id"])

            # what this site's earlier crawls found, so this one only does new work
            state = await self._crawl_state_async(s, prof["revisit"])
            # crawled before state was kept: old documents this crawl does not produce again go
            legacy: set[str] = set(s.get("doc_ids", [])) if not state.pages else set()
            known = await asyncio.to_thread(self._docs, list(s.get("doc_ids", [])))  # not on the loop
            if local:
                # from before crawls stayed on their website: pages of other listed websites that a
                # followed link brought in (those websites are crawled, and found, by their own entry)
                for u in [u for u in state.pages if host_of(u) in others]:
                    state.drop_page(u)
                legacy |= {x.id for x in known if host_of(x.data.get("url")) in others}
            if not local:
                # from before general websites: pages a followed link brought in from other websites
                legacy |= {x.id for x in known if host_of(x.data.get("url")) != s["host"]}
            crawler = Crawler(cfg, placer, sink, client,
                              deleter=self._delete_ids, state=state, force=force and local,
                              venues=venues if local else gaz, news_only=not local,
                              geocoder=lambda a: self.node.geocoder.locate(a, self.node.cfg.region))
            self.running[s["id"]] = crawler
            try:
                stats = await crawler.run(seeds, progress_every=30)
                s["last_stats"] = {**stats.__dict__, **({"lookup": lookup} if lookup else {})}
                if local:
                    self._collect(s, crawler.suggested)
                    await self._probe_suggestions(cfg["crawl"].get("user_agent") or self.crawl_cfg["user_agent"])
                    if stats.fetched or crawler.redirects:  # the other hosts its pages redirected to
                        mine = crawler.sites.get(s["host"])
                        s["aliases"] = sorted({h for h, x in crawler.sites.items()
                                               if mine is not None and x is mine and h != s["host"]}
                                              | set(crawler.redirects.values()))
                main = self.alias_of(s) if local else None
                if legacy and not main:  # an alias found nothing because it is the other entry: keep it all
                    await self._delete_ids(sorted(legacy - state.doc_ids()))
                if main:
                    # another entry in the list is this website (bezoekvught.nl → visitvught.nl): it
                    # keeps what its own crawl also finds, so removing this entry removes nothing from
                    # the index; the rest is out of date (an older extractor, a page since gone) and goes
                    # the real website remembers this address, also once this entry is removed
                    if s["host"] not in main.setdefault("redirected_from", []):
                        main["redirected_from"].append(s["host"])
                    produced = self._crawl_state(main).doc_ids()
                    stale: list[str] = []
                    for doc_id in list(s.get("doc_ids", [])):
                        if doc_id in produced:
                            self._attach(main, doc_id)
                        else:
                            stale.append(doc_id)
                    if stale:
                        await self._delete_ids(stale)
                        s["doc_ids"] = [d for d in s.get("doc_ids", []) if d not in set(stale)]
                        for doc_id in stale:
                            if self.doc_site.get(doc_id) == s["id"]:
                                self.doc_site.pop(doc_id)
                    s["state"] = "alias"
                elif not local:
                    s["state"] = "done"  # no new articles about the region is a normal outcome
                elif stats.sites == 0:  # not a single request: the website itself is on the skip list
                    s["state"] = "error"
                    s["error"] = ("Niet gecrawld: deze website valt onder een uitgesloten of overgeslagen "
                                  "website. Er is geen verzoek naar de site gedaan.")
                elif stats.fetched == 0 and not (stats.not_modified or stats.not_due):
                    s["state"] = "error"
                    s["error"] = (
                        "De website weigert de crawler (HTTP 403, ook op robots.txt): de beveiliging van "
                        "de site blokkeert hem, het is geen robots.txt-regel. Alleen de beheerder van de "
                        "site kan de crawler toelaten." if stats.refused else
                        "Geblokkeerd door robots.txt." if stats.robots_blocked else
                        why_nothing(s, stats))
                else:
                    s["state"] = "done"
                    s.pop("notice", None)
                    # the start page only worked under the other name: say which address to use
                    for url, alt in stats.other_name.items():
                        if stats.fetched and host_of(url) == s["host"]:
                            why = ("het certificaat hoort bij een andere naam" if stats.failures["tls-name"]
                                   else "die naam bestaat niet")
                            s["notice"] = (f"{name_of(url)} werkt niet: {why}. De crawler gebruikt "
                                           f"{name_of(alt)}; zet het adres op {alt} om dat vast te leggen.")
            except asyncio.CancelledError:
                s["state"] = "cancelled"
                raise
            except Exception as exc:
                log.exception("crawl of %s failed", s["url"])
                s["state"], s["error"] = "error", f"{type(exc).__name__}: {exc}"
            finally:
                if s["id"] in self.sites:  # (removed meanwhile: its state went with it)
                    await state.save_async()
                for doc_id in s.get("doc_ids", []):
                    if self.doc_site.get(doc_id) == s["id"]:
                        del self.doc_site[doc_id]
                s["doc_ids"] = []
                for doc_id in sorted(state.doc_ids()):
                    self._attach(s, doc_id)
                found = next((x for x in crawler.sites.values() if x.seed is seeds[0]), None) if local else None
                if found and found.address and not s.get("pinned"):  # its own postal address, looked up
                    s.update(lat=found.seed.lat, lon=found.seed.lon, address=found.address, located=True)
                if found and found.contact:  # its phone, e-mail, address, opening hours: the new ones win,
                    contact_changed(s, found.contact)  # (a change is remembered: when, and what it was)
                    s["crawled"] = {**(s.get("crawled") or {}), **found.contact}  # unchanged pages keep the old
                if not s.get("pinned"):  # the website's address, if its pages now give one
                    self._locate(s, await asyncio.to_thread(self._docs, list(s.get("doc_ids", []))))
                self.running.pop(s["id"], None)
                s["last_crawl"] = time.time()
                if s["id"] in self.sites:
                    self._save()
                await crawler.client.aclose()


def _described(entry: dict[str, Any]) -> dict[str, Any]:
    """What a stored or configured entry says the site is (profiles, tags, OSM object), leniently:
    what isn't valid is left out."""
    raw: Any = entry.get("profiles", entry.get("types"))
    try:
        profiles = clean(raw)
    except TypeError_:
        profiles = clean([p for p in cast("Iterable[str]", raw or []) if _valid(clean, [p])])
    try:
        tags = clean_tags(entry.get("tags"))
    except TypeError_:
        tags = {}
    osm = entry.get("osm")
    return {"profiles": profiles, "tags": tags, "osm": osm if _valid(clean_osm, osm) else None}


def _valid(check: Callable[[Any], object], value: Any) -> bool:
    try:
        check(value)
        return True
    except TypeError_:
        return False


def _from_types(entry: dict[str, Any]) -> dict[str, Any]:
    """An entry stored before OSM tags (2026-12): its "types" (Dutch keys) become "profiles";
    profiles under an older key (government, association, personal) become website."""
    if "types" in entry:
        entry.update(_described(entry))
        del entry["types"]
    entry["profiles"] = known(entry.get("profiles"))
    entry.setdefault("tags", {})
    entry.setdefault("osm", None)
    return entry


def _scope(scope: str | None) -> str | None:
    scope = (scope or "").strip() or None
    return scope if not scope or scope.startswith("/") else "/" + scope


MAX_PLACES = 20  # OSM places kept per website (osm.MAX_PLACES)
CONTACT_FIELDS = ("phone", "email", "address", "opening_hours")
MAX_CHANGES = 20  # contact changes remembered per site, the newest
# what only the operator sees of an entry: how it is crawled, and the history of its contact details
OPERATOR_ONLY = ("profiles", "crawl_profiles", "tag_profiles", "contact_changes")


def contact_changed(s: dict[str, Any], found: Mapping[str, str], now: float | None = None) -> None:
    """Remembers which contact details the website changed since the last crawl: per change the
    field, what it was, what it is now and when (the newest MAX_CHANGES). The same value written
    differently is no change; a field the website gives for the first time is none either."""
    before: dict[str, Any] = s.get("crawled") or {}
    changes: list[dict[str, Any]] = s.setdefault("contact_changes", [])
    for f in CONTACT_FIELDS:
        old, new = before.get(f), found.get(f)
        if old and new and not same(f, old, new):
            changes.append({"field": f, "old": old, "new": new, "at": now or time.time()})
    del changes[:-MAX_CHANGES]
    if not changes:
        del s["contact_changes"]
# paths an OSM link may have that still mean the whole website, not one page of it
WHOLE_SITE = re.compile(r"/?((index|default|home|start|welkom)(\.[a-z]+)?|nl|nl-nl|nl_nl|en)?/?", re.I)


def page_scope(url: str) -> str | None:
    """The page an OSM link points to, as a path (ah.nl/winkel/8648 → /winkel/8648), when it is
    a page of a website rather than the website itself: the place's own part of a chain's site."""
    path = urlsplit(url).path or "/"
    return None if WHOLE_SITE.fullmatch(path) else path


def suggestion_key(url: str) -> str:
    """What a suggestion is known by: its host, or for a page of a website its host and path
    ("ah.nl/winkel/8648"), so each branch page of a chain is a suggestion of its own."""
    scope = page_scope(url)
    return host_of(url) + scope if scope else host_of(url)


def _key(key: str) -> str:
    """A suggestion key as given (dismiss, undismiss): the host in lower case, the path as is."""
    host, slash, path = key.strip().partition("/")
    return host.lower() + slash + path


def primary_place(s: dict[str, Any]) -> dict[str, Any] | None:
    """The OSM place an entry stands for: the one its OSM object names, else its only one."""
    places: list[dict[str, Any]] = s.get("osm_places") or []
    if s.get("osm"):
        own = next((p for p in places if p["osm"] == s["osm"]), None)
        if own:
            return own
    return places[0] if len(places) == 1 else None


def same(field: str, a: object, b: object) -> bool:
    """Two values that say the same, written differently: +31 73 123 4567 and 073-1234567,
    Info@x.nl and info@x.nl, "Markt 1, 5261 AA Vught" and "Markt 1, 5261AA Vught"."""
    def norm(v: object) -> str:
        text = str(v or "").lower()
        if field == "phone":
            digits = re.sub(r"\D", "", text.replace("(0)", ""))
            digits = digits.removeprefix("00")
            return "31" + digits[1:] if digits.startswith("0") else digits
        return re.sub(r"[\s,.;-]+", "", text)
    return norm(a) == norm(b)


def contact_of(s: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Contact details and opening hours, per field: {"value", "source": "crawl", "tags" or
    "osm"}, and "osm" with OpenStreetMap's value where it differs from the crawl's. The crawl
    (what the website itself says) wins; then the entry's own tags (set by the operator, or
    copied from OSM when it was added); OpenStreetMap's place fills the gaps."""
    crawled: dict[str, Any] = {**(s.get("crawled") or {}), **({"address": s["address"]} if s.get("address") else {})}
    place = primary_place(s)
    osm: dict[str, Any] = {**place.get("contact", {}), "opening_hours": place.get("opening_hours")} if place else {}
    tagged = contact_of_tags(s.get("tags") or {})
    out: dict[str, dict[str, Any]] = {}
    for f in CONTACT_FIELDS:
        c, o = crawled.get(f), osm.get(f)
        if c:
            out[f] = {"value": c, "source": "crawl", **({"osm": o} if o and not same(f, c, o) else {})}
            last = next((x for x in reversed(s.get("contact_changes") or []) if x["field"] == f), None)
            if last and same(f, last["new"], c):  # changed on the website: since when, and what it was
                out[f].update(changed=last["at"], was=last["old"])
        elif tagged.get(f) and not (o and same(f, tagged[f], o)):  # set by the operator (a copy of OSM's is OSM's)
            out[f] = {"value": tagged[f], "source": "tags", **({"osm": o} if o else {})}
        elif o:
            out[f] = {"value": o, "source": "osm"}
    return out


def is_place(s: dict[str, Any]) -> bool:
    """A local website that stands for a place someone can visit: its tags say what it is (a
    town hall, a library, a bakery: sitetypes.MAIN_KEYS) or it has an OSM object. Not a general
    website (nos.nl), nor a news site or agenda without a place."""
    tags: dict[str, str] = s.get("tags") or {}
    return s.get("local", True) is not False and (bool(s.get("osm")) or any(k in MAIN_KEYS for k in tags))


def place_card(s: dict[str, Any]) -> dict[str, Any]:
    """A place as a search result shows it: its name, website, OSM object, position and
    contact details with opening hours (contact_of: the website's own, its tags, OSM's)."""
    place = primary_place(s) or {}
    card: dict[str, Any] = {"name": s.get("name") or place.get("name") or s["host"], "url": s["url"],
                            "osm": s.get("osm") or place.get("osm"),
                            "contact": {f: c["value"] for f, c in contact_of(s).items()}}
    if s.get("lat") is not None:
        card["location"] = {"lat": s["lat"], "lon": s["lon"]}
    return card
