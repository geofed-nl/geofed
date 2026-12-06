"""The places in a crawl node's region, and when a page is about them.

A crawl node knows its places by name. For a region that is a gemeente: the gemeente
itself, its woonplaatsen (BAG) and its wijken and buurten (CBS), plus names its operator
adds (a castle, a lake). They are used to pick, from a general website (nos.nl, bd.nl),
only the articles about this region. Everything stays at region level: a name decides
*whether* a page is about the region, not where in it the page is placed.

Each name is
  strong  the gemeente and woonplaatsen with a name of their own: "Vught", "Helvoirt"
  weak    wijken, buurten and names that also exist elsewhere ("Laar", "Gement"):
          they only count next to a strong name
  off     ignored ("Centrum")

A page is about the region if
  * a strong name is in its title or opening, or
  * strong names are mentioned at least STRONG_MENTIONS times (not a passing mention), or
  * it gives a postcode of the region, or
  * a weak name is in its title or opening and a strong name anywhere.
Names match as whole words, with the endings Dutch adds ("Vughtse", "Vughtenaren"), but
not inside other words: "Vughterstraat" (in Den Bosch) is not Vught.

The list is fetched from PDOK by gemeentecode (CBS wijken en buurten, BAG woonplaatsen),
checked against the whole country for names that occur more than once, and saved as
places.json in the data dir, where the settings page edits it. With it the street names
(BAG openbare ruimtes, from the Locatieserver). The words of all these names, and of the
names of the sites in the crawl list, are preferred corrections for a misspelt query word
("Helvort" → Helvoirt, see known_words).
"""
from __future__ import annotations

import math
import json
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    from .node import Node

CBS = "https://service.pdok.nl/cbs/wijkenbuurten/2024/wfs/v1_0"
BAG = "https://service.pdok.nl/lv/bag/wfs/v2_0"
STRONG_MENTIONS = 4
LEAD_CHARS = 600
LOCATIESERVER = "https://api.pdok.nl/bzk/locatieserver/search/v3_1"
KNOWN_TTL = 60.0  # seconds: the words of the names are worked out again at most this often
ENDINGS = r"(?:se|s|enaar|enaren|naar|naren)?"
GENERIC = {  # buurt names that say nothing about where
    "centrum", "binnenstad", "noord", "zuid", "oost", "west", "midden", "dorp", "kern", "stad",
    "buitengebied", "bedrijventerrein", "industrieterrein", "villapark", "landelijk gebied",
    "verspreide huizen", "woonwijk", "nieuwbouw", "oude dorp", "haven", "station", "park",
}
STRENGTHS = ("strong", "weak", "off")


class PlacesError(ValueError):
    pass


def clean_names(raw: str) -> list[str]:
    """CBS wording → place names: 'Verspr huizen Brokkenbroek en Laar' → ['Brokkenbroek', 'Laar']."""
    s = re.sub(r"^Wijk\s+\d+\s*", "", raw.strip())
    s = re.sub(r"(?i)\bverspr(?:eide|\.)?\s+huizen\b", "", s)
    s = re.sub(r"(?i)\ben\s+omgeving\b", "", s)
    out: list[str] = []
    for part in re.split(r"\s+en\s+|\s*[,/&]\s*", s):
        part = " ".join(part.split())
        if len(part) < 3 or part.lower() in GENERIC or re.search(r"(?i)str\.?$", part):
            continue  # too short, generic, or abbreviated ("Molenstr")
        out.append(part)
    return out


def _pattern(name: str) -> re.Pattern[str]:
    return re.compile(r"(?<!\w)" + re.escape(name) + ENDINGS + r"(?!\w)")


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


