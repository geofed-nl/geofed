"""A geofed node: HTTP API, gossip loop, write routing and federated search.

Two kinds of node:
* a crawl node holds an index (GEOFED_REGION = its region's outline, e.g. a municipality):
      GEOFED_NODE_ID=vught GEOFED_REGION=regions/vught.geojson uvicorn geofed.server:app --port 8004
* an aggregator node holds no documents; it lists the regions below it and asks them,
  live, on every search (GEOFED_REGION is only its outline on the map):
      GEOFED_NODE_ID=noord-brabant GEOFED_CHILDREN=vught,s-hertogenbosch \
      GEOFED_REGION=regions/noord-brabant.geojson uvicorn geofed.server:app --port 8002
"""
from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import logging
import os
import re
import time
import uuid
from collections import Counter, OrderedDict, deque
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from collections.abc import Awaitable, Callable, Collection, Iterable
from typing import Any, Literal, cast

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from .area import AreaError, AreaStore, name_of
from . import osm
from .admin import COOKIE, SESSION_HOURS, Admin
from .children import ChildError, ChildIn, ChildManager
from .domain import Domain
from .federation import AGGREGATOR, CRAWL, ROLES, Peer, Registry, role_of
from .geocode import GEOCODERS, PDOK, ReverseGeocoder
from .geo import BBox, Region
from .missed import FEW, MissedLog
from .system import info as system_info
from .nodedb import FILE as NODE_DB, NodeDB
from .i18n import COOKIE as LANG_COOKIE, Pages, check_langs, choose as choose_lang
from .index import (BACKENDS, LINKS, PART, SPLIT_MIN_DF, STEM, LocalIndex, Stats, open_index, rescore, spelling_score,
                    split_candidates, split_compound, stem, tokenize)
from .latency import Latency
from .membership import Membership, MembershipError
from .places import PlaceList, PlacesError
from .settings import NodeSettings, SettingsError, SettingsIn
from .sites import Busy, ProposalIn, SiteEdit, SiteError, SiteIn, SiteManager, crawl_settings

log = logging.getLogger("geofed")


# ---------------------------------------------------------------- models
class Location(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)


class DocIn(BaseModel):
    id: str | None = None
    title: str
    body: str = ""
    url: str | None = None
    tags: list[str] = []
    location: Location | None = None
    kind: Literal["page", "news", "event"] = "page"
    date: str | None = Field(default=None, max_length=40)   # news: published; event: start (ISO 8601)
    ends: str | None = Field(default=None, max_length=40)   # event end
    venue: str | None = Field(default=None, max_length=300)


class DeleteIn(BaseModel):
    ids: list[str]


class InternalQuery(BaseModel):
    terms: list[str]
    path: list[str] = []                     # nodes this query passed through (guards against cycles)
    timeout: float = 2.0                     # time this node has to answer, children included
    bbox: list[float] | None = None
    circle: list[float] | None = None  # lat, lon, radius_km
    near: list[float] | None = None    # lat, lon
    half_life_km: float = 500.0
    stats: dict[str, Any] | None = None
    k: int = 10
    kind: str | None = None
    date_from: str | None = None
    sort: str = "relevance"
    today: str | None = None                 # the coordinator's date, so all regions rank alike
    past_events: bool = False
    expand: bool = False                     # phase 1: also report related indexed words
    groups: list[list[tuple[str, float]]] | None = None  # phase 2: expanded, weighted terms


class LoginIn(BaseModel):
    password: str = Field(max_length=500)


class HostIn(BaseModel):
    host: str = Field(max_length=300)


class DismissIn(BaseModel):
    host: str = Field(max_length=300)
    reason: str | None = Field(default=None, max_length=30)  # one of sites.DISMISS_REASONS
    note: str = Field(default="", max_length=300)


class PlacesIn(BaseModel):
    names: list[dict[str, Any]] = Field(max_length=2000)
    postcodes: list[str] | None = Field(default=None, max_length=500)


class FetchPlacesIn(BaseModel):
    code: str | None = Field(default=None, max_length=10)


class ParentIn(BaseModel):
    url: str = Field(max_length=300)


class OsmBoundaryIn(BaseModel):
    osm: str = Field(pattern=r"^relation/\d{1,12}$")  # an OpenStreetMap boundary (osm.boundaries)


