"""Decide whether a page is about the region, and where to put it on the map."""
from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, cast

from ..geo import Region
from .extract import Page

if TYPE_CHECKING:
    from ..places import Matcher


@dataclass
class Placement:
    relevance: float
    lat: float | None   # None: no clear position; the page is about the whole area
    lon: float | None
    how: str            # jsonld | site | pin | postcode | place | area
    place: str | None   # e.g. "Helvoirt"
    in_region_evidence: bool  # postcode or coordinates inside the region


class Placer(Protocol):
    """What the crawler places pages with: a Gazetteer or one of the placers below."""

    def point_ok(self, lat: float, lon: float) -> bool: ...

    def place(self, page: Page, site_point: tuple[float, float] | None = None) -> Placement: ...


class Gazetteer:
    def __init__(self, cfg: dict[str, Any], region: Region):
        self.region = region
        # a place without coordinates (None) is recognised by name, but gives no position
        self.places: dict[str, tuple[float, float] | None] = {
            k: cast("tuple[float, float]", tuple(v)) if v else None for k, v in cfg["places"].items()}
        self.postcodes: dict[str, str] = cfg.get("postcodes", {})
        names: list[str] = list(self.places) + cfg.get("aliases", [])
        self._names = re.compile(r"\b(" + "|".join(re.escape(n) for n in
                                                    sorted(names, key=len, reverse=True)) + r")\b", re.I)
        self._alias_to_place: dict[str, str] = {}
        for n in names:
            self._alias_to_place[n.lower()] = next(
                (p for p in self.places if p.lower() in n.lower()), next(iter(self.places)))

    def point_ok(self, lat: float, lon: float) -> bool:
        return self.region.contains(lat, lon)

    def place(self, page: Page, site_point: tuple[float, float] | None = None) -> Placement:
        text = f"{page.title}\n{page.description}\n{page.text}"
        mentions = Counter(self._alias_to_place[m.lower()] for m in self._names.findall(text))
        title_hit = bool(self._names.search(page.title))

        pcs = [pc[:4] for pc in page.postal_codes if pc[:4] in self.postcodes]
        pc_places = Counter(self.postcodes[p] for p in pcs)
        geo_in = [(la, lo) for la, lo in page.geo_points if self.region.contains(la, lo)]

        relevance = (min(sum(mentions.values()), 5) + 2 * title_hit
                     + 3 * min(len(pcs), 3) + 5 * bool(geo_in))
        evidence = bool(pcs or geo_in)

        lat: float | None
        lon: float | None
        place: str | None
        if geo_in:
            (lat, lon), how = geo_in[0], "jsonld"
            place = (pc_places or mentions or Counter([None])).most_common(1)[0][0]
        elif site_point and self.region.contains(*site_point):
            (lat, lon), how = site_point, "site"
            place = (pc_places or mentions or Counter([None])).most_common(1)[0][0]
            evidence = True
        elif pc_places:
            place = pc_places.most_common(1)[0][0]
            (lat, lon), how = self.places[place] or (None, None), "postcode"
        elif mentions:
            place = mentions.most_common(1)[0][0]
            (lat, lon), how = self.places[place] or (None, None), "place"
        else:
            # no clear position: the page is about the whole area, not about its centre
            place, how, lat, lon = None, "area", None, None
        return Placement(float(relevance), lat, lon, how, place, evidence)


class PinnedPlacer:
    """Placement for a local site: the whole site belongs to the region it is in.
    A page goes to its own coordinates (schema.org, geo.position) if they fall in that
    region, else to the site's pin, else to the site's own address (found on its
    first page). Without any of those it gets no position: it is about the whole area."""

    def __init__(self, pin: tuple[float, float] | None, owns: Callable[[float, float], bool]):
        self.pin = pin
        self.owns = owns  # (lat, lon) -> bool: is this point owned by the target region?

    def point_ok(self, lat: float, lon: float) -> bool:
        return self.owns(lat, lon)

    def place(self, page: Page, site_point: tuple[float, float] | None = None) -> Placement:
        for la, lo in page.geo_points:
            if self.owns(la, lo):
                return Placement(0.0, la, lo, "jsonld", None, True)
        if self.pin:
            return Placement(0.0, self.pin[0], self.pin[1], "pin", None, True)
        if site_point and self.owns(*site_point):
            return Placement(0.0, site_point[0], site_point[1], "site", None, True)
        return Placement(0.0, None, None, "area", None, True)


class PlaceListPlacer:
    """For a general website (nos.nl): a page counts only if it is about the node's region by
    the place list (places.py). It is placed at region level, about the whole area;
    events keep their own venue (point_ok) if it lies in the region."""

    def __init__(self, matcher: Matcher, owns: Callable[[float, float], bool]):
        self.matcher = matcher
        self.owns = owns

    def point_ok(self, lat: float, lon: float) -> bool:
        return self.owns(lat, lon)

    def place(self, page: Page, site_point: tuple[float, float] | None = None) -> Placement:
        ok, name = self.matcher.about(page.title, page.main_text, page.postal_codes)
        return Placement(1.0 if ok else 0.0, None, None, "area", name, False)