class Matcher:
    """Is this page about the region? (see the module docstring)"""

    def __init__(self, names: list[dict[str, Any]], postcodes: list[str]):
        self.strong: list[tuple[str, re.Pattern[str]]] = [(n["name"], _pattern(n["name"])) for n in names if n.get("strength") == "strong"]
        self.weak: list[tuple[str, re.Pattern[str]]] = [(n["name"], _pattern(n["name"])) for n in names if n.get("strength") == "weak"]
        self.postcodes = {p[:4] for p in postcodes if p[:4].isdigit()}
        slugs = [_slug(n) for n, _ in self.strong if _slug(n)]
        self.url_re = re.compile(r"(?<![a-z0-9])(" + "|".join(map(re.escape, slugs)) + r")(?![a-z0-9])") if slugs else None

    @staticmethod
    def _hits(pats: list[tuple[str, re.Pattern[str]]], text: str) -> list[str]:
        return [n for n, p in pats if p.search(text or "")]

    def _count(self, text: str) -> int:
        return sum(len(p.findall(text or "")) for _, p in self.strong)

    def about(self, title: str, text: str, postcodes: list[str] | None = None) -> tuple[bool, str | None]:
        """(relevant, the strong name it is about)"""
        lead = f"{title}\n{(text or '')[:LEAD_CHARS]}"
        top = self._hits(self.strong, lead)
        if top:
            return True, top[0]
        everywhere = self._hits(self.strong, f"{title}\n{text}")
        if self._count(f"{title}\n{text}") >= STRONG_MENTIONS:
            return True, everywhere[0]
        if postcodes and self.postcodes & {p.replace(" ", "")[:4] for p in postcodes}:
            return True, everywhere[0] if everywhere else None
        if everywhere and self._hits(self.weak, lead):
            return True, everywhere[0]
        return False, None

    def candidate(self, text: str, url: str = "") -> bool:
        """Worth fetching? A strong name in a title, keywords or description, or in the URL."""
        if self._hits(self.strong, text):
            return True
        return bool(self.url_re and self.url_re.search(url.lower()))


