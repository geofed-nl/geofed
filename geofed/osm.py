"""OpenStreetMap for a crawl node: its region from an OSM boundary, and the places in it that
link to a website, with what OSM knows about them.

* Boundaries: the operator searches a name; Nominatim's administrative boundaries come back
  (boundaries()), and the chosen one's outline becomes the node's region (boundary()).
  Nominatim is asked through the node's geocoder: one request a second, with the node's
  User-Agent, as its usage policy asks.
* Places: one Overpass query for everything in the region's bounding box that has a website
  (website, contact:website or url), kept if it lies inside the region's outline. Each
  becomes a place: its object, name, position, main tags (sitetypes.MAIN_KEYS), opening_hours
  and contact details. sites.py groups them by website (SiteManager.import_osm).

© OpenStreetMap contributors (ODbL): what comes from OSM is shown as such, with a link to
the object.
"""
from __future__ import annotations

from collections.abc import Mapping
import logging
import re
from typing import TYPE_CHECKING, Any, TypedDict

import httpx

from .crawler.discover import overpass_servers
from .crawler.extract import normalize_url
from .sitetypes import valid_tags

if TYPE_CHECKING:
    from .geo import Region
    from .geocode import ReverseGeocoder

log = logging.getLogger("geofed.osm")

WEBSITE_KEYS = ("website", "contact:website", "url")
# contact details: OSM's keys for each, the first one set counts
CONTACT_KEYS: dict[str, tuple[str, ...]] = {
    "phone": ("phone", "contact:phone", "contact:mobile", "mobile"),
    "email": ("email", "contact:email"),
}
MAX_PLACES = 20         # OSM objects kept per website (a chain or a municipality's many buildings)
OVERPASS_TIMEOUT = 180  # seconds Overpass may take; the request waits a little longer


class OsmError(RuntimeError):
    pass


class Place(TypedDict):
    osm: str                    # node/123, way/…, relation/…
    name: str
    lat: float
    lon: float
    url: str                    # the website, normalised
    tags: dict[str, str]        # its OSM tags, all of them (sitetypes.valid_tags), the main ones first
    opening_hours: str | None   # OSM's opening_hours, as written there
    contact: dict[str, str]     # phone, email, address


def _address(t: Mapping[str, str]) -> str | None:
    """addr:* as one line: "Markt 1, 5261 AA Vught"."""
    street = " ".join(x for x in (t.get("addr:street") or t.get("addr:place"), t.get("addr:housenumber")) if x)
    town = " ".join(x for x in (t.get("addr:postcode"), t.get("addr:city")) if x)
    return ", ".join(x for x in (street, town) if x) or None


def contact_of_tags(t: Mapping[str, str]) -> dict[str, str]:
    """Phone, e-mail, address and opening hours as OSM tags give them (the first key set counts)."""
    contact = {k: v for k, keys in CONTACT_KEYS.items() if (v := next((t[x] for x in keys if t.get(x)), ""))}
    if address := _address(t):
        contact["address"] = address
    if t.get("opening_hours"):
        contact["opening_hours"] = t["opening_hours"]
    return contact


def place_of(el: dict[str, Any]) -> Place | None:
    """An Overpass element → a place, or None without a usable website or position."""
    raw_tags: dict[str, Any] = el.get("tags") or {}
    t = {str(k): str(v) for k, v in raw_tags.items()}
    raw = next((t[k] for k in WEBSITE_KEYS if re.match(r"^https?://", t.get(k, ""))), None)
    url = normalize_url(raw.split(";")[0].strip()) if raw else None
    center: dict[str, Any] = el.get("center") or {}
    lat, lon = el.get("lat", center.get("lat")), el.get("lon", center.get("lon"))
    if not url or lat is None or lon is None or not el.get("type") or el.get("id") is None:
        return None
    contact = contact_of_tags(t)
    contact.pop("opening_hours", None)  # (kept as opening_hours of its own)
    return {"osm": f"{el['type']}/{el['id']}", "name": t.get("name", ""), "lat": round(float(lat), 6),
            "lon": round(float(lon), 6), "url": url, "tags": valid_tags(t),
            "opening_hours": t.get("opening_hours") or None, "contact": contact}