class RegionIn(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    geojson: dict[str, Any] | None = None


class Gossip(BaseModel):
    peers: list[dict[str, Any]]
    sender: str = ""  # the address of the node gossiping: it holds the outlines it tells about


class Changed(BaseModel):
    """Index versions pushed up by a child: {crawl node id: [boot ms, writes]}."""
    changes: dict[str, list[int]] = Field(default_factory=dict, max_length=10_000)


# ---------------------------------------------------------------- config
GZIP_MIN = 1000  # bytes; smaller answers are sent as they are
STATIC = Path(__file__).parent / "static"
ASSETS = {"app.css": "text/css; charset=utf-8", "app.js": "text/javascript; charset=utf-8",
          "theme.js": "text/javascript; charset=utf-8"}


def version_of(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()[:12]


def page(pages: Pages, lang: str, colors: str = "") -> str:
    """The page in a language (compiled from index.html, see i18n.py), with each asset's address
    carrying its content hash, and the colours the operator set (settings.py), after the
    stylesheet so they win over the theme's. The assets are read on every request, so an edit
    shows without a restart; the files are small."""
    html = pages.get(lang)
    for name in ASSETS:
        html = html.replace(f'"/static/{name}"', f'"/static/{name}?v={version_of((STATIC / name).read_bytes())}"')
    if colors:
        html = html.replace("</head>", f'<style id="node-colors">{colors}</style>\n</head>', 1)
    return html


class Config:
    def __init__(self) -> None:
        e = os.environ.get
        self.url = e("GEOFED_URL", "http://127.0.0.1:8000")
        self.domain = e("GEOFED_DOMAIN")
        host = (urlsplit(self.url).hostname or "").lower()
        base = (self.domain or "").strip(".").lower()
        # under a domain the id is the first label of the node's name: vught.noord-brabant.geofed.nl → vught
        derived = host.split(".", 1)[0] if base and host.endswith("." + base) else None
        self.data_dir = e("GEOFED_DATA_DIR")
        # addresses ↔ spots: "pdok" (the BAG in the Netherlands, Nominatim for the rest) or "nominatim"
        self.geocoder = e("GEOFED_GEOCODER", "pdok")
        if self.geocoder not in GEOCODERS:
            raise ValueError(f"GEOFED_GEOCODER must be one of {', '.join(GEOCODERS)}")
        self.index_backend = e("GEOFED_INDEX", "memory")  # "memory" or "sqlite" (large crawl nodes)
        if self.index_backend not in BACKENDS:
            raise ValueError(f"GEOFED_INDEX must be one of {', '.join(BACKENDS)}")
        self.node_id = e("GEOFED_NODE_ID") or derived or self._lasting_id()
        region = e("GEOFED_REGION")
        if region and Path(region).exists():
            self.region = Region(json.loads(Path(region).read_text()))
        elif region and region.count(",") == 3:
            self.region = Region.from_bbox(BBox.parse(region))
        else:
            self.region = Region.from_bbox(BBox(-180, -90, 180, 90))
        self.seeds = [s.strip() for s in e("GEOFED_SEEDS", "").split(",") if s.strip()]
        # aggregator nodes: the ids of the regions directly below this one
        self.children = [c.strip() for c in e("GEOFED_CHILDREN", "").split(",") if c.strip()]
        # "crawl" holds an index; "aggregator" holds none and asks its children. Fixed at
        # startup: an aggregator whose last child is removed is still an aggregator.
        # ("gemeente", the crawl node's role before, still works.)
        self.role = role_of(e("GEOFED_ROLE"), bool(self.children))
        if self.role not in ROLES:
            raise ValueError("GEOFED_ROLE must be 'crawl' or 'aggregator'")
        # aggregators keep their editable list of children here (GEOFED_CHILDREN seeds it once)
        self.children_file = e("GEOFED_CHILDREN_FILE") or (
            os.path.join(self.data_dir, "children.json") if self.data_dir else None)
        self.gossip_interval = float(e("GEOFED_GOSSIP_INTERVAL", "1.0"))
        self.fail_after = float(e("GEOFED_FAIL_AFTER", "5.0"))
        self.timeout = float(e("GEOFED_TIMEOUT", "2.0"))
        # searches answered from memory while no crawl node below changed (0: none)
        self.result_cache = int(e("GEOFED_RESULT_CACHE", "256"))
        # the page's language, and the ones it is served in (each needs geofed/locales/<lang>/):
        # a visitor gets the best match for the browser, or picks one (?lang=, kept in a cookie)
        self.lang = e("GEOFED_LANG", "nl").strip().lower()
        self.langs = check_langs(self.lang, [x.strip().lower() for x in e("GEOFED_LANGS", self.lang).split(",") if x.strip()])
        self.sites_file = None if self.role == "aggregator" else e("GEOFED_SITES_FILE") or (
            os.path.join(self.data_dir, "sites.json") if self.data_dir else None)
        # the aggregator this node asked to join (membership.py)
        self.parent_file = e("GEOFED_PARENT_FILE") or (
            os.path.join(self.data_dir, "parent.json") if self.data_dir else None)
        self.admin_file = e("GEOFED_ADMIN_FILE") or (
            os.path.join(self.data_dir, "admin.json") if self.data_dir else None)
        # the owner's contact details and the crawler's User-Agent
        self.settings_file = e("GEOFED_SETTINGS_FILE") or (
            os.path.join(self.data_dir, "settings.json") if self.data_dir else None)
        # an outline or name set on the settings page; GEOFED_REGION stays the original
        self.region_override_file = e("GEOFED_REGION_OVERRIDE") or (
            os.path.join(self.data_dir, "region.geojson") if self.data_dir else None)


    def _lasting_id(self) -> str:
        """No id given: make one up once and keep it in the data dir, so it survives restarts."""
        new = "node-" + uuid.uuid4().hex[:6]
        if not self.data_dir:
            return new
        f = Path(self.data_dir) / "node_id"
        if f.exists() and f.read_text().strip():
            return f.read_text().strip()
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(new)
        return new


# ---------------------------------------------------------------- query expansion
FUZZY_WEIGHT, COMPOUND_WEIGHT = 0.8, 0.5
OVERSAMPLE = 3  # every level passes on its best 3·k: hits whose rank changes with the larger statistics
# A spelling variant counts for a word when the word occurs nowhere, or FUZZY_RATIO times less
# often than the variant: then it is most likely a typo, even one that made it onto a page.
# A variant must itself be in at least FUZZY_MIN_DF documents: a word seen once is often a
# typo too, and is never offered as a correction (it can still be searched for by itself).
# Only the top knows the whole tree's counts: below it (LENIENT) a variant already counts when
# it is in a document and at least as common as the word, and the top drops what does not
# hold up. The word itself, rarer, still scores above such a variant, so its hits stay in.
FUZZY_RATIO, FUZZY_MIN_DF = 10, 2
LENIENT = {"min_df": 1, "ratio": 1}


def corrects(df_word: int, df_variant: int, min_df: int = FUZZY_MIN_DF, ratio: float = FUZZY_RATIO) -> bool:
    """Whether a spelling variant counts for a word, given their document frequencies."""
    return df_variant >= min_df and (df_word == 0 or df_variant >= ratio * df_word)


# ---- word forms (see index.index_terms): what a query word also matches, at most at this weight
STEM_WEIGHT = 0.9  # the same stem: markt ↔ markten, fiets ↔ fietsen
JOIN_WEIGHT = 0.8  # two query words written as one: "kerst markt" → kerstmarkt
PART_WEIGHT = 0.6  # inside a compound (markt in kerstmarkt), or a part of a query compound (kerstmarkt → kerst, markt)


def form_candidates(terms: list[str]) -> set[str]:
    """Every term word_forms may ask the document frequency of."""
    out: set[str] = set()
    for t in terms:
        s = stem(t)
        out |= {s, STEM + s, PART + s} | split_candidates(t)
    for a, b in zip(terms, terms[1:]):
        out |= {a + link + b for link in LINKS}
    return out


def word_forms(terms: list[str], df: Callable[[str], int]) -> dict[str, list[tuple[str, float]]]:
    """Per query word the other forms it matches, with their weight: its stem as a word and as
    a stem of other words, the compounds it is part of, the compound it makes with the next or
    previous query word, and the parts of a query compound. Only forms that occur (df(term))."""
    out: dict[str, dict[str, float]] = {t: {} for t in terms}
    for t in out:
        s = stem(t)
        forms = {s: STEM_WEIGHT, STEM + s: STEM_WEIGHT, PART + s: PART_WEIGHT}
        for p in split_compound(t, lambda x: df(x) >= SPLIT_MIN_DF) or ():
            forms.setdefault(p, PART_WEIGHT)
            forms.setdefault(STEM + stem(p), PART_WEIGHT)
        out[t].update({f: w for f, w in forms.items() if f != t and df(f)})
    for a, b in zip(terms, terms[1:]):
        for link in LINKS:
            if df(joined := a + link + b):
                for t in (a, b):
                    out[t][joined] = max(out[t].get(joined, 0.0), JOIN_WEIGHT)
                break
    return {t: sorted(fs.items()) for t, fs in out.items() if fs}


KNOWN_BONUS = 2.3  # a spelling variant that is a name in the region (places, streets, sites): as if 10 times more common


def likely_first(word: str, variants: Iterable[str], df: Callable[[str], int], known: Collection[str] = ()) -> list[str]:
    """Spelling variants of word, the most likely meant first (index.spelling_score): common,
    a cheap mistake away, and a name in the region."""
    return sorted(variants, key=lambda w: (-spelling_score(word, w, df(w), KNOWN_BONUS if w in known else 0.0), w))


def expand_query(terms: list[str], variants: dict[str, dict[str, str]], stats: Stats,
                 max_fuzzy: int = 3, max_compound: int = 5, rule: dict[str, Any] | None = None,
                 known: Collection[str] = (), forms: dict[str, list[tuple[str, float]]] | None = None
                 ) -> tuple[list[list[tuple[str, float]]], dict[str, list[str]], dict[str, list[str]]]:
    """Turn each query term into a weighted group of alternatives.

    * Spelling variants for a word that occurs nowhere, or far less often than the variant
      (see corrects): a typo or a different spelling (adventzondag → adventszondag).
    * Compound words that start or end with the term are always added, at lower weight:
      "zondag" also finds "adventszondag", "kamp" also "kampvught".
    Exact matches keep weight 1, so they still rank first. rule: corrects()'s thresholds (a
    crawl node passes LENIENT: only the whole tree knows how often a word occurs); known: the
    region's names, preferred spelling variants (see likely_first); forms: other forms of the
    word (word_forms). Scoring keeps every alternative below the word (index.weighted).
    Returns (groups, {term: [all variants used]}, {term: [spelling variants used]}).
    """
    df: Callable[[str], int] = lambda w: stats.df.get(w, 0)
    groups: list[list[tuple[str, float]]] = []
    expanded: dict[str, list[str]] = {}
    spelling: dict[str, list[str]] = {}
    for t in terms:
        vs = variants.get(t, {})
        by_df: Callable[[str], list[str]] = lambda kind: sorted((w for w, k in vs.items() if k == kind), key=lambda w: (-df(w), w))
        fuzzy = likely_first(t, (w for w, k in vs.items() if k == "fuzzy" and corrects(df(t), df(w), **(rule or {}))),
                             df, known)[:max_fuzzy]
        compound = by_df("compound")[:max_compound]
        g = [(t, 1.0)] + [(w, FUZZY_WEIGHT) for w in fuzzy] + [(w, COMPOUND_WEIGHT) for w in compound]
        have = {w for w, _ in g}
        g += [(f, w) for f, w in (forms or {}).get(t, ()) if f not in have]
        groups.append(g)
        if len(g) > 1:
            expanded[t] = [w for w, _ in g[1:]]
        if fuzzy:
            spelling[t] = fuzzy
    return groups, expanded, spelling


# ---------------------------------------------------------------- node
class Node:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        # only crawl nodes keep documents; an aggregator's index stays empty and in memory
        # an aggregator stores nothing: always the (empty) in-memory index
        self.index = (LocalIndex(None) if cfg.role == "aggregator"
                      else open_index(cfg.data_dir, cfg.index_backend))
        self.domain = Domain(cfg.domain, cfg.url, cfg.node_id)
        self.admin = Admin(cfg.admin_file, public=self.domain.enabled, env_password=os.environ.get("GEOFED_ADMIN_PASSWORD"))
        self.registry = Registry(Peer(cfg.node_id, cfg.url, cfg.region, role=cfg.role), cfg.fail_after)
        self._outlines: asyncio.Task[None] | None = None  # fetching the outlines gossip says changed
        self.registry.accept = self.domain.accepts  # gossip only from names under the domain
        self.registry.scope = self.domain.in_scope  # and only about itself, its subtree, parent and siblings
        self.area = AreaStore(self, cfg.region_override_file)  # may replace cfg.region
        self.children = ChildManager(self, cfg.children_file if cfg.role == "aggregator" else None,
                                     cfg.children if cfg.role == "aggregator" else [])
        self.http: httpx.AsyncClient | None = None
        self.latency = Latency()  # each child's recent answer times, to stop waiting for a slow one
        # ---- result cache (see search): keyed by the index versions of the crawl nodes asked
        self._boot_ms = time.time_ns() // 1_000_000  # so a restarted crawl node's versions are higher
        self._loop: asyncio.AbstractEventLoop | None = None  # where index writes are announced
        self._results: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        self._announced: dict[str, tuple[int, int]] = {}  # index versions still to tell the parents
        self._pusher: asyncio.Task[None] | None = None
        if self.is_leaf:
            self.registry.me.index_v = (self._boot_ms, self.index.version)
            self.index.on_change = self._index_changed
        self.settings = NodeSettings(cfg.settings_file, cfg.url, crawl_settings()["user_agent"])
        self.registry.me.colors = self.settings.colors()
        self.geocoder = ReverseGeocoder(self, os.path.join(cfg.data_dir, "geocache.json") if cfg.data_dir else None,
                                        os.environ.get("GEOFED_NOMINATIM", "https://nominatim.openstreetmap.org/reverse"),
                                        cfg.geocoder, os.environ.get("GEOFED_PDOK", PDOK),
                                        db=NodeDB.beside(cfg.sites_file) if cfg.sites_file else None)
        self.membership = Membership(self, cfg.parent_file)
        # the place names of this node's region: which articles of general websites are about it (places.py)
        self.places = PlaceList(self, os.path.join(cfg.data_dir, "places.json") if cfg.data_dir else None)
        self.sites = SiteManager(self, cfg.sites_file)
        self.sites.sync()  # the config's seeds into the list (once), and an entry for unclaimed documents
        # the searches here that found nothing or little (missed.py): in the node database, also on
        # an aggregator, which has no site list (its node.sqlite is in the data dir)
        self.missed = MissedLog(self.sites.db if cfg.sites_file or not cfg.data_dir
                                else NodeDB.at(os.path.join(cfg.data_dir, NODE_DB)))
        # for the operator (system.py): since when, how many searches, their recent answer times
        self.started = time.time()
        self.counts: Counter[str] = Counter()
        self.took: deque[float] = deque(maxlen=1000)

    @property
    def id(self) -> str:
        return self.cfg.node_id

    @property
    def is_leaf(self) -> bool:
        return self.cfg.role == CRAWL

    @property
    def client(self) -> httpx.AsyncClient:
        """The HTTP client to other nodes (made when the app starts)."""
        if self.http is None:
            raise RuntimeError("the node's HTTP client is not started yet")
        return self.http

    @property
    def cached_results(self) -> int:
        """How many search answers the result cache holds."""
        return len(self._results)

    @property
    def ready(self) -> bool:
        """Set up enough to join the federation: it has a region of its own."""
        return self.area.configured

    # ---- gossip -------------------------------------------------------
    def _refresh_self(self) -> None:
        self.registry.me.colors = self.settings.colors()  # an aggregator draws this region in them
        if self.is_leaf:
            self.registry.me.extent = self.index.extent(self.id)
            self.registry.me.doc_count = self.index.count({self.id})
        else:  # for the map: the documents held by the crawl nodes below
            reg = self.registry
            self.registry.me.doc_count = sum(reg.peers[i].doc_count for i in reg.leaves_under(reg.me))

    async def gossip_loop(self) -> None:
        self._loop = asyncio.get_running_loop()  # index writes in worker threads announce here
        while True:
            try:
                self.registry.tick()
                self.registry.hidden = not self.ready  # not set up: don't show up anywhere yet
                if self.ready:
                    await asyncio.to_thread(self._refresh_self)  # walks all documents: not on the loop
                    targets = [p.url for p in self.registry.gossip_targets()]
                    parent = self.membership.parent_url
                    if len(self.registry.peers) == 1:
                        targets = list(self.cfg.seeds)  # bootstrap / rejoin via seeds
                    if parent and parent not in targets:
                        targets.append(parent)  # keep the parent informed, so it sees the request
                    await asyncio.gather(*(self._gossip_with(u) for u in targets if u != self.cfg.url))
                    if not (self._outlines and not self._outlines.done()):
                        self._outlines = asyncio.create_task(self._fetch_outlines())
                    if not self.is_leaf:
                        self.children.admit_by_name()
            except Exception:  # never let the loop die
                log.exception("gossip round failed")
            await asyncio.sleep(self.cfg.gossip_interval)

    async def _gossip_with(self, url: str) -> None:
        try:
            r = await self.client.post(f"{url}/federation/gossip",
                                     json={"peers": self.registry.snapshot(to=url), "sender": self.cfg.url},
                                     timeout=1.0)
            self.registry.merge(r.json()["peers"], source=url)
        except Exception:
            pass  # unreachable peers simply stop advancing their heartbeat

    async def _fetch_outlines(self, at_once: int = 5) -> None:
        """The outlines gossip says have changed (or never arrived): from the peer itself, else
        from the node that told us about it. A failure waits a while before the next try."""
        async def one(p: Peer) -> None:
            for base in dict.fromkeys(u for u in (p.url, p.source) if u and u != self.cfg.url):
                try:
                    r = await self.client.get(f"{base}/federation/region/{p.id}", timeout=3.0)
                    if r.status_code == 200 and r.json().get("region_v") == p.region_v:
                        p.set_region(Region(r.json()["region"]))
                        return
                except Exception:
                    continue
            p.retry_at = time.monotonic() + 30
        await asyncio.gather(*(one(p) for p in self.registry.outdated()[:at_once]))

    # ---- writes -------------------------------------------------------
    # A crawl node indexes only what lies in its own region; it does not pass documents on
    # to other nodes. Aggregators accept no documents at all. So whoever crawls for a region
    # has to do it on that region's crawl node: a province cannot crawl on behalf of the
    # crawl nodes below it.
    def accepts(self, doc: dict[str, Any]) -> str | None:
        """None if this node stores the document, else the reason it does not."""
        if not self.is_leaf:
            return "aggregator"
        if not self.ready:
            return "not set up: choose this node's region on its settings page first"
        if self.sites.is_excluded(doc.get("url")):
            return "excluded"  # removed from this node's sites
        loc = doc.get("location")
        if not loc:
            return None  # no location: it was sent here, so it belongs to this node
        owner = self.registry.owner_for_point(loc["lat"], loc["lon"])
        if owner is None or owner.id != self.id:
            return f"belongs to {owner.id}" if owner else "outside every crawl node"
        return None

    async def ingest(self, docs: list[dict[str, Any]], adopt: bool = True) -> dict[str, Any]:
        """adopt: attach documents to the entry for their website in the Sites list (a crawl
        started here attaches them to its own site instead)."""
        self._loop = asyncio.get_running_loop()
        result: dict[str, Any] = {"stored": {}, "rejected": {}, "ids": []}
        stored: list[dict[str, Any]] = []
        for d in docs:
            d["id"] = d.get("id") or uuid.uuid4().hex
            result["ids"].append(d["id"])
            why = self.accepts(d)
            if why:
                result["rejected"][d["id"]] = why
                continue
            stored.append(d)
            result["stored"][self.id] = result["stored"].get(self.id, 0) + 1
        if stored:  # tokenising and writing: in a worker thread, so searches and gossip go on
            await asyncio.to_thread(self.index.put_many, stored, self.id)
            await self._parents_heard()
        if adopt and stored:
            self.sites.adopt(stored)
        return result

    async def delete_everywhere(self, doc_id: str) -> dict[str, bool]:
        """Remove a document from this crawl node's index (the only place it is kept)."""
        return {self.id: await self.delete_docs([doc_id]) == 1} if self.is_leaf else {}

    async def delete_docs(self, ids: list[str]) -> int:
        """Remove these documents from the index; how many there were."""
        self._loop = asyncio.get_running_loop()
        removed = await asyncio.to_thread(lambda: sum(self.index.delete(i) for i in ids))
        if removed:
            await self._parents_heard()
        return removed

    # ---- index versions: what the result cache keys on ------------------
    # A crawl node's index version goes up with every write. It tells its parents at once (they
    # tell theirs), so a node never answers from its cache with results from before a write
    # below it; gossip carries the versions too, for a push that did not arrive.
    def _index_changed(self, version: int) -> None:
        """The index was written (called in the writer's thread)."""
        self.registry.me.index_v = (self._boot_ms, version)
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._announce, self.id, self.registry.me.index_v)
            except RuntimeError:  # the loop has just stopped
                pass

    def _announce(self, node_id: str, version: tuple[int, int]) -> None:
        """Tell the parents (soon, together with other changes) that node_id's index changed."""
        if version > self._announced.get(node_id, (0, 0)):
            self._announced[node_id] = version
        if self._pusher is None or self._pusher.done():
            self._pusher = asyncio.ensure_future(self._push_versions())

    def _parents(self) -> set[str]:
        """Who asks this node in a search: the nodes that list it as a child, and the one it joined."""
        urls = {p.url for p in self.registry.peers.values() if p is not self.registry.me and self.id in p.children}
        if self.membership.parent_url:
            urls.add(self.membership.parent_url)
        return urls

    async def _push_versions(self) -> None:
        while self._announced and self.http is not None:
            changes, self._announced = self._announced, {}
            body = {"changes": {i: list(v) for i, v in changes.items()}}
            await asyncio.gather(*(self._call(u, "/federation/changed", body, 1.0) for u in self._parents()))

    async def _parents_heard(self, wait: float = 2.0) -> None:
        """Wait (a little) until the parents have been told of the latest index versions, so a
        search right after a write finds it, also where a parent had the answer cached."""
        await asyncio.sleep(0)  # the write's announcement (queued from the worker thread) first
        if self._pusher is not None and not self._pusher.done():
            try:
                await asyncio.wait_for(asyncio.shield(self._pusher), wait)
            except Exception:
                pass  # too slow or failed: gossip tells them soon

    def changed_below(self, changes: dict[str, list[int]]) -> None:
        """Index versions pushed up by a child: kept, and passed on to this node's parents."""
        below = set(self.registry.leaves_under(self.registry.me))
        for node_id, v in changes.items():
            p = self.registry.peers.get(node_id)
            if node_id in below and p is not None and p is not self.registry.me and p.newer_index(v):
                self._announce(node_id, p.index_v)

    async def changed_below_heard(self, changes: dict[str, list[int]]) -> None:
        """changed_below, then wait until the parents heard, before the crawl node's write returns."""
        self._loop = asyncio.get_running_loop()
        self.changed_below(changes)
        await self._parents_heard()

    def _cache_key(self, q: InternalQuery) -> str | None:
        """What a search's answer depends on: the query, and which crawl nodes it reaches with their
        index versions (and which children could not be asked). None: not known well enough to
        cache (a child or crawl node not in gossip yet, or one without a version)."""
        reg = self.registry
        parts: list[list[Any]]
        if self.is_leaf:
            parts = [[self.id, list(reg.me.index_v)]]
        else:
            ask, skipped = self._children(q)
            parts = [["skipped", sorted((c, v["status"]) for c, v in skipped.items())]]
            for cid, url in ask:
                p = reg.peers.get(cid)
                if p is None:
                    return None
                parts.append(["child", cid, url])
                for leaf in reg.leaves_under(p):
                    v = reg.peers[leaf].index_v
                    if v == (0, 0):
                        return None
                    parts.append([leaf, list(v)])
        query = q.model_dump(exclude={"timeout", "path"})
        raw = json.dumps([query, parts], sort_keys=True, separators=(",", ":"))
        return hashlib.sha1(raw.encode()).hexdigest()[:20]

    # ---- federated search ----------------------------------------------
    # A search runs in two phases over the tree below this node: (1) term statistics, summed
    # over every crawl node so BM25 scores compare across regions, (2) the query itself, each
    # crawl node returning its top k and each aggregator passing on the best k of its children.
    # Nothing is cached: every search asks the crawl nodes again.
    async def _call(self, url: str, path: str, body: dict[str, Any] | None, timeout: float) -> tuple[str, Any, float]:
        """POST (or GET without a body). Returns (status, payload, ms)."""
        t0 = time.perf_counter()
        ms = lambda: round((time.perf_counter() - t0) * 1000, 1)
        try:
            r = await (self.client.post(f"{url}{path}", json=body, timeout=timeout) if body is not None
                       else self.client.get(f"{url}{path}", timeout=timeout))
            r.raise_for_status()
            return "ok", r.json(), ms()
        except httpx.TimeoutException:
            return "timeout", None, ms()
        except Exception as exc:
            return f"error: {type(exc).__name__}", None, ms()

    def _children(self, q: InternalQuery) -> tuple[list[tuple[str, str]], dict[str, dict[str, Any]]]:
        """The child regions to ask as (id, url), and a status for the ones that cannot be asked."""
        area = BBox(*q.bbox) if q.bbox else (BBox.around(*q.circle) if q.circle else None)
        ask: list[tuple[str, str]] = []
        skipped: dict[str, dict[str, Any]] = {}
        for cid in self.children.ids:
            p = self.registry.peers.get(cid)
            url = self.children.url_of(cid)
            if cid in q.path or cid == self.id:
                continue                                   # a cycle in the configuration
            if p is not None and area and not p.covers(area):
                continue                                   # outside the searched area
            if url is None:
                skipped[cid] = {"status": "unknown"}       # never seen, and no address configured
            elif p is not None and not self.registry.is_alive(p):
                skipped[cid] = {"status": "down"}          # gossip says it stopped
            else:
                ask.append((cid, url))                     # alive, or not in gossip yet: just ask
        return ask, skipped

    async def _ask(self, cid: str, url: str, endpoint: str, body: dict[str, Any], timeout: float
                   ) -> tuple[str, Any, float]:
        """Ask one child, like _call, but without waiting much longer than it usually takes:
        after its usual time ask once more (whichever answer comes first counts), after twice
        that give up and call it "slow" (see Latency). Only for a crawl node: an aggregator
        child stops waiting for its own slow crawl nodes, and so answers in time by itself;
        giving up on it sooner would lose all its crawl nodes for one."""
        p = self.registry.peers.get(cid)
        if p is None or p.role != CRAWL:
            return await self._call(url, endpoint, body, timeout)
        hedge, give_up = self.latency.deadlines(cid, timeout)
        t0 = time.perf_counter()
        took = lambda: time.perf_counter() - t0
        call = lambda: asyncio.create_task(self._call(url, endpoint, body, timeout))
        pending = {call()}
        failed: tuple[str, Any, float] | None = None
        try:
            while pending:
                until = [d for d in (hedge, give_up) if d is not None]
                wait = max(0.0, min(until) - took()) if until else None
                done, pending = await asyncio.wait(pending, timeout=wait, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    st, payload, _ = task.result()
                    if st == "ok":
                        self.latency.record(cid, took())
                        return st, payload, round(took() * 1000, 1)
                    failed = (st, payload, round(took() * 1000, 1))
                if hedge is not None and took() >= hedge:
                    hedge = None
                    if pending:  # still waiting for the first: ask again
                        pending.add(call())
                elif give_up is not None and took() >= give_up and pending:
                    self.latency.record(cid, took())  # counts with the time it was given
                    return "slow", None, round(took() * 1000, 1)
            assert failed is not None  # pending only runs out once every answer failed
            return failed
        finally:
            for task in pending:
                task.cancel()

    async def _fan_out(self, q: InternalQuery, endpoint: str, extra: dict[str, Any] | None = None
                       ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
        ask, nodes = self._children(q)
        body = {**q.model_dump(), **(extra or {}), "path": q.path + [self.id],
                "timeout": max(0.3, q.timeout - 0.2)}  # leave each level time to merge
        res = await asyncio.gather(*(self._ask(cid, url, endpoint, body, q.timeout) for cid, url in ask))
        out: list[dict[str, Any]] = []
        for (cid, _), (st, payload, ms) in zip(ask, res):
            if st == "ok":
                out.append(payload)
                nodes.update(payload.get("nodes", {}))
            else:
                nodes[cid] = {"status": st, "ms": ms}  # down, timeout, slow, error: the result is partial
        return out, nodes

    # ---- status of the tree below (live: every node is asked now) ------------
    async def status(self, path: list[str], timeout: float = 2.0) -> dict[str, Any]:
        me = self.registry.me
        out: dict[str, Any] = {"id": self.id, "name": me.name, "role": self.cfg.role, "url": self.cfg.url,
               "status": "up", "docs": me.doc_count, "contact": self.settings.contact}
        if self.is_leaf:
            return out
        path = path + [self.id]

        async def child(cid: str) -> dict[str, Any]:
            p = self.registry.peers.get(cid)
            e = self.children.entries.get(cid, {})
            base: dict[str, Any] = {"id": cid, "name": self.children.name_of(cid), "configured_url": e.get("url"),
                    "role": p.role if p else None, "url": self.children.url_of(cid),
                    "last_seen_s": round(time.monotonic() - p.updated_at, 1) if p else None,
                    # how long its searches usually take; a search stops waiting about twice that
                    "search_p95_ms": round(p95 * 1000, 1) if (p95 := self.latency.p95(cid)) is not None else None}
            if cid in path:
                return {**base, "status": "loop"}
            if not base["url"]:
                return {**base, "status": "unknown"}
            st, payload, ms = await self._call(
                base["url"], f"/federation/status?path={','.join(path)}&timeout={max(0.5, timeout - 0.4)}",
                None, timeout)
            if st != "ok":
                return {**base, "status": "down", "error": st, "ms": ms}
            return {**base, **payload, "name": self.children.name_of(cid), "ms": ms,
                    "configured_url": e.get("url"), "last_seen_s": base["last_seen_s"]}

        out["children"] = list(await asyncio.gather(*(child(c) for c in self.children.ids)))
        return out

    def _leaf_stats(self, q: InternalQuery) -> dict[str, Any]:
        t0 = time.perf_counter()
        mine = {self.id}
        variants = self.index.variants(q.terms, mine) if q.expand else {}
        extra = [v for vs in variants.values() for v in vs] + (sorted(form_candidates(q.terms)) if q.expand else [])
        out: dict[str, Any] = self.index.stats(list(q.terms) + extra, mine).to_dict()
        out["variants"] = variants
        out["nodes"] = {self.id: {"status": "ok", "ms": round((time.perf_counter() - t0) * 1000, 1)}}
        return out

    async def tree_stats(self, q: InternalQuery) -> dict[str, Any]:
        """Phase 1: document frequencies, plus (with expand) words related to the query terms,
        so the coordinator can expand the query from the numbers of the whole tree."""
        if self.is_leaf:
            return await asyncio.to_thread(self._leaf_stats, q)
        parts, nodes = await self._fan_out(q, "/internal/stats")
        stats = Stats()
        variants: dict[str, dict[str, str]] = {}
        for part in parts:
            stats.merge(Stats.from_dict(part))
            for t, vs in part.get("variants", {}).items():
                variants.setdefault(t, {}).update(vs)
        return {**stats.to_dict(), "variants": variants, "nodes": nodes}

    def _area_meets(self, q: InternalQuery) -> bool:
        """Does this node's region meet the query's bbox or circle? (documents without a
        position are about the whole region)"""
        box = BBox(*q.bbox) if q.bbox else BBox.around(*q.circle) if q.circle else None
        return box is not None and self.cfg.region.intersects_bbox(box)

    def _leaf_search(self, q: InternalQuery) -> dict[str, Any]:
        """This crawl node's part of a search (see tree_search)."""
        two_phase = q.stats is not None or q.groups is not None
        t0 = time.perf_counter()
        mine = {self.id}
        stats, groups = (Stats.from_dict(q.stats) if q.stats else None), q.groups
        expanded: dict[str, list[str]] = {}
        fuzzy: dict[str, list[str]] = {}
        known: list[str] = []
        forms: dict[str, list[tuple[str, float]]] = {}
        own: Stats | None = None  # one phase: this crawl node's own statistics
        if not two_phase:
            variants = self.index.variants(q.terms, mine) if q.terms else {}
            stats = own = self.index.stats(list(q.terms) + [v for vs in variants.values() for v in vs]
                                           + sorted(form_candidates(q.terms)), mine)
            forms = word_forms(q.terms, lambda w: own.df.get(w, 0))  # stems, compounds and their parts
            names = self.places.known_words()  # place, street and site names: preferred corrections
            known = sorted({w for vs in variants.values() for w, kind in vs.items() if kind == "fuzzy" and w in names})
            # leniently: a variant in one document here may be in more elsewhere (the top decides)
            groups, expanded, fuzzy = expand_query(q.terms, variants, stats, rule=LENIENT, known=known, forms=forms)
        hits: list[dict[str, Any]] = self.index.search(
            q.terms, stats, owners=mine,
            bbox=BBox(*q.bbox) if q.bbox else None,
            circle=cast(tuple[float, float, float], tuple(q.circle)) if q.circle else None,
            near=cast(tuple[float, float], tuple(q.near)) if q.near else None,
            half_life_km=q.half_life_km, k=q.k * OVERSAMPLE,
            groups=[[(t, w) for t, w in g] for g in groups] if groups else None,
            kind=q.kind, date_from=q.date_from, sort=q.sort,
            today=dt.date.fromisoformat(q.today) if q.today else None, past_events=q.past_events,
            area_in=self._area_meets(q), explain=not two_phase)
        for h in hits:
            h["served_by"] = self.id
            h.update(self.sites.site_of_doc(h.get("id", "")))  # site_tags (OSM), site_place for a place
            place: dict[str, Any] = h.get("site_place") or {}
            if not h.get("location") and place.get("location") and h.get("kind") not in ("event", "news"):
                h["location"] = place["location"]  # a page of a place is at that place, not about the whole area
            if not h.get("location"):
                h["area"] = self.id  # about the node's whole region
        out: dict[str, Any] = {"hits": merge_hits(hits, q.sort, q.k if two_phase else q.k * OVERSAMPLE),
               "nodes": {self.id: {"status": "ok", "ms": round((time.perf_counter() - t0) * 1000, 1),
                                   "hits": len(hits)}}}
        if own is not None:
            stats = Stats(own.n_docs, own.total_len, {t: n for t, n in own.df.items() if n})  # what occurs
            out.update(stats=stats.to_dict(), expanded=expanded, fuzzy=fuzzy, known=known,
                       forms={t: [f for f, _ in fs] for t, fs in forms.items()})
        return out

    async def tree_search(self, q: InternalQuery) -> dict[str, Any]:
        """The best hits of this node's tree, in one round trip.

        A crawl node expands the query with its own words, scores with its own statistics and
        returns its best OVERSAMPLE·k hits, each with what its score is made of, plus those
        statistics. An aggregator adds up its children's statistics, scores every hit again
        with them and passes on its best OVERSAMPLE·k; at the top that is the whole tree's
        statistics, so scores compare across crawl nodes. (With stats and groups given, the
        older two-phase way: the coordinator already summed the statistics.)"""
        two_phase = q.stats is not None or q.groups is not None
        if self.is_leaf:  # scoring is CPU work: in a worker thread, so the loop keeps answering
            return await asyncio.to_thread(self._leaf_search, q)
        parts, nodes = await self._fan_out(q, "/internal/search")
        if two_phase:
            return {"hits": merge_hits([h for part in parts for h in part["hits"]], q.sort, q.k), "nodes": nodes}
        stats = Stats()
        expanded: dict[str, list[str]] = {}
        fuzzy: dict[str, list[str]] = {}
        forms: dict[str, list[str]] = {}
        known: set[str] = set()
        for part in parts:
            stats.merge(Stats.from_dict(part.get("stats") or {"n_docs": 0, "total_len": 0, "df": {}}))
            known.update(part.get("known") or [])
            for key, into in (("expanded", expanded), ("fuzzy", fuzzy), ("forms", forms)):
                for t, ws in cast(dict[str, list[str]], part.get(key) or {}).items():
                    into[t] = list(dict.fromkeys(into.get(t, []) + ws))
        # leniently too: only the top has the whole tree's statistics
        hits = rescored([h for part in parts for h in part["hits"]], q.terms, stats, fuzzy, rule=LENIENT, forms=forms)
        return {"hits": merge_hits(hits, q.sort, q.k * OVERSAMPLE), "nodes": nodes,
                "stats": stats.to_dict(), "expanded": expanded, "fuzzy": fuzzy, "forms": forms, "known": sorted(known)}

    RESULT_TTL = 300.0  # seconds: a cached answer is not kept longer than this in any case

    async def search(self, q: str, bbox: BBox | None, circle: tuple[float, float, float] | None,
                     near: tuple[float, ...] | None, half_life_km: float,
                     k: int, timeout: float, kind: str | None = None, sort: str = "relevance",
                     upcoming: bool = False, past_events: bool = False, if_none_match: str | None = None,
                     prev: str | None = None) -> dict[str, Any]:
        """The search, answered from the result cache while no crawl node it reaches has changed.
        "etag" in the answer: its cache key (None: not cacheable); with if_none_match equal to
        it, {"not_modified": True, "etag": …} instead, without searching. A search for words,
        not limited to an area, goes into the missed log (prev: the missed search before it)."""
        out = await self._cached_search(q, bbox, circle, near, half_life_km, k, timeout, kind, sort,
                                        upcoming, past_events, if_none_match)
        self.counts["searches"] += 1
        if out.get("not_modified"):
            self.counts["not_modified"] += 1
        elif out.get("cached"):
            self.counts["cached"] += 1
        else:
            self.took.append(out["took_ms"])
            self.counts["partial"] += bool(out.get("partial"))
        if q.strip() and not bbox and not circle and k >= FEW and not out.get("partial"):
            hits = out.get("hits")
            if hits is None:  # not modified: the answer the browser has is the cached one
                hits = (self._results.get(out["etag"]) or (0, {}))[1].get("hits")
            if hits is not None:
                self.missed.record(q, len(hits), prev)
        return out

    async def _cached_search(self, q: str, bbox: BBox | None, circle: tuple[float, float, float] | None,
                             near: tuple[float, ...] | None, half_life_km: float, k: int, timeout: float,
                             kind: str | None, sort: str, upcoming: bool, past_events: bool,
                             if_none_match: str | None) -> dict[str, Any]:
        self._loop = asyncio.get_running_loop()
        t0 = time.perf_counter()
        terms = tokenize(q)
        if circle and not near and not terms:
            near = (circle[0], circle[1])  # geo-only: rank nearest first
        today = dt.date.today().isoformat()
        base = InternalQuery(
            terms=terms, timeout=timeout,
            bbox=bbox.to_list() if bbox else None, circle=list(circle) if circle else None,
            near=list(near) if near else None, half_life_km=half_life_km, k=k,
            kind=kind, sort=sort, today=today, date_from=today if upcoming else None,
            past_events=past_events)

        key = self._cache_key(base) if self.cfg.result_cache > 0 else None
        if key is not None:
            if if_none_match and if_none_match.strip('"W/ ') == key:
                return {"not_modified": True, "etag": key}
            hit = self._results.get(key)
            if hit and time.monotonic() - hit[0] < self.RESULT_TTL:
                self._results.move_to_end(key)
                return {**hit[1], "took_ms": round((time.perf_counter() - t0) * 1000, 1), "cached": True}
        out = await self._search(base, q, terms, sort, k, t0)
        out["etag"] = None if out["partial"] else key
        if key is not None and not out["partial"]:  # a partial answer is not kept: the missing one may be back
            self._results[key] = (time.monotonic(), out)
            self._results.move_to_end(key)
            while len(self._results) > self.cfg.result_cache:
                self._results.popitem(last=False)
        return out

    async def _search(self, base: InternalQuery, q: str, terms: list[str], sort: str, k: int, t0: float) -> dict[str, Any]:
        # one round: every crawl node expands and scores itself, every level scores again with the
        # statistics of its subtree, so here they are the whole tree's (see tree_search)
        res = await self.tree_search(base)
        nodes, stats = res["nodes"], Stats.from_dict(res["stats"])
        expanded, spelling = summarize_expansion(terms, res.get("expanded", {}), res.get("fuzzy", {}), stats,
                                                 known=set(res.get("known") or []))
        # the last scoring: only the variants the whole tree settled on (its most common ones)
        forms: dict[str, list[str]] = res.get("forms") or {}  # stems and compounds: always counted, never listed as "also looked for"
        allow = {t: expanded.get(t, []) + forms.get(t, []) for t in terms}
        hits = merge_hits(rescored(res["hits"], terms, stats, res.get("fuzzy", {}), allow=allow, forms=forms), sort, k)
        for h in hits:
            h.pop("_m", None)
        return {
            "query": q, "terms": terms, "expanded": expanded, "spelling": spelling,
            "coordinator": self.id,
            "took_ms": round((time.perf_counter() - t0) * 1000, 1),
            # the crawl nodes that were asked, and whether any of them did not answer
            "nodes": nodes,
            "partial": any(v["status"] != "ok" for v in nodes.values()),
            "hits": hits,
        }


def rescored(hits: list[dict[str, Any]], terms: list[str], stats: Stats, fuzzy: dict[str, list[str]],
             allow: dict[str, list[str]] | None = None, rule: dict[str, Any] | None = None,
             forms: dict[str, list[str]] | None = None) -> list[dict[str, Any]]:
    """The hits scored again with these statistics. A spelling variant only counts where it
    corrects the word in them (see corrects): a crawl node without the word looked for its
    variants, but where the word itself is common elsewhere, that is what the query meant.
    allow (at the top): per word only the variants the whole tree settled on, as one
    expansion for all would; forms: the word forms used (word_forms), never skipped."""
    df: Callable[[str], int] = lambda w: stats.df.get(w, 0)
    forms = forms or {}
    skip = [{v for v in fuzzy.get(t, []) if not corrects(df(t), df(v), **(rule or {}))} - set(forms.get(t, ()))
            for t in terms]
    only = [{t, *allow.get(t, [])} for t in terms] if allow is not None else None
    out: list[dict[str, Any]] = []
    for h in hits:
        if "_m" not in h:
            out.append(h)
            continue
        h["score"] = round(rescore(h, stats, skip, only, heads=terms), 6)
        if h["score"] > 0 or not terms:
            out.append(h)
    return out


def summarize_expansion(terms: list[str], expanded: dict[str, list[str]], fuzzy: dict[str, list[str]],
                        stats: Stats, max_fuzzy: int = 3, max_compound: int = 5, known: Collection[str] = ()
                        ) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """What the search says it also looked for, from what the crawl nodes used: spelling variants
    where they correct the word (see corrects), the likely ones first (as expand_query does;
    known: the variants that are names in a crawl node's region)."""
    df: Callable[[str], int] = lambda w: stats.df.get(w, 0)
    out: dict[str, list[str]] = {}
    spelling: dict[str, list[str]] = {}
    for t in dict.fromkeys(terms):
        fz = likely_first(t, (w for w in fuzzy.get(t, []) if corrects(df(t), df(w))), df, known)[:max_fuzzy]
        comp = sorted((w for w in expanded.get(t, []) if w not in set(fuzzy.get(t, []))), key=lambda w: (-df(w), w))[:max_compound]
        if fz or comp:
            out[t] = fz + comp
        if fz:
            spelling[t] = fz
    return out, spelling


def _same(h: dict[str, Any]) -> str:
    """What makes two hits the same: one document, or one event (the same name on the same day,
    from an agenda, the event's own page and the organiser's website)."""
    if h.get("kind") == "event" and h.get("date"):
        return "event|" + " ".join(re.findall(r"\w+", (h.get("title") or "").lower())) + "|" + h["date"][:10]
    return h["id"]


def merge_hits(hits: list[dict[str, Any]], sort: str, k: int) -> list[dict[str, Any]]:
    best: dict[str, dict[str, Any]] = {}
    for h in hits:
        key = _same(h)
        if key not in best or h["score"] > best[key]["score"]:
            best[key] = h
    if sort == "newest":
        return sorted(best.values(), key=lambda h: (h.get("date") or "", h["score"]), reverse=True)[:k]
    if sort == "soonest":
        return sorted(best.values(), key=lambda h: (h.get("date") or "9999", -h["score"]))[:k]
    return sorted(best.values(), key=lambda h: -h["score"])[:k]


# ---------------------------------------------------------------- app
def create_app(cfg: Config | None = None) -> FastAPI:
    cfg = cfg or Config()
    node = Node(cfg)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        node.http = httpx.AsyncClient()
        task = asyncio.create_task(node.gossip_loop())
        schedule = asyncio.create_task(node.sites.schedule_loop())  # sites crawled again as their types say
        yield
        task.cancel()
        schedule.cancel()
        for t in node.sites.tasks.values():
            t.cancel()
        await node.client.aclose()

    app = FastAPI(title=f"geofed node {cfg.node_id}", lifespan=lifespan)
    app.state.node = node
    # compressed for whoever accepts it: browsers, and the other nodes (httpx asks for gzip by
    # itself). Level 5: search answers stay fast; above that the gain is small and the cost not.
    app.add_middleware(GZipMiddleware, minimum_size=GZIP_MIN, compresslevel=5)

    # -- who may change this node (admin.py): searching and reading stay public
    login_lock = asyncio.Lock()

    def admin_only(request: Request):
        if node.admin.allowed(request.cookies.get(COOKIE), request.headers.get("authorization")):
            return
        if not node.admin.has_password:
            raise HTTPException(401, "this node has no admin password yet; its operator sets one with "
                                     "python -m geofed.admin set-password --data <data dir>")
        raise HTTPException(401, "log in to change this node")
    ADMIN = [Depends(admin_only)]

    @app.get("/admin/session")
    def admin_session(request: Request):
        return {"required": node.admin.required, "has_password": node.admin.has_password,
                "logged_in": node.admin.allowed(request.cookies.get(COOKIE), request.headers.get("authorization")),
                "domain": node.domain.base, "child_suffix": node.domain.host if node.domain.enabled else None}

    @app.post("/admin/login")
    async def admin_login(body: LoginIn, response: Response):
        async with login_lock:  # one attempt at a time, and a wrong one costs a second
            if not node.admin.check_password(body.password):
                await asyncio.sleep(1)
                raise HTTPException(401, "wrong password" if node.admin.has_password else "no password set on this node")
        response.set_cookie(COOKIE, node.admin.new_session(), max_age=SESSION_HOURS * 3600, path="/",
                            httponly=True, samesite="strict", secure=node.cfg.url.startswith("https://"))
        return {"logged_in": True}

    @app.post("/admin/logout")
    def admin_logout(response: Response):
        response.delete_cookie(COOKIE, path="/")
        return {"logged_in": False}

    pages = Pages(cfg.langs)

    @app.get("/", response_class=HTMLResponse)
    def ui(request: Request, lang: str | None = Query(default=None, max_length=12)):
        """The page, in the language this visitor asked for (?lang=), chose before (cookie) or
        prefers (Accept-Language), else the node's own."""
        chosen = choose_lang(cfg.langs, lang, request.cookies.get(LANG_COOKIE), request.headers.get("accept-language"))
        response = HTMLResponse(page(pages, chosen, node.settings.colors_css()), headers={
            "Cache-Control": "no-cache", "Content-Language": chosen, "Vary": "Accept-Language, Cookie"})
        if lang and lang.lower() == chosen and len(cfg.langs) > 1:  # a choice: remembered
            response.set_cookie(LANG_COOKIE, chosen, max_age=365 * 24 * 3600, path="/", samesite="lax",
                                secure=cfg.url.startswith("https://"))
        return response

    @app.get("/static/{name}")
    def static(name: str, v: str | None = None):
        """The page's stylesheet and script. The page asks for them with their content hash
        (?v=), so a browser keeps them until they change."""
        if name not in ASSETS:
            raise HTTPException(404, "not found")
        body = (STATIC / name).read_bytes()
        fresh = v is not None and v == version_of(body)
        return Response(body, media_type=ASSETS[name], headers={
            "Cache-Control": "public, max-age=31536000, immutable" if fresh else "no-cache"})

    @app.get("/health")
    def health():
        return {"id": node.id, "type": CRAWL if node.is_leaf else AGGREGATOR,
                "children": node.children.ids, "docs": node.index.count({node.id}),
                "peers_alive": len(node.registry.alive())}

    # -- the owner of this node, and how its crawler introduces itself
    @app.get("/settings")
    def get_settings():
        return {**node.settings.public(), "crawls": node.is_leaf, "node": node_info()}

    def node_info() -> dict[str, Any]:
        return {"id": node.id, "role": node.cfg.role, "ready": node.ready, "url": node.cfg.url}

    @app.put("/settings", dependencies=ADMIN)
    def put_settings(body: SettingsIn):
        try:
            out = {**node.settings.update(body), "crawls": node.is_leaf, "node": node_info()}
            node.registry.me.colors = node.settings.colors()  # told with the next gossip
            return out
        except SettingsError as exc:
            raise HTTPException(400, str(exc))

    # -- coordinates → a readable address (cached; asks PDOK or Nominatim once per spot, see geocode.py)
    @app.get("/geo/reverse", dependencies=ADMIN)
    async def reverse(lat: float = Query(..., ge=-90, le=90), lon: float = Query(..., ge=-180, le=180)):
        return {"lat": lat, "lon": lon, "address": await node.geocoder.address(lat, lon)}

    @app.get("/geo/search", dependencies=ADMIN)
    async def geo_search(q: str = Query(..., min_length=3, max_length=200)):
        """An address → matching spots inside this node's region (PDOK or Nominatim, cached)."""
        try:
            hits = await node.geocoder.search(q, node.cfg.region)
        except (httpx.HTTPError, ValueError):
            raise HTTPException(502, "adres opzoeken lukt nu niet; probeer het later opnieuw of kies op de kaart")
        return {"query": q, "results": [h for h in hits if h["inside"]], "elsewhere": sum(not h["inside"] for h in hits)}

    # -- this node's own region: its outline and name
    @app.get("/region")
    def get_region():
        return node.area.info()

    @app.put("/region", dependencies=ADMIN)
    def put_region(body: RegionIn):
        """{"name": …} renames, {"geojson": …} replaces the outline (Polygon, MultiPolygon,
        Feature or FeatureCollection); both at once is fine."""
        if body.name is None and body.geojson is None:
            raise HTTPException(400, "give a name, a geojson, or both")
        try:
            return node.area.update(body.geojson, body.name)
        except AreaError as exc:
            raise HTTPException(400, str(exc))

    @app.get("/region/osm", dependencies=ADMIN)
    async def find_osm_boundaries(q: str = Query(..., min_length=2, max_length=120)):
        """OpenStreetMap's administrative boundaries matching a name, to take the region from."""
        try:
            return {"boundaries": await osm.boundaries(node.geocoder, q)}
        except osm.OsmError as exc:
            raise HTTPException(502, str(exc))

    @app.put("/region/osm", dependencies=ADMIN)
    async def use_osm_boundary(body: OsmBoundaryIn):
        """The region's outline from an OpenStreetMap boundary (relation/…), remembered with it.
        Its name too, unless the region already has one."""
        try:
            feature = await osm.boundary(node.geocoder, body.osm)
        except osm.OsmError as exc:
            raise HTTPException(502, str(exc))
        name = None if name_of(node.cfg.region.geojson) else feature["properties"]["name"] or None
        try:
            return node.area.update(feature, name, osm=body.osm)
        except AreaError as exc:
            raise HTTPException(400, str(exc))

    @app.delete("/region", dependencies=ADMIN)
    def reset_region():
        """Back to the original region (GEOFED_REGION), outline and name."""
        return node.area.reset()

    @app.get("/admin/system", dependencies=ADMIN)
    def system():
        """Versions, storage, the process, searches since the start, the federation and the
        crawls: for the operator (system.py)."""
        return system_info(node)

    @app.get("/admin/missed", dependencies=ADMIN)
    def missed(days: int = Query(30, ge=1, le=30), limit: int = Query(100, ge=1, le=500)):
        """The searches here that found nothing or little in the last days, and what people
        searched next (counted per day, nothing about who searched; see missed.py)."""
        return node.missed.top(days, limit)

    @app.get("/contact", response_class=HTMLResponse)
    def contact_page(request: Request, lang: str | None = Query(default=None, max_length=12)):
        """Where the crawler's User-Agent points: who runs this node (the app's contact view)."""
        return ui(request, lang)

    # -- federation
    @app.get("/federation/peers")
    def peers(outlines: bool = True):
        """Every known peer; outlines=false leaves out the outlines (each has region_v: fetch one
        from /federation/region/{id} when it changes)."""
        return {"self": node.id, "peers": [
            {**(p.to_dict() if outlines else p.to_digest()), "alive": node.registry.is_alive(p)}
            for p in node.registry.peers.values()]}

    @app.get("/federation/region/{pid}")
    def peer_region(pid: str):
        """The outline of a peer, as held here (this node's own, or one fetched before)."""
        p = node.registry.peers.get(pid)
        if p is None or not p.outline_v:
            raise HTTPException(404, f"no outline of {pid!r} here")
        return {"id": p.id, "region_v": p.outline_v, "region": p.region.geojson}

    @app.post("/federation/gossip")
    def gossip(g: Gossip):
        node.registry.merge(g.peers, source=g.sender)
        return {"peers": node.registry.snapshot(to=g.sender or None)}

    @app.post("/federation/changed")
    async def changed(c: Changed):
        """A crawl node below wrote to its index: what this node cached for it is out of date."""
        await node.changed_below_heard(c.changes)
        return {"ok": True}

    # -- the place names of the node's region (places.py): which articles of general websites count
    def leaf_only():
        if not node.is_leaf:
            raise HTTPException(400, f"{node.id!r} is an aggregator: it has no place list")

    @app.get("/places")
    def get_places():
        leaf_only()
        return node.places.public()

    @app.put("/places", dependencies=ADMIN)
    def put_places(body: PlacesIn):
        leaf_only()
        try:
            return node.places.update(body.names, body.postcodes)
        except PlacesError as exc:
            raise HTTPException(400, str(exc))

    @app.post("/places/fetch", dependencies=ADMIN)
    async def fetch_places(body: FetchPlacesIn):
        """Fill the list from CBS (wijken, buurten, postcodes) and BAG (woonplaatsen) at PDOK."""
        leaf_only()
        try:
            return await node.places.fetch(body.code)
        except PlacesError as exc:
            raise HTTPException(400, str(exc))

    # -- joining: the aggregator this node hangs under (membership.py)
    def parent_info() -> dict[str, Any]:
        info = node.membership.info()
        return {**info, "state": "setup" if not node.ready and info["url"] else info["state"], "node": node_info()}

    @app.get("/federation/parent")
    def get_parent():
        return parent_info()

    @app.put("/federation/parent", dependencies=ADMIN)
    async def put_parent(body: ParentIn):
        try:
            await node.membership.set_parent(body.url)
        except MembershipError as exc:
            raise HTTPException(400, str(exc))
        return parent_info()

    @app.delete("/federation/parent", dependencies=ADMIN)
    def delete_parent():
        try:
            node.membership.clear()
        except MembershipError as exc:
            raise HTTPException(400, str(exc))
        return parent_info()

    @app.get("/federation/route")
    def route(lat: float, lon: float):
        p = node.registry.owner_for_point(lat, lon)  # the crawl node that stores documents here
        return {"owner": p.id if p else None, "url": p.url if p else None}

    @app.get("/federation/status")
    async def status(path: str = "", timeout: float = Query(2.0, gt=0, le=10)):
        """This node and, for an aggregator, every region below it, checked live."""
        return await node.status([p for p in path.split(",") if p], timeout)

    # -- an aggregator's child regions
    def aggregator_only():
        if node.is_leaf:
            raise HTTPException(400, f"{node.id!r} is a crawl node; it has no child regions")

    @app.get("/children")
    def list_children():
        aggregator_only()
        reg = node.registry
        return {"region": node.id, "children": [
            {**e, "display_name": node.children.name_of(e["id"]),
             "role": reg.peers[e["id"]].role if e["id"] in reg.peers else None,
             "alive": reg.is_alive(reg.peers[e["id"]]) if e["id"] in reg.peers else False}
            for e in node.children.entries.values()],
            "requests": [{"id": p.id, "name": p.name, "url": p.url, "role": p.role}
                         for p in node.children.requests()],
            "declined": sorted(node.children.declined)}

    @app.post("/children/{cid}/decline", dependencies=ADMIN)
    def decline_child(cid: str):
        """Turn down a node that asked to join; it is no longer listed as a request."""
        aggregator_only()
        node.children.decline(cid)
        return {"declined": cid}

    @app.post("/children", dependencies=ADMIN)
    def add_child(body: ChildIn):
        aggregator_only()
        try:
            return node.children.upsert(body)
        except ChildError as exc:
            raise HTTPException(400, str(exc))

    @app.delete("/children/{cid}", dependencies=ADMIN)
    def remove_child(cid: str):
        aggregator_only()
        try:
            return {"removed": node.children.remove(cid)}
        except KeyError:
            raise HTTPException(404, f"{cid!r} is not a child of {node.id!r}")

    # -- documents: only a crawl node takes them, and only for its own region
    def crawl_node_only(what: str):
        if not node.is_leaf:
            raise HTTPException(403, f"{node.id!r} is an aggregator and holds no documents; "
                                     f"{what} on the crawl node for that region")

    @app.post("/documents", dependencies=ADMIN)
    async def put_one(doc: DocIn):
        crawl_node_only("send documents")
        return await node.ingest([doc.model_dump()])

    @app.post("/documents/bulk", dependencies=ADMIN)
    async def put_bulk(docs: list[DocIn]):
        crawl_node_only("send documents")
        return await node.ingest([d.model_dump() for d in docs])

    @app.post("/documents/delete", dependencies=ADMIN)
    async def delete_many(body: DeleteIn):
        crawl_node_only("delete documents")
        return {"removed": await node.delete_docs(body.ids)}

    @app.delete("/documents/{doc_id}", dependencies=ADMIN)
    async def delete(doc_id: str):
        crawl_node_only("delete documents")
        return {"removed": await node.delete_everywhere(doc_id)}

    # -- the crawl list. A node manages and crawls only its own sites: there is no
    #    forwarding, so no node can start a crawl on another, and aggregators have none.
    async def at_region[T](rid: str, request: Request, local: Callable[[], Awaitable[T]],
                           body: dict[str, Any] | None = None) -> T:
        if rid != node.id:
            peer = node.registry.peers.get(rid)
            where = f" ({peer.url})" if peer else ""
            raise HTTPException(403, f"the sites of {rid!r} are managed on its own node{where}, not on {node.id!r}")
        crawl_node_only("sites are added and crawled")
        try:
            return await local()
        except KeyError:
            raise HTTPException(404, "no such site")
        except SiteError as exc:
            raise HTTPException(400, str(exc))

    @app.get("/regions/{rid}/sites")
    async def list_sites(rid: str, request: Request):
        async def local():
            # visitors see the crawl list; suggestions, turned-down and removed websites are the operator's
            if not node.admin.allowed(request.cookies.get(COOKIE), request.headers.get("authorization")):
                return {"region": node.id, "sites": node.sites.list(operator=False), "excluded": [], "suggestions": [], "dismissed": []}
            return {"region": node.id, "sites": node.sites.list(), "excluded": node.sites.excluded,
                    "suggestions": node.sites.suggestion_list(), "dismissed": node.sites.dismissed_list(),
                    "osm_import": node.sites.osm_import}
        return await at_region(rid, request, local)

    @app.post("/regions/{rid}/sites/proposals")
    async def propose_site(rid: str, body: ProposalIn, request: Request):
        """Public: a visitor proposes a website. It joins the suggestions for the operator to add
        or turn down; nothing is fetched on a visitor's word (see SiteManager.propose)."""
        async def local():
            try:
                return node.sites.propose(body)
            except Busy:
                raise HTTPException(429, "Er zijn net veel voorstellen binnengekomen; probeer het later nog eens.")
        return await at_region(rid, request, local)

    @app.post("/regions/{rid}/sites/suggestions/dismiss", dependencies=ADMIN)
    async def dismiss_suggestion(rid: str, body: DismissIn, request: Request):
        """A suggested website that does not belong in the list: no longer suggested, and why."""
        async def local():
            return node.sites.dismiss(body.host, body.reason, body.note)
        return await at_region(rid, request, local)

    @app.post("/regions/{rid}/sites/suggestions/undismiss", dependencies=ADMIN)
    async def undismiss_suggestion(rid: str, body: HostIn, request: Request):
        """A dismissed suggestion back among the suggestions."""
        async def local():
            return node.sites.undismiss(body.host)  # not dismissed: 404
        return await at_region(rid, request, local)

    @app.post("/regions/{rid}/sites", dependencies=ADMIN)
    async def add_site(rid: str, body: SiteIn, request: Request):
        async def local():
            return node.sites.add(body)
        return await at_region(rid, request, local, body.model_dump())

    @app.post("/regions/{rid}/sites/osm-import", dependencies=ADMIN)
    async def import_from_osm(rid: str, request: Request):
        """The places in the region that link to a website, from OpenStreetMap: attached to the
        entries in the list, the other websites suggested (SiteManager.import_osm)."""
        async def local():
            if not node.ready:
                raise SiteError("deze node heeft nog geen gebied: kies dat eerst bij Instellingen")
            try:
                found, outside = await osm.places(node.client, node.settings.user_agent(), node.cfg.region)
            except osm.OsmError as exc:
                raise HTTPException(502, str(exc))
            return node.sites.import_osm(found, outside)
        return await at_region(rid, request, local)

    @app.post("/regions/{rid}/sites/crawl", dependencies=ADMIN)
    async def crawl_all_sites(rid: str, request: Request):
        """Crawl every entry of the list."""
        async def local():
            return node.sites.start_all()
        return await at_region(rid, request, local)

    @app.patch("/regions/{rid}/sites/{site_id}", dependencies=ADMIN)
    async def edit_site(rid: str, site_id: str, body: SiteEdit, request: Request):
        async def local():
            return node.sites.edit(site_id, body)
        return await at_region(rid, request, local)

    @app.post("/regions/{rid}/sites/{site_id}/crawl", dependencies=ADMIN)
    async def crawl_site(rid: str, site_id: str, request: Request):
        async def local():
            return node.sites.start(site_id)
        return await at_region(rid, request, local)

    @app.post("/regions/{rid}/sites/include", dependencies=ADMIN)
    async def include_site(rid: str, body: dict[str, Any], request: Request):
        """Put a removed site back in the list, with its settings: {"url": …}."""
        async def local():
            return node.sites.include(str(body.get("url", "")))
        return await at_region(rid, request, local)

    @app.delete("/regions/{rid}/sites/excluded", dependencies=ADMIN)
    async def forget_site(rid: str, request: Request, url: str = Query(...)):
        """Drop the record of a removed site: no longer listed, no longer blocked."""
        async def local():
            return node.sites.forget(url)
        return await at_region(rid, request, local)

    @app.delete("/regions/{rid}/sites/{site_id}", dependencies=ADMIN)
    async def remove_site(rid: str, site_id: str, request: Request, keep_docs: bool = False):
        async def local():
            return await node.sites.remove(site_id, keep_docs)
        return await at_region(rid, request, local)

    # -- internal (node-to-node)
    @app.post("/internal/stats")
    async def internal_stats(q: InternalQuery):
        return await node.tree_stats(q)

    @app.post("/internal/search")
    async def internal_search(q: InternalQuery):
        return await node.tree_search(q)

    # -- public search
    @app.get("/search")
    async def search(
        request: Request, response: Response,
        q: str = "",
        bbox: str | None = Query(None, description="minLon,minLat,maxLon,maxLat"),
        lat: float | None = None, lon: float | None = None,
        radius_km: float | None = Query(None, gt=0),
        near: str | None = Query(None, description="lat,lon — boost results near this point"),
        half_life_km: float = Query(500.0, gt=0),
        k: int = Query(10, ge=1, le=100),
        timeout: float = Query(None, gt=0),
        kind: Literal["page", "news", "event"] | None = None,
        sort: Literal["relevance", "newest", "soonest"] = "relevance",
        upcoming: bool = Query(False, description="events: only those that have not ended"),
        past_events: bool = Query(False, description="also return events that ended before today"),
        prev: str | None = Query(None, max_length=200, description="the search just before this one, if it "
                                 "found nothing or little (the missed log: what people searched next)"),
    ):
        try:
            b = BBox.parse(bbox) if bbox else None
            near_pt = tuple(float(x) for x in near.split(",")) if near else None
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        circle = None
        if radius_km is not None:
            if lat is None or lon is None:
                raise HTTPException(400, "radius_km needs lat and lon")
            circle = (lat, lon, radius_km)
        if not q and not b and not circle and not kind:
            raise HTTPException(400, "give q, kind, bbox or lat/lon/radius_km")
        res = await node.search(q, b, circle, near_pt, half_life_km, k, timeout or cfg.timeout,
                                kind, sort, upcoming, past_events,
                                if_none_match=request.headers.get("if-none-match") if request else None, prev=prev)
        # the ETag stands for the index versions of the crawl nodes asked: the same until one changes
        headers = {"ETag": f'"{res["etag"]}"', "Cache-Control": "no-cache"} if res.get("etag") else {}
        if res.get("not_modified"):
            return Response(status_code=304, headers=headers)
        response.headers.update(headers)
        return res

    return app


