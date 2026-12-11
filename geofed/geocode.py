"""Addresses ↔ coordinates, for placing a site: "Taalstraat 1, 5261 BD Vught" and back.

Two services, chosen with GEOFED_GEOCODER:

* "pdok" (default): in the Netherlands, PDOK's Locatieserver (the BAG, the official register
  of addresses; free, no rate limit, used with a few requests at a time). What it does not
  find, and anything outside the Netherlands, goes to Nominatim.
* "nominatim": only OpenStreetMap's Nominatim, as before.

Nominatim is asked as its usage policy asks: with the node's own User-Agent (the owner's
contact details, see settings.py), at most one request per second. Every answer is cached in
the node database (nodedb.py, table geocache; a geocache.json of before is taken over), so
each spot is asked once. Answers expire: an address after a year (streets get renamed), "not
found" after a week (the register may have it by then).
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from .nodedb import NodeDB, dumps, imported

if TYPE_CHECKING:
    from .geo import Region
    from .node import Node

log = logging.getLogger("geofed.geocode")
NOMINATIM = "https://nominatim.openstreetmap.org/reverse"
PDOK = "https://api.pdok.nl/bzk/locatieserver/search/v3_1"
GEOCODERS = ("pdok", "nominatim")
SEARCH_LIMIT = 6
PDOK_AT_ONCE = 4             # fair use: a few requests at a time
FOUND_TTL_S = 365 * 86400  # a cached address is asked again after a year
EMPTY_TTL_S = 7 * 86400    # "nothing there" after a week
PDOK_REVERSE_M = 50          # a reverse lookup takes the nearest address within this distance
PDOK_FIELDS = "type,weergavenaam,straatnaam,huis_nlt,postcode,woonplaatsnaam,centroide_ll,afstand"
NL = (3.2, 50.7, 7.3, 53.7)  # lon/lat box around the Netherlands


def in_nl(lat: float, lon: float) -> bool:
    return NL[0] <= lon <= NL[2] and NL[1] <= lat <= NL[3]


def pdok_address(d: dict[str, Any]) -> str | None:
    """A Locatieserver result as "Taalstraat 1, 5261 BD Vught" (the way Nominatim's read)."""
    street = " ".join(x for x in (d.get("straatnaam"), d.get("huis_nlt")) if x)
    pc = (d.get("postcode") or "").replace(" ", "")
    pc = f"{pc[:4]} {pc[4:]}" if len(pc) == 6 else pc
    place = " ".join(x for x in (pc, d.get("woonplaatsnaam")) if x)
    return ", ".join(x for x in (street, place) if x) or d.get("weergavenaam")


def pdok_point(d: dict[str, Any]) -> tuple[float, float] | None:
    """centroide_ll "POINT(5.2934 51.6553)" → (lat, lon)."""
    try:
        lon, lat = d["centroide_ll"].removeprefix("POINT(").rstrip(")").split()
        return round(float(lat), 6), round(float(lon), 6)
    except (KeyError, ValueError):
        return None


def format_address(a: dict[str, Any]) -> str | None:
    street = " ".join(x for x in (a.get("road") or a.get("pedestrian") or a.get("footway"), a.get("house_number")) if x)
    town = a.get("city") or a.get("town") or a.get("village") or a.get("hamlet") or a.get("municipality")
    place = " ".join(x for x in (a.get("postcode"), town) if x)
    parts = [x for x in (street, place) if x]
    return ", ".join(parts) or None


class ReverseGeocoder:
    def __init__(self, node: Node, path: str | None, url: str = NOMINATIM, service: str = "pdok",
                 pdok: str = PDOK, db: NodeDB | None = None):
        if service not in GEOCODERS:
            raise ValueError(f"GEOFED_GEOCODER must be one of {', '.join(GEOCODERS)}, not {service!r}")
        self.node = node
        self.url = url
        self.service = service
        self.pdok = pdok.rstrip("/")
        self._pdok_slots = asyncio.Semaphore(PDOK_AT_ONCE)
        self.path = Path(path) if path else None  # a geocache.json: taken over once
        self.db = db or (NodeDB.beside(self.path) if self.path else None)
        self.cache: dict[str, Any] = {}  # an address (str), search results (list of dicts) or None
        if self.db:
            now = time.time()
            if self.path and self.path.exists():
                old: dict[str, Any]
                try:
                    old = json.loads(self.path.read_text(encoding="utf-8"))
                except ValueError:
                    old = {}
                self.db.transaction(lambda db: db.executemany(
                    "INSERT OR IGNORE INTO geocache VALUES (?, ?, ?)",
                    [(k, dumps(v), now) for k, v in old.items()]))
                imported(self.path)
            rows: list[tuple[str, str | None, float | None]] = self.db.run(
                lambda db: db.execute("SELECT key, value, fetched FROM geocache").fetchall())
            stale: list[tuple[str]] = []
            for k, raw, fetched in rows:
                v = json.loads(raw) if raw is not None else None
                if now - (fetched or 0) > (FOUND_TTL_S if v else EMPTY_TTL_S):
                    stale.append((k,))
                else:
                    self.cache[k] = v
            if stale:
                self.db.transaction(lambda db: db.executemany("DELETE FROM geocache WHERE key = ?", stale))
        self._lock = asyncio.Lock()
        self._last = 0.0

    @staticmethod
    def key(lat: float, lon: float) -> str:
        return f"{lat:.5f},{lon:.5f}"  # about a metre

    def _save(self, k: str) -> None:
        """One answer into the database (by its writer thread, when on the event loop)."""
        if self.db:
            row = (k, dumps(self.cache[k]), time.time())
            self.db.write(lambda db: db.execute("INSERT OR REPLACE INTO geocache VALUES (?, ?, ?)", row))

    async def _ask(self, url: str, params: dict[str, Any]) -> Any:
        """One Nominatim request: one at a time, a second apart, as its usage policy asks."""
        async with self._lock:
            wait = 1.0 - (time.monotonic() - self._last)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last = time.monotonic()
            client = self.node.http or httpx.AsyncClient()
            r = await client.get(url, timeout=10, params={**params, "format": "jsonv2", "addressdetails": 1,
                                                          "accept-language": "nl"},
                                 headers={"User-Agent": self.node.settings.user_agent()})
            r.raise_for_status()
            return r.json()

    async def nominatim(self, endpoint: str, params: dict[str, Any]) -> Any:
        """Another of Nominatim's services ("search", "lookup") at the same place as its reverse,
        within the same limit of one request a second (osm.py: boundaries)."""
        return await self._ask(self.url.replace("/reverse", f"/{endpoint}"), params)

    async def _ask_pdok(self, path: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        """One Locatieserver request (a few at a time): its result documents."""
        async with self._pdok_slots:
            client = self.node.http or httpx.AsyncClient()
            r = await client.get(f"{self.pdok}/{path}", timeout=10, params={**params, "fl": PDOK_FIELDS},
                                 headers={"User-Agent": self.node.settings.user_agent()})
            r.raise_for_status()
            resp: dict[str, Any] = r.json().get("response") or {}
            docs: list[dict[str, Any]] = resp.get("docs") or []
            return docs

    def _use_pdok(self, lat: float, lon: float) -> bool:
        return self.service == "pdok" and in_nl(lat, lon)

    async def _pdok_reverse(self, lat: float, lon: float) -> str | None:
        try:
            docs = await self._ask_pdok("reverse", {"lat": f"{lat:.6f}", "lon": f"{lon:.6f}",
                                                    "type": "adres", "rows": 1})
        except (httpx.HTTPError, ValueError, AttributeError) as exc:
            log.warning("PDOK address lookup for %.5f,%.5f failed (%s); asking Nominatim", lat, lon, exc)
            return None
        near = [d for d in docs if float(d.get("afstand") or 0) <= PDOK_REVERSE_M]
        return pdok_address(near[0]) if near else None

    async def _pdok_search(self, q: str, region: Region) -> list[dict[str, Any]] | None:
        """Matches in the Netherlands, nearest to the region first; None if PDOK failed."""
        lat, lon = region.centroid()
        try:
            docs = await self._ask_pdok("free", {"q": q, "rows": SEARCH_LIMIT, "lat": f"{lat:.6f}",
                                                 "lon": f"{lon:.6f}", "fq": "type:(adres OR weg OR postcode)"})
        except (httpx.HTTPError, ValueError, AttributeError) as exc:
            log.warning("PDOK address search for %r failed (%s); asking Nominatim", q, exc)
            return None
        out: list[dict[str, Any]] = []
        for d in docs:
            pt = pdok_point(d)
            if pt:
                out.append({"address": pdok_address(d) or "", "lat": pt[0], "lon": pt[1]})
        return out

    async def address(self, lat: float, lon: float) -> str | None:
        k = self.key(lat, lon)
        if k in self.cache:
            cached: str | None = self.cache[k]
            return cached
        if self._use_pdok(lat, lon):
            found = await self._pdok_reverse(lat, lon)
            if found:
                self.cache[k] = found
                self._save(k)
                return found
        try:
            found = format_address((await self._ask(self.url, {
                "lat": f"{lat:.6f}", "lon": f"{lon:.6f}", "zoom": 18})).get("address") or {})
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("address lookup for %s failed: %s", k, exc)
            return None  # not cached: try again another time
        self.cache[k] = found
        self._save(k)
        return found

    async def locate(self, address: str, region: Region) -> tuple[float, float] | None:
        """A postal address found while crawling → its spot, if it lies in this region."""
        try:
            hits = await self.search(address, region)
        except (httpx.HTTPError, ValueError):
            return None
        inside = [h for h in hits if h["inside"]]
        return (inside[0]["lat"], inside[0]["lon"]) if inside else None

    async def search(self, query: str, region: Region) -> list[dict[str, Any]]:
        """An address typed by hand → the matching spots in this region (best first)."""
        q = " ".join(query.split())
        k = "?" + q.lower()
        if k not in self.cache:
            if self._use_pdok(*region.centroid()):
                near = await self._pdok_search(q, region)
                if near:
                    self.cache[k] = near
                    self._save(k)
        if k not in self.cache:  # outside the Netherlands, not found by PDOK, or GEOFED_GEOCODER=nominatim
            b = region.bbox
            try:
                found: list[dict[str, Any]] = await self._ask(self.url.replace("/reverse", "/search"), {
                    "q": q, "limit": SEARCH_LIMIT, "bounded": 1,
                    "viewbox": f"{b.min_lon},{b.max_lat},{b.max_lon},{b.min_lat}"})
            except (httpx.HTTPError, ValueError) as exc:
                log.warning("address search for %r failed: %s", q, exc)
                raise
            self.cache[k] = [{"address": format_address(f.get("address") or {}) or f.get("display_name", ""),
                              "lat": round(float(f["lat"]), 6), "lon": round(float(f["lon"]), 6)}
                             for f in found if "lat" in f and "lon" in f]
            self._save(k)
        seen: set[str] = set()
        out: list[dict[str, Any]] = []
        results: list[dict[str, Any]] = self.cache[k]
        for r in results:  # a long street comes back once per piece of road: one per address
            if r["address"] not in seen:
                seen.add(r["address"])
                out.append({**r, "inside": region.contains(r["lat"], r["lon"])})
        return out