def overpass_query(region: Region) -> str:
    b = region.bbox
    box = f"{b.min_lat},{b.min_lon},{b.max_lat},{b.max_lon}"
    return (f'[out:json][timeout:{OVERPASS_TIMEOUT}];\n'
            f'nwr[~"^(website|contact:website|url)$"~"^https?://"]({box});\n'
            'out center tags;')


async def places(client: httpx.AsyncClient, user_agent: str, region: Region,
                 urls: list[str] | None = None) -> tuple[list[Place], int]:
    """The places inside the region that link to a website, and how many were found just
    outside it (in its bounding box). Tries each Overpass server in turn: GEOFED_OVERPASS with
    its key, else the public instances (discover.overpass_servers)."""
    query, errors = overpass_query(region), list[str]()
    servers, extra = overpass_servers()
    if urls:
        servers, extra = urls, {}
    data: dict[str, Any] | None = None
    for url in servers:
        try:
            r = await client.post(url, data={"data": query}, headers={"User-Agent": user_agent, **extra},
                                  timeout=OVERPASS_TIMEOUT + 30)
            r.raise_for_status()
            # some instances answer an error with a 200: an HTML page, or JSON with "error"
            # (a ban) or a "remark" saying the query failed (a timeout: the elements are partial)
            if "json" not in r.headers.get("content-type", ""):  # its HTML page says what went wrong
                said = re.search(r"Error: ([^<]+)", r.text)
                raise ValueError(said.group(1).strip()[:200] if said else "not JSON")
            found: Any = r.json()
            answer: dict[str, Any] = found if isinstance(found, dict) else {}  # pyright: ignore[reportUnknownVariableType]
            if "elements" not in answer or "error" in answer:
                raise ValueError(str(answer.get("error", "no elements"))[:200])
            if "error" in str(answer.get("remark", "")).lower():
                raise ValueError(str(answer["remark"])[:200])
            data = answer
            break
        except (httpx.HTTPError, ValueError) as exc:
            errors.append(f"{url}: {exc.__class__.__name__}: {str(exc).splitlines()[0][:120] if str(exc) else ''}")
            log.warning("Overpass %s failed: %s", url, exc)
    if data is None:
        raise OsmError("OpenStreetMap (Overpass) is not reachable just now: " + "; ".join(errors))
    out: list[Place] = []
    outside = 0
    for el in data.get("elements", []):
        p = place_of(el)
        if p is None:
            continue
        if region.contains(p["lat"], p["lon"]):
            out.append(p)
        else:
            outside += 1
    return out, outside


def _relation(ref: str) -> int:
    m = re.fullmatch(r"relation/(\d+)", ref)
    if not m:
        raise OsmError(f"not an OSM boundary (relation/…): {ref!r}")
    return int(m.group(1))


async def boundaries(geocoder: ReverseGeocoder, q: str) -> list[dict[str, Any]]:
    """Administrative boundaries matching a name: the ones to pick the region from."""
    q = " ".join(q.split())
    if not q:
        return []
    try:
        found: list[dict[str, Any]] = await geocoder.nominatim("search", {"q": q, "limit": 15})
    except (httpx.HTTPError, ValueError) as exc:
        raise OsmError(f"OpenStreetMap (Nominatim) is not reachable just now: {exc}") from exc
    return [{"osm": f"relation/{f['osm_id']}", "name": f.get("name") or f.get("display_name", ""),
             "description": f.get("display_name", ""), "rank": f.get("place_rank")}
            for f in found if f.get("osm_type") == "relation" and f.get("category") == "boundary"
            and f.get("type") == "administrative"]


async def boundary(geocoder: ReverseGeocoder, ref: str) -> dict[str, Any]:
    """The outline of an OSM boundary, as a GeoJSON Feature with its name and object."""
    rid = _relation(ref)
    try:
        found: list[dict[str, Any]] = await geocoder.nominatim("lookup", {"osm_ids": f"R{rid}", "polygon_geojson": 1})
    except (httpx.HTTPError, ValueError) as exc:
        raise OsmError(f"OpenStreetMap (Nominatim) is not reachable just now: {exc}") from exc
    f = next((x for x in found if x.get("geojson", {}).get("type") in ("Polygon", "MultiPolygon")), None)
    if f is None:
        raise OsmError(f"relation/{rid} has no outline in OpenStreetMap")
    return {"type": "Feature", "properties": {"name": f.get("name") or f.get("display_name", ""), "osm": f"relation/{rid}"},
            "geometry": f["geojson"]}