class PlaceList:
    def __init__(self, node: Node, path: str | None):
        self.node = node
        self.path = Path(path) if path else None
        self.data: dict[str, Any] = {"code": None, "gemeente": None, "names": [], "postcodes": [], "streets": [],
                           "fetched": None}
        if self.path and self.path.exists():
            self.data.update(json.loads(self.path.read_text(encoding="utf-8")))
        # -inf: worked out on the first call (monotonic() counts from boot: 0 may be a moment ago)
        self._known: tuple[float, frozenset[str]] = (-math.inf, frozenset())

    # ---- what is known
    def default_name(self) -> str:
        """Without a list: the region's own name, without 'Gemeente'."""
        from .area import name_of
        name = name_of(self.node.cfg.region.geojson) or self.node.id
        return re.sub(r"(?i)^gemeente\s+", "", name).strip()

    def names(self) -> list[dict[str, Any]]:
        return self.data["names"] or [{"name": self.default_name(), "strength": "strong", "source": "gemeente"}]

    def known_words(self) -> frozenset[str]:
        """The words of the region's names: its places (not those turned off), its streets and
        the sites in its crawl list. A spelling variant that is one of them is preferred."""
        at, words = self._known
        if time.monotonic() - at < KNOWN_TTL:
            return words
        from .index import tokenize
        names: list[str] = [n["name"] for n in self.names() if n.get("strength") != "off"]
        names += self.data.get("streets") or []
        sites = getattr(self.node, "sites", None)
        names += [x.get("name") or "" for x in (sites.sites.values() if sites else ())]
        words = frozenset(w for n in names for w in tokenize(n) if len(w) >= 4)
        self._known = (time.monotonic(), words)
        return words

    def matcher(self) -> Matcher:
        return Matcher(self.names(), self.data.get("postcodes") or [])

    def public(self) -> dict[str, Any]:
        return {**self.data, "names": self.names(), "default": not self.data["names"]}

    def _save(self) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.path)

    def update(self, names: list[dict[str, Any]], postcodes: list[str] | None = None) -> dict[str, Any]:
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for n in names:
            name = " ".join(str(n.get("name", "")).split())
            strength = n.get("strength", "weak")
            if not name or name.lower() in seen:
                continue
            if len(name) > 80 or strength not in STRENGTHS:
                raise PlacesError(f"ongeldige plaatsnaam of sterkte: {name!r} ({strength})")
            seen.add(name.lower())
            out.append({"name": name, "strength": strength, "source": n.get("source") or "eigen"})
        if not any(n["strength"] == "strong" for n in out):
            raise PlacesError("geef minstens één sterke naam, bijvoorbeeld de naam van de gemeente of plaats")
        self.data["names"] = out
        self._known = (-math.inf, frozenset())
        if postcodes is not None:
            pcs = sorted({p.strip()[:4] for p in postcodes if p.strip()[:4].isdigit()})
            self.data["postcodes"] = pcs
        self._save()
        return self.public()

    # ---- fetched from PDOK

    async def _wfs(self, url: str, params: dict[str, Any]) -> dict[str, Any]:
        r = await self.node.client.get(url, timeout=30, params={"request": "GetFeature", "service": "WFS",
                                                              "version": "2.0.0", **params})
        r.raise_for_status()
        odd = PlacesError("PDOK gaf een onverwacht antwoord; probeer het later opnieuw")
        if params.get("outputFormat"):
            try:
                return r.json()
            except ValueError:
                raise odd from None
        m = re.search(r'numberMatched="(\d+)"', r.text)
        if m is None:  # f.i. an error message with status 200
            raise odd
        return {"hits": int(m.group(1))}

    async def _count(self, url: str, layer: str, prop: str, value: str) -> int:
        f = f"<Filter><PropertyIsEqualTo><PropertyName>{prop}</PropertyName><Literal>{_xml(value)}</Literal></PropertyIsEqualTo></Filter>"
        hits: int = (await self._wfs(url, {"typeName": layer, "resultType": "hits", "filter": f}))["hits"]
        return hits

    async def find_code(self, name: str) -> str:
        """The CBS gemeentecode for a gemeente name (GM0865 for Vught)."""
        f = f"<Filter><PropertyIsEqualTo matchCase=\"false\"><PropertyName>gemeentenaam</PropertyName><Literal>{_xml(name)}</Literal></PropertyIsEqualTo></Filter>"
        j = await self._wfs(CBS, {"typeName": "wijkenbuurten:gemeenten", "outputFormat": "application/json",
                                  "propertyName": "gemeentecode,gemeentenaam", "filter": f, "count": 2})
        feats: list[dict[str, Any]] = j.get("features") or []
        if not feats:
            raise PlacesError(f"geen gemeente {name!r} bij het CBS; vul de gemeentecode in (bijv. GM0865)")
        code: str = feats[0]["properties"]["gemeentecode"]
        return code

    async def fetch(self, code: str | None = None) -> dict[str, Any]:
        """Build the list from CBS (wijken, buurten, postcodes) and BAG (woonplaatsen)."""
        try:
            given: str = code or self.data.get("code") or await self.find_code(self.default_name())
            code = given.strip().upper()
            if not re.match(r"^GM\d{4}$", code):
                raise PlacesError("gemeentecode: GM en vier cijfers, bijvoorbeeld GM0865")
            f = f"<Filter><PropertyIsEqualTo><PropertyName>gemeentecode</PropertyName><Literal>{code}</Literal></PropertyIsEqualTo></Filter>"
            wijken: list[dict[str, Any]] = (await self._wfs(CBS, {"typeName": "wijkenbuurten:wijken", "outputFormat": "application/json",
                                            "propertyName": "wijknaam,gemeentenaam", "filter": f, "count": 200}))["features"]
            buurten: list[dict[str, Any]] = (await self._wfs(CBS, {"typeName": "wijkenbuurten:buurten", "outputFormat": "application/json",
                                             "propertyName": "buurtnaam,gemeentenaam,meestVoorkomendePostcode",
                                             "filter": f, "count": 1000}))["features"]
            if not buurten:
                raise PlacesError(f"het CBS kent geen buurten voor {code}")
            gemeente: str = buurten[0]["properties"]["gemeentenaam"]
            woonplaatsen = await self._woonplaatsen()
            names: dict[str, dict[str, Any]] = {gemeente.lower(): {"name": gemeente, "strength": "strong", "source": "gemeente"}}
            for w in woonplaatsen:
                if w.lower() not in names:
                    unique = await self._count(BAG, "bag:woonplaats", "woonplaats", w) <= 1
                    names[w.lower()] = {"name": w, "strength": "strong" if unique else "weak", "source": "woonplaats"}
            for feat, prop, source in [(x, "wijknaam", "wijk") for x in wijken] + [(x, "buurtnaam", "buurt") for x in buurten]:
                for n in clean_names(feat["properties"].get(prop) or ""):
                    if n.lower() not in names:
                        names[n.lower()] = {"name": n, "strength": "weak", "source": source}
            postcodes = sorted({str(b["properties"].get("meestVoorkomendePostcode") or "")[:4] for b in buurten} - {""})
        except httpx.HTTPError as exc:
            raise PlacesError(f"PDOK is nu niet bereikbaar ({type(exc).__name__}); probeer het later opnieuw")
        # keep what the operator set by hand: own names, and strengths changed on the page
        old_names: list[dict[str, Any]] = self.data.get("names") or []
        old = {n["name"].lower(): n for n in old_names}
        for k, n in old.items():
            if n.get("source") == "eigen":
                names[k] = n
            elif k in names:
                names[k]["strength"] = n["strength"]
        streets = await self._streets(code)
        self.data.update(code=code, gemeente=gemeente, names=list(names.values()), postcodes=postcodes,
                         streets=self.data.get("streets") or [] if streets is None else streets, fetched=time.time())
        self._known = (-math.inf, frozenset())
        self._save()
        return self.public()

    async def _streets(self, code: str) -> list[str] | None:
        """The municipality's street names (BAG openbare ruimtes) from the Locatieserver; None if it
        could not be asked (the place names are fetched without them then)."""
        base = getattr(getattr(self.node, "geocoder", None), "pdok", None) or LOCATIESERVER
        out: set[str] = set()
        try:
            start, total = 0, 1
            while start < total and start < 5000:
                r = await self.node.client.get(f"{base}/free", timeout=30, params={
                    "q": "*:*", "fq": ["type:weg", f"gemeentecode:{code[2:]}"], "fl": "straatnaam",
                    "rows": 100, "start": start})
                r.raise_for_status()
                resp: dict[str, Any] = r.json()["response"]
                total = int(resp.get("numFound") or 0)
                docs: list[dict[str, Any]] = resp.get("docs") or []
                out.update(d["straatnaam"] for d in docs if d.get("straatnaam"))
                start += 100
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return None
        return sorted(out)

    async def _woonplaatsen(self) -> list[str]:
        """BAG woonplaatsen whose middle lies in this node's region."""
        b = self.node.cfg.region.bbox
        j = await self._wfs(BAG, {"typeName": "bag:woonplaats", "outputFormat": "application/json",
                                  "srsName": "EPSG:4326", "propertyName": "woonplaats,geom", "count": 200,
                                  "bbox": f"{b.min_lat},{b.min_lon},{b.max_lat},{b.max_lon},urn:ogc:def:crs:EPSG::4326"})
        out: list[str] = []
        features: list[dict[str, Any]] = j.get("features") or []
        for f in features:
            pt = _middle(f.get("geometry") or {})
            if pt and self.node.cfg.region.contains(*pt):
                out.append(f["properties"]["woonplaats"])
        return sorted(set(out))


def _xml(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _middle(g: dict[str, Any]) -> tuple[float, float] | None:
    """A rough middle (lat, lon) of a polygon: the average of its outer corners."""
    t = g.get("type")
    c: list[Any] = g.get("coordinates") or []
    rings: list[list[list[float]]] = [c[0]] if t == "Polygon" and c else [p[0] for p in c if p] if t == "MultiPolygon" else []
    pts = [pt for r in rings for pt in r]
    if not pts:
        return None
    return sum(p[1] for p in pts) / len(pts), sum(p[0] for p in pts) / len(pts)
