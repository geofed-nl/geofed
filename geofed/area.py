"""A node's own region, changeable at runtime: its outline (GeoJSON) and its name.

GEOFED_REGION is the original. An outline or name set on the settings page is saved as
region.geojson in the node's data dir and wins over the original until it is reset.
The name lives in the GeoJSON's properties ("name"), where every node reads it from;
gossip carries the new region to the other nodes. An outline taken from an OpenStreetMap
boundary (osm.py) also keeps that boundary ("osm": "relation/…"), until the outline is
changed by hand.
"""
from __future__ import annotations

import copy
import json
import math
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from .geo import Region

if TYPE_CHECKING:
    from .node import Node

MAX_VERTICES = 100_000
MAX_NAME = 120


class AreaError(ValueError):
    pass


def _polygons(g: Any) -> list[Any]:
    """Every polygon (a list of rings) in a Polygon, MultiPolygon, Feature or FeatureCollection."""
    if not isinstance(g, dict):
        raise AreaError("geen GeoJSON-object")
    g = cast(dict[str, Any], g)
    t = g.get("type")
    if t == "FeatureCollection":
        return [p for f in g.get("features") or () for p in _polygons(f)]
    if t == "Feature":
        return _polygons(g.get("geometry") or {})
    if t == "GeometryCollection":
        return [p for x in g.get("geometries") or () for p in _polygons(x)]
    if t == "Polygon":
        return [g.get("coordinates")]
    if t == "MultiPolygon":
        return list(g.get("coordinates") or [])
    if t in ("Point", "MultiPoint", "LineString", "MultiLineString"):
        return []  # e.g. a label point next to the outline
    raise AreaError(f"onbekend GeoJSON-type {t!r}")


def _ring(ring: Any) -> list[list[float]]:
    if not isinstance(ring, list):
        raise AreaError("een ring moet een lijst met coördinaten zijn")
    out: list[list[float]] = []
    for pt in cast(list[Any], ring):
        xy = cast(Sequence[Any], pt)[:2] if isinstance(pt, (list, tuple)) else ()
        if not (len(xy) == 2 and all(isinstance(v, (int, float)) and math.isfinite(v) for v in xy)):
            raise AreaError(f"ongeldige coördinaat {pt!r}")
        lon, lat = float(xy[0]), float(xy[1])
        if not (-180 <= lon <= 180 and -90 <= lat <= 90):
            raise AreaError(f"coördinaat buiten de wereld: {lon}, {lat} (verwacht lengtegraad, breedtegraad)")
        p = [round(lon, 7), round(lat, 7)]
        if not out or out[-1] != p:
            out.append(p)
    if out and out[0] != out[-1]:
        out.append(out[0])  # close it
    if len(out) < 4:
        raise AreaError("een vlak heeft minstens drie hoekpunten nodig")
    return out


def geometry_of(g: dict[str, Any]) -> dict[str, Any]:
    """A clean Polygon or MultiPolygon from whatever GeoJSON was given."""
    polys = [[_ring(r) for r in poly] for poly in _polygons(g) if poly]
    if not polys:
        raise AreaError("de GeoJSON bevat geen vlak (Polygon of MultiPolygon)")
    n = sum(len(r) for p in polys for r in p)
    if n > MAX_VERTICES:
        raise AreaError(f"te veel hoekpunten ({n}); maximaal {MAX_VERTICES}, vereenvoudig de contour eerst")
    return ({"type": "Polygon", "coordinates": polys[0]} if len(polys) == 1
            else {"type": "MultiPolygon", "coordinates": polys})


def vertices(region: Region) -> int:
    return sum(len(r) - 1 for p in region.polygons for r in p)


def name_of(geojson: dict[str, Any]) -> str:
    feats: list[dict[str, Any]] = (geojson["features"] if geojson.get("type") == "FeatureCollection"
                                   else [geojson] if geojson.get("type") == "Feature" else [])
    return next((props["name"] for f in feats if (props := f.get("properties")) and props.get("name")), "")


def properties_of(geojson: dict[str, Any]) -> dict[str, Any]:
    feats: list[dict[str, Any]] = (geojson["features"] if geojson.get("type") == "FeatureCollection"
                                   else [geojson] if geojson.get("type") == "Feature" else [])
    props: dict[str, Any] = next((p for f in feats if (p := f.get("properties"))), None) or {}
    return copy.deepcopy(props)


class AreaStore:
    def __init__(self, node: Node, path: str | None):
        self.node = node
        self.path = Path(path) if path else None
        self.original = node.cfg.region
        self.custom = False
        if self.path and self.path.exists():
            try:
                self._apply(Region(json.loads(self.path.read_text(encoding="utf-8"))))
                self.custom = True
            except (ValueError, KeyError) as exc:
                raise RuntimeError(f"{self.path}: not a usable region ({exc}); fix or delete it") from exc

    @property
    def configured(self) -> bool:
        """Has this node got a real region? Started without GEOFED_REGION it covers the
        whole world until its operator sets the outline on the settings page."""
        b = self.node.cfg.region.bbox
        return not (b.min_lon <= -179.99 and b.max_lon >= 179.99 and b.min_lat <= -89.99 and b.max_lat >= 89.99)

    def _apply(self, region: Region) -> None:
        self.node.cfg.region = region
        self.node.registry.me.set_region(region)  # a new version: gossip tells, the others fetch it

    def info(self) -> dict[str, Any]:
        r = self.node.cfg.region
        return {"name": name_of(r.geojson) or self.node.id, "original_name": name_of(self.original.geojson),
                "configured": self.configured,
                "custom": self.custom, "vertices": vertices(r), "polygons": len(r.polygons),
                "osm": properties_of(r.geojson).get("osm"),
                "geojson": r.geojson}

    def update(self, geojson: dict[str, Any] | None = None, name: str | None = None,
               osm: str | None = None) -> dict[str, Any]:
        """A new outline and/or name. osm: the OSM boundary the outline comes from; a new
        outline without one is drawn or uploaded by hand, and no longer that boundary."""
        current = self.node.cfg.region.geojson
        props = properties_of(current)
        if geojson is not None:
            props.pop("osm", None)
            if osm:
                props["osm"] = osm
        if name is not None:
            name = " ".join(name.split())
            if not name or len(name) > MAX_NAME:
                raise AreaError(f"naam: 1 tot {MAX_NAME} tekens")
            props["name"] = props["name:nl"] = name
        geometry = geometry_of(geojson) if geojson is not None else geometry_of(current)
        feature = {"type": "Feature", "properties": props, "geometry": geometry}
        try:
            region = Region(feature)
        except ValueError as exc:
            raise AreaError(str(exc)) from exc
        if region.area <= 0:
            raise AreaError("de contour heeft geen oppervlakte")
        self._apply(region)
        self.custom = True
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(feature, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.path)
        return self.info()

    def reset(self) -> dict[str, Any]:
        """Back to GEOFED_REGION: outline and name."""
        self._apply(self.original)
        self.custom = False
        if self.path and self.path.exists():
            self.path.unlink()
        return self.info()
