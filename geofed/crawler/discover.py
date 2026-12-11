"""Find the websites that belong to a region, using open geodata.

* OpenStreetMap (Overpass): every feature inside the municipal boundary with a
  website tag (shops, schools, clubs, churches, restaurants, …) plus its coordinates.
* Wikidata: items located in the municipality that have an official website.
* Nominatim: the municipal boundary polygon itself, used as the node's region.
"""
from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, cast

import httpx

from ..geo import Region
from ..sitetypes import MAIN_KEYS
from .extract import host_of, normalize_url

# Public Overpass instances, tried in order. overpass-api.de blocks some networks outright (HTTP 406
# on every request), so fall back to the others. Override with discovery.overpass_urls in the config.
OVERPASS = ["https://overpass-api.de/api/interpreter",
            "https://overpass.kumi.systems/api/interpreter",
            "https://overpass.private.coffee/api/interpreter"]


def overpass_servers() -> tuple[list[str], dict[str, str]]:
    """The Overpass servers to ask, in order, and the headers for them beyond the User-Agent.
    GEOFED_OVERPASS (comma separated) names your own, e.g. https://overpass.geofed.nl/api/interpreter
    (github.com/geofed-nl/overpass); GEOFED_OVERPASS_KEY is sent to them as a Bearer token.
    Without GEOFED_OVERPASS: the public instances, which never get the key."""
    own = [u.strip() for u in os.environ.get("GEOFED_OVERPASS", "").split(",") if u.strip()]
    if not own:
        return list(OVERPASS), {}
    key = os.environ.get("GEOFED_OVERPASS_KEY", "").strip()
    return own, {"Authorization": f"Bearer {key}"} if key else {}


WIKIDATA = "https://query.wikidata.org/sparql"
NOMINATIM = "https://nominatim.openstreetmap.org/search"
NL_MUNICIPALITY = "Q2039348"  # Wikidata: "municipality of the Netherlands"


@dataclass
class SiteSeed:
    url: str
    name: str = ""
    lat: float | None = None
    lon: float | None = None
    source: str = "seed"
    local: bool = False         # located in the region → index all its pages
    scope: str | None = None    # only follow paths under this prefix
    max_pages: int | None = None
    categories: list[str] = field(default_factory=list[str])  # "amenity=doctors": tags on its documents
    osm: str | None = None      # its OpenStreetMap object, "node/123"
    tags: dict[str, str] = field(default_factory=dict[str, str])  # what OSM says it is (sitetypes.MAIN_KEYS)

    @property
    def point(self) -> tuple[float, float] | None:
        # lat and lon are set together
        return cast("tuple[float, float]", (self.lat, self.lon)) if self.lat is not None else None


def fetch_boundary(cfg: dict[str, Any], ua: str) -> dict[str, Any]:
    """Municipal boundary as GeoJSON Feature, from OpenStreetMap via Nominatim."""
    b = cfg["boundary"]
    r = httpx.get(NOMINATIM, params={"q": b["nominatim_query"], "format": "geojson",
                                     "polygon_geojson": 1, "limit": 5},
                  headers={"User-Agent": ua}, timeout=60)
    r.raise_for_status()
    features: list[dict[str, Any]] = r.json().get("features", [])
    for f in features:
        props = f.get("properties", {})
        if (props.get("category") == "boundary" and props.get("type") == "administrative"
                and f["geometry"]["type"] in ("Polygon", "MultiPolygon")):
            f["properties"] = {"name": props.get("display_name"),
                               "source": f"OpenStreetMap {props.get('osm_type')}/{props.get('osm_id')} "
                                         "via Nominatim, © OpenStreetMap contributors (ODbL)"}
            return f
    raise RuntimeError("no administrative boundary found; check boundary.nominatim_query")


