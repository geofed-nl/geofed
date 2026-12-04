"""Addresses ↔ coordinates, for placing a site: "Taalstraat 1, 5261 BD Vught" and back.

Asks OpenStreetMap's Nominatim, as its usage policy asks: with the node's own User-Agent
(the owner's contact details, see settings.py), at most one request per second, and every
answer cached on disk (geocache.json in the data dir), so each spot is asked once.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path

import httpx

log = logging.getLogger("geofed.geocode")
NOMINATIM = "https://nominatim.openstreetmap.org/reverse"
SEARCH_LIMIT = 6


def format_address(a: dict) -> str | None:
    street = " ".join(x for x in (a.get("road") or a.get("pedestrian") or a.get("footway"), a.get("house_number")) if x)
    town = a.get("city") or a.get("town") or a.get("village") or a.get("hamlet") or a.get("municipality")
    place = " ".join(x for x in (a.get("postcode"), town) if x)
    parts = [x for x in (street, place) if x]
    return ", ".join(parts) or None


class ReverseGeocoder:
    def __init__(self, node, path: str | None, url: str = NOMINATIM):
        self.node = node
        self.url = url
        self.path = Path(path) if path else None
        self.cache: dict[str, str | None] = {}
        if self.path and self.path.exists():
            try:
                self.cache = json.loads(self.path.read_text(encoding="utf-8"))
            except ValueError:
                self.cache = {}
        self._lock = asyncio.Lock()
        self._last = 0.0

    @staticmethod
    def key(lat: float, lon: float) -> str:
        return f"{lat:.5f},{lon:.5f}"  # about a metre

    def _save(self) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.cache, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    async def _ask(self, url: str, params: dict):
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

    async def address(self, lat: float, lon: float) -> str | None:
        k = self.key(lat, lon)
        if k in self.cache:
            return self.cache[k]
        try:
            found = format_address((await self._ask(self.url, {
                "lat": f"{lat:.6f}", "lon": f"{lon:.6f}", "zoom": 18})).get("address") or {})
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("address lookup for %s failed: %s", k, exc)
            return None  # not cached: try again another time
        self.cache[k] = found
        self._save()
        return found

    async def locate(self, address: str, region) -> tuple[float, float] | None:
        """A postal address found while crawling → its spot, if it lies in this region."""
        try:
            hits = await self.search(address, region)
        except (httpx.HTTPError, ValueError):
            return None
        inside = [h for h in hits if h["inside"]]
        return (inside[0]["lat"], inside[0]["lon"]) if inside else None

    async def search(self, query: str, region) -> list[dict]:
        """An address typed by hand → the matching spots in this region (best first)."""
        q = " ".join(query.split())
        k = "?" + q.lower()
        if k not in self.cache:
            b = region.bbox
            try:
                found = await self._ask(self.url.replace("/reverse", "/search"), {
                    "q": q, "limit": SEARCH_LIMIT, "bounded": 1,
                    "viewbox": f"{b.min_lon},{b.max_lat},{b.max_lon},{b.min_lat}"})
            except (httpx.HTTPError, ValueError) as exc:
                log.warning("address search for %r failed: %s", q, exc)
                raise
            self.cache[k] = [{"address": format_address(f.get("address") or {}) or f.get("display_name", ""),
                              "lat": round(float(f["lat"]), 6), "lon": round(float(f["lon"]), 6)}
                             for f in found if "lat" in f and "lon" in f]
            self._save()
        seen, out = set(), []
        for r in self.cache[k]:  # a long street comes back once per piece of road: one per address
            if r["address"] not in seen:
                seen.add(r["address"])
                out.append({**r, "inside": region.contains(r["lat"], r["lon"])})
        return out
