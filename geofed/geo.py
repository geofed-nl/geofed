"""Geometry helpers: distances, bounding boxes and GeoJSON regions.

Coordinates are WGS84 (EPSG:4326). Internally everything is (lon, lat) like
GeoJSON; public helpers that take separate arguments use (lat, lon) order.
Planar tests in lon/lat space are good enough for region routing; distances
use the haversine formula. Antimeridian-crossing geometries are not handled:
split them into two polygons in a MultiPolygon instead.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Iterable

EARTH_RADIUS_KM = 6371.0088

Point = tuple[float, float]  # (lon, lat)
Ring = list[Point]


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(a)))


@dataclass(frozen=True)
class BBox:
    min_lon: float
    min_lat: float
    max_lon: float
    max_lat: float

    def __post_init__(self) -> None:
        if self.min_lon > self.max_lon or self.min_lat > self.max_lat:
            raise ValueError(f"invalid bbox {self}")

    @classmethod
    def parse(cls, s: str) -> "BBox":
        """Parse 'minLon,minLat,maxLon,maxLat'."""
        parts = [float(x) for x in s.split(",")]
        if len(parts) != 4:
            raise ValueError("bbox must be minLon,minLat,maxLon,maxLat")
        return cls(*parts)

    @classmethod
    def around(cls, lat: float, lon: float, radius_km: float) -> "BBox":
        """Smallest lon/lat box that contains a circle (conservative)."""
        dlat = math.degrees(radius_km / EARTH_RADIUS_KM)
        min_lat, max_lat = lat - dlat, lat + dlat
        if min_lat <= -90 or max_lat >= 90:
            return cls(-180, max(-90, min_lat), 180, min(90, max_lat))
        dlon = math.degrees(radius_km / (EARTH_RADIUS_KM * math.cos(math.radians(lat))))
        if dlon >= 180:
            return cls(-180, min_lat, 180, max_lat)
        return cls(max(-180, lon - dlon), min_lat, min(180, lon + dlon), max_lat)

    @classmethod
    def of_points(cls, pts: Iterable[Point]) -> "BBox":
        xs, ys = zip(*pts)
        return cls(min(xs), min(ys), max(xs), max(ys))

    def contains(self, lon: float, lat: float) -> bool:
        return self.min_lon <= lon <= self.max_lon and self.min_lat <= lat <= self.max_lat

    def intersects(self, o: "BBox") -> bool:
        return not (o.min_lon > self.max_lon or o.max_lon < self.min_lon
                    or o.min_lat > self.max_lat or o.max_lat < self.min_lat)

    def union(self, o: "BBox") -> "BBox":
        return BBox(min(self.min_lon, o.min_lon), min(self.min_lat, o.min_lat),
                    max(self.max_lon, o.max_lon), max(self.max_lat, o.max_lat))

    def corners(self) -> list[Point]:
        return [(self.min_lon, self.min_lat), (self.max_lon, self.min_lat),
                (self.max_lon, self.max_lat), (self.min_lon, self.max_lat)]

    def edges(self) -> list[tuple[Point, Point]]:
        c = self.corners()
        return [(c[i], c[(i + 1) % 4]) for i in range(4)]

    def to_list(self) -> list[float]:
        return [self.min_lon, self.min_lat, self.max_lon, self.max_lat]


def _point_in_ring(lon: float, lat: float, ring: Ring) -> bool:
    inside = False
    n = len(ring)
    j = n - 1
    for i in range(n):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if (yi > lat) != (yj > lat):
            x_cross = (xj - xi) * (lat - yi) / (yj - yi) + xi
            if lon < x_cross:
                inside = not inside
        j = i
    return inside


def _orient(a: Point, b: Point, c: Point) -> float:
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _segments_intersect(p1: Point, p2: Point, q1: Point, q2: Point) -> bool:
    d1, d2 = _orient(q1, q2, p1), _orient(q1, q2, p2)
    d3, d4 = _orient(p1, p2, q1), _orient(p1, p2, q2)
    if ((d1 > 0) != (d2 > 0)) and ((d3 > 0) != (d4 > 0)) and d1 and d2 and d3 and d4:
        return True

    def on_seg(a: Point, b: Point, c: Point) -> bool:
        return (min(a[0], b[0]) <= c[0] <= max(a[0], b[0])
                and min(a[1], b[1]) <= c[1] <= max(a[1], b[1]))

    return ((d1 == 0 and on_seg(q1, q2, p1)) or (d2 == 0 and on_seg(q1, q2, p2))
            or (d3 == 0 and on_seg(p1, p2, q1)) or (d4 == 0 and on_seg(p1, p2, q2)))


def _closest_on_segment(p: Point, a: Point, b: Point) -> Point:
    ax, ay = a
    dx, dy = b[0] - ax, b[1] - ay
    L = dx * dx + dy * dy
    if L == 0:
        return a
    t = max(0.0, min(1.0, ((p[0] - ax) * dx + (p[1] - ay) * dy) / L))
    return (ax + t * dx, ay + t * dy)


def _ring_area(ring: Ring) -> float:
    """Shoelace area in degrees² scaled by cos(lat) — only used to rank specificity."""
    a = 0.0
    for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1]):
        a += (x1 * y2 - x2 * y1) * math.cos(math.radians((y1 + y2) / 2))
    return a / 2


class Region:
    """A node's area of responsibility, built from GeoJSON.

    Accepts a Polygon, MultiPolygon, Feature or FeatureCollection of those.
    """

    def __init__(self, geojson: dict[str, Any]):
        self.geojson = geojson
        self.polygons: list[list[Ring]] = []
        self._collect(geojson)
        if not self.polygons:
            raise ValueError("region contains no polygons")
        self.bbox = BBox.of_points(p for poly in self.polygons for p in poly[0])
        self.area = sum(abs(_ring_area(poly[0])) - sum(abs(_ring_area(h)) for h in poly[1:])
                        for poly in self.polygons)

    def _collect(self, g: dict[str, Any]) -> None:
        t = g.get("type")
        if t == "FeatureCollection":
            for f in g["features"]:
                self._collect(f)
        elif t == "Feature":
            self._collect(g["geometry"])
        elif t == "Polygon":
            self.polygons.append([[tuple(p) for p in ring] for ring in g["coordinates"]])
        elif t == "MultiPolygon":
            for poly in g["coordinates"]:
                self.polygons.append([[tuple(p) for p in ring] for ring in poly])
        else:
            raise ValueError(f"unsupported geometry type {t!r}")

    @classmethod
    def from_bbox(cls, b: BBox) -> "Region":
        ring = b.corners() + [b.corners()[0]]
        return cls({"type": "Polygon", "coordinates": [[list(p) for p in ring]]})

    def contains(self, lat: float, lon: float) -> bool:
        if not self.bbox.contains(lon, lat):
            return False
        for poly in self.polygons:
            if _point_in_ring(lon, lat, poly[0]) and not any(
                    _point_in_ring(lon, lat, hole) for hole in poly[1:]):
                return True
        return False

    def within(self, other: "Region") -> bool:
        """True if this region lies inside `other` (checked on all outer vertices)."""
        return all(other.contains(y, x) or other.distance_km(y, x) < 0.01
                   for poly in self.polygons for x, y in poly[0])

    def centroid(self) -> tuple[float, float]:
        """(lat, lon) of the vertex average of the largest polygon — good enough for labels."""
        ring = max(self.polygons, key=lambda p: abs(_ring_area(p[0])))[0][:-1]
        return (sum(p[1] for p in ring) / len(ring), sum(p[0] for p in ring) / len(ring))

    def intersects_bbox(self, b: BBox) -> bool:
        if not self.bbox.intersects(b):
            return False
        for poly in self.polygons:
            outer = poly[0]
            if any(b.contains(x, y) for x, y in outer):
                return True
            if any(self.contains(y, x) for x, y in b.corners()):
                return True
            for i in range(len(outer) - 1):
                for e1, e2 in b.edges():
                    if _segments_intersect(outer[i], outer[i + 1], e1, e2):
                        return True
        return False

    def distance_km(self, lat: float, lon: float) -> float:
        """0 inside the region, otherwise approx. distance to the nearest edge."""
        if self.contains(lat, lon):
            return 0.0
        best = math.inf
        for poly in self.polygons:
            ring = poly[0]
            for i in range(len(ring) - 1):
                cx, cy = _closest_on_segment((lon, lat), ring[i], ring[i + 1])
                best = min(best, haversine_km(lat, lon, cy, cx))
        return best