def from_osm(cfg: dict[str, Any], ua: str) -> list[SiteSeed]:
    b = cfg["boundary"]
    query = f"""
[out:json][timeout:180];
area["boundary"="administrative"]["admin_level"="{b['osm_admin_level']}"]["name"="{b['osm_name']}"]->.a;
nwr(area.a)[~"^(website|contact:website|url)$"~"^https?://"];
out center tags;"""
    data: dict[str, Any] | None = None
    errors: list[str] = []
    urls, extra = overpass_servers()
    if cfg.get("discovery", {}).get("overpass_urls"):
        urls, extra = cfg["discovery"]["overpass_urls"], {}
    for url in urls:
        try:
            r = httpx.post(url, data={"data": query}, headers={"User-Agent": ua, **extra}, timeout=240)
            r.raise_for_status()
            data = r.json()  # some instances answer errors with a 200 HTML page
            break
        except (httpx.HTTPError, ValueError) as e:
            errors.append(f"{url}: {e.__class__.__name__}: {str(e).splitlines()[0][:120]}")
    if data is None:
        raise RuntimeError("all Overpass instances failed — " + "; ".join(errors))
    seeds: list[SiteSeed] = []
    elements: list[dict[str, Any]] = data.get("elements", [])
    for el in elements:
        t: dict[str, Any] = el.get("tags", {})
        url = cast(str, t.get("website") or t.get("contact:website") or t.get("url"))  # the query asks for one
        lat = el.get("lat", el.get("center", {}).get("lat"))
        lon = el.get("lon", el.get("center", {}).get("lon"))
        main = {k: str(t[k]) for k in MAIN_KEYS if k in t}
        seeds.append(SiteSeed(url, t.get("name", ""), lat, lon, "osm", True,
                              categories=[f"{k}={v}" for k, v in main.items()],
                              osm=f"{el['type']}/{el['id']}" if el.get("type") and el.get("id") else None,
                              tags=main))
    return seeds


def from_wikidata(cfg: dict[str, Any], ua: str, region: Region) -> list[SiteSeed]:
    label = cfg["discovery"]["wikidata_municipality_label"]
    sparql = f"""
SELECT DISTINCT ?item ?itemLabel ?website ?coord WHERE {{
  ?m wdt:P31 wd:{NL_MUNICIPALITY}; rdfs:label "{label}"@nl.
  {{ ?item wdt:P131+ ?m. }} UNION {{ BIND(?m AS ?item) }}
  ?item wdt:P856 ?website.
  OPTIONAL {{ ?item wdt:P625 ?coord. }}
  SERVICE wikibase:label {{ bd:serviceParam wikibase:language "nl,en". }}
}}"""
    r = httpx.get(WIKIDATA, params={"query": sparql, "format": "json"},
                  headers={"User-Agent": ua, "Accept": "application/sparql-results+json"}, timeout=120)
    r.raise_for_status()
    seeds: list[SiteSeed] = []
    bindings: list[dict[str, Any]] = r.json()["results"]["bindings"]
    for row in bindings:
        lat = lon = None
        if "coord" in row:  # "Point(lon lat)"
            lon, lat = (float(x) for x in row["coord"]["value"][6:-1].split())
            if not region.contains(lat, lon):
                lat = lon = None
        seeds.append(SiteSeed(row["website"]["value"], row.get("itemLabel", {}).get("value", ""),
                              lat, lon, "wikidata", True))
    return seeds


def from_config(cfg: dict[str, Any]) -> list[SiteSeed]:
    seeds: list[dict[str, Any]] = cfg.get("seeds", [])
    return [SiteSeed(s["url"], s.get("note", ""), source="config", local=s.get("local", False),
                     scope=s.get("scope"), max_pages=s.get("max_pages")) for s in seeds]


def merge_seeds(seeds: list[SiteSeed]) -> list[SiteSeed]:
    """One entry per host; keep the first coordinates seen, OR the 'local' flags."""
    out: dict[str, SiteSeed] = {}
    for s in seeds:
        url = normalize_url(s.url if "://" in s.url else "https://" + s.url)
        if not url:
            continue
        key = host_of(url) + (s.scope or "")
        s.url = url
        if key not in out:
            out[key] = s
        else:
            o = out[key]
            o.local |= s.local
            if o.lat is None and s.lat is not None:
                o.lat, o.lon = s.lat, s.lon
            o.categories += [c for c in s.categories if c not in o.categories]
            o.osm = o.osm or s.osm
            o.tags = {**s.tags, **o.tags}
            o.name = o.name or s.name
    return list(out.values())


def discover(cfg: dict[str, Any], region: Region, log: Callable[[str], object] = print) -> list[SiteSeed]:
    ua = cfg["crawl"]["user_agent"]
    seeds = from_config(cfg)
    d: dict[str, Any] = cfg.get("discovery", {})
    for name, fn in (("osm", lambda: from_osm(cfg, ua)),
                     ("wikidata", lambda: from_wikidata(cfg, ua, region))):
        if d.get(name):
            try:
                found = fn()
                log(f"discovery {name}: {len(found)} websites")
                seeds += found
            except Exception as exc:
                log(f"discovery {name} failed: {exc}")
    merged = merge_seeds(seeds)
    log(f"discovery: {len(merged)} unique sites")
    return merged


def save_seeds(seeds: list[SiteSeed], path: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump([s.__dict__ for s in seeds], f, indent=1, ensure_ascii=False)


def load_seeds(path: str) -> list[SiteSeed]:
    with open(path, encoding="utf-8") as f:
        return [SiteSeed(**d) for d in json.load(f)]
