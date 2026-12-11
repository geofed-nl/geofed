"""What a website in the crawl list is (OpenStreetMap's tags) and how that steers its crawl.

A site is described the way OpenStreetMap describes the place: its OSM object (`osm`, e.g.
"node/123", when it has one) and its tags (`tags`, e.g. amenity=doctors, healthcare=doctor).
Discovery through Overpass fills both; the operator can set them in the crawl list.

How a site is crawled is its crawl profile. The profiles follow from the tags (RULES below);
profiles set by hand win, e.g. for a news site or a blog, which OSM has no object for.
A site with several profiles gets the most generous of each setting (the most pages, the
deepest links, the most frequent visits), and the links each profile cares about first.

    government   municipality, province, water board: many pages, changing slowly
    business     a shop, practice or company: a few pages (who, where, what), rarely changing
    association  a club, school, library or church: news and an agenda, a modest site
    news         a news site: articles via the feed and news pages, visited daily
    events       an agenda, a theatre: events first, visited daily so new ones show up soon
    personal     a personal site or blog: a few pages, visited rarely

The profiles and tags are also shown with every search result from the site. Until 2026-12
the profiles were "types" with Dutch keys (overheid, …); those are still read (OLD).
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any, TypedDict

DAY = 24  # hours


class Profile(TypedDict):
    max_pages: int
    max_depth: int
    every_h: int
    revisit: dict[str, float]
    focus: list[str]


PROFILES: dict[str, Profile] = {
    "government":  {"max_pages": 500, "max_depth": 4, "every_h": 7 * DAY,
                    "revisit": {"page": 14 * DAY}, "focus": ["news", "event"]},
    "business":    {"max_pages": 30,  "max_depth": 2, "every_h": 30 * DAY,
                    "revisit": {"page": 30 * DAY}, "focus": []},
    "association": {"max_pages": 100, "max_depth": 3, "every_h": 7 * DAY,
                    "revisit": {"page": 14 * DAY}, "focus": ["news", "event"]},
    "news":        {"max_pages": 300, "max_depth": 3, "every_h": 1 * DAY,
                    "revisit": {"news_fresh": 3, "page": 30 * DAY}, "focus": ["news"]},
    "events":      {"max_pages": 200, "max_depth": 3, "every_h": 1 * DAY,
                    "revisit": {"event_upcoming": 12, "page": 30 * DAY}, "focus": ["event"]},
    "personal":    {"max_pages": 20,  "max_depth": 2, "every_h": 30 * DAY,
                    "revisit": {"page": 30 * DAY}, "focus": []},
}
ORDER = list(PROFILES)
# the keys before 2026-12, when profiles were "types" with Dutch names
OLD = {"overheid": "government", "bedrijf": "business", "vereniging": "association",
       "nieuws": "news", "evenementen": "events", "persoonlijk": "personal"}

# the OSM keys that say what a place is (the main tags, as OSM's editors use them)
MAIN_KEYS = ("amenity", "shop", "craft", "office", "healthcare", "tourism", "leisure", "club",
             "sport", "historic", "emergency")
# tags → crawl profile: the first rule that matches a tag counts (None: any value). A main tag
# no rule matches is a business: most places in OSM with a website are.
RULES: list[tuple[str, frozenset[str] | None, str]] = [
    ("amenity", frozenset({"townhall", "courthouse", "police", "fire_station"}), "government"),
    ("office", frozenset({"government"}), "government"),
    ("office", frozenset({"newspaper"}), "news"),
    ("amenity", frozenset({"theatre", "cinema", "arts_centre", "events_venue", "conference_centre",
                           "music_venue"}), "events"),
    ("tourism", frozenset({"museum", "gallery"}), "events"),
    ("amenity", frozenset({"library", "community_centre", "social_centre", "school", "kindergarten",
                           "college", "university", "place_of_worship", "scout_hut"}), "association"),
    ("office", frozenset({"association", "foundation", "ngo", "charity", "religion", "political_party"}),
     "association"),
    ("club", None, "association"),
    ("sport", None, "association"),
]

# where on a website the news and the agenda usually live (path words, Dutch and English)
FOCUS_WORDS = {
    "news": r"nieuws|news|actueel|actualiteit|berichten?|blog|artikel|persbericht|pers",
    "event": r"agenda|evenement|events?|activiteit|kalender|programma|uitagenda|voorstelling",
}

OSM_REF = re.compile(r"(?:https?://(?:www\.)?openstreetmap\.org/)?(node|way|relation)[/ ]?(\d+)/?", re.I)
TAG_KEY = re.compile(r"[a-z][a-z0-9_:.-]{0,63}")
MAX_TAGS = 100  # an OSM object has a few to a few dozen


class TypeError_(ValueError):
    pass


def clean(profiles: str | Iterable[str] | None) -> list[str]:
    """Known profiles only (the old Dutch keys translated), each once, in the fixed order."""
    if profiles is None:
        return []
    if isinstance(profiles, str):
        profiles = [profiles]
    given = {OLD.get(p, p) for p in profiles}
    bad = sorted(p for p in given if p not in PROFILES)
    if bad:
        raise TypeError_(f"unknown crawl profile {', '.join(map(repr, bad))}; choose from {', '.join(ORDER)}")
    return [p for p in ORDER if p in given]


def clean_tags(tags: Mapping[str, Any] | str | None) -> dict[str, str]:
    """OSM tags as key → value: a mapping, or text like "amenity=doctors; healthcare=doctor"
    (also with commas), or one per line: then a ";" is part of the value, as in OSM
    (cuisine=french;wine_bar). Keys lowercase as in OSM; empty values are left out."""
    if not tags:
        return {}
    pairs: list[tuple[str, str]]
    if isinstance(tags, str):
        pairs = []
        split = r"\n" if "\n" in tags.strip("\n") or tags.endswith("\n") else r"[;\n]|,(?=\s*[a-z][a-z0-9_:.-]*\s*=)"
        for part in re.split(split, tags):
            if not part.strip():
                continue
            if "=" not in part:
                raise TypeError_(f"not an OSM tag (key=value): {part.strip()!r}")
            k, v = part.split("=", 1)
            pairs.append((k, v))
    else:
        pairs = [(str(k), str(v)) for k, v in tags.items()]
    out: dict[str, str] = {}
    for k, v in pairs:
        k, v = k.strip().lower(), v.strip()
        if not v:
            continue
        if not TAG_KEY.fullmatch(k) or len(v) > 255:
            raise TypeError_(f"not an OSM tag: {k}={v}")
        out[k] = v
    if len(out) > MAX_TAGS:
        raise TypeError_(f"at most {MAX_TAGS} tags")
    return out


def valid_tags(tags: Mapping[str, Any]) -> dict[str, str]:
    """An OSM object's tags as they are, leniently: what clean_tags would refuse (a key OSM
    allows but this doesn't, a value over 255 characters) is left out, the main keys kept first."""
    out: dict[str, str] = {}
    for k, v in sorted(tags.items(), key=lambda kv: (str(kv[0]) not in MAIN_KEYS, str(kv[0]))):
        k, v = str(k).strip().lower(), " ".join(str(v).split())
        if v and TAG_KEY.fullmatch(k) and len(v) <= 255 and len(out) < MAX_TAGS:
            out[k] = v
    return out


def clean_osm(ref: str | None) -> str | None:
    """An OSM object as "node/123": also from "way 5", "relation/7" or an openstreetmap.org link."""
    ref = (ref or "").strip()
    if not ref:
        return None
    m = OSM_REF.fullmatch(ref)
    if not m:
        raise TypeError_(f"not an OpenStreetMap object (node/…, way/…, relation/… or its link): {ref!r}")
    return f"{m.group(1).lower()}/{int(m.group(2))}"


def from_tags(tags: Mapping[str, str]) -> list[str]:
    """The crawl profiles the tags point to (RULES), in the fixed order."""
    found: set[str] = set()
    for k, v in tags.items():
        for key, values, prof in RULES:
            if k == key and (values is None or v in values):
                found.add(prof)
                break
        else:
            if k in MAIN_KEYS:
                found.add("business")
    return [p for p in ORDER if p in found]


def crawl_profiles(site: Mapping[str, Any]) -> list[str]:
    """A site's crawl profiles: those set by hand, else those its tags point to."""
    return list(site.get("profiles") or []) or from_tags(site.get("tags") or {})


def profile(profiles: list[str], defaults: dict[str, Any]) -> dict[str, Any]:
    """The crawl settings for a site with these profiles (none: the node's defaults, no schedule)."""
    ps = [PROFILES[p] for p in profiles if p in PROFILES]
    if not ps:
        return {"max_pages": defaults["max_pages_per_site"], "max_depth": defaults["max_depth"],
                "every_h": None, "revisit": {}, "focus": None}
    revisit: dict[str, float] = {}
    for p in ps:
        for k, h in p["revisit"].items():
            revisit[k] = min(h, revisit.get(k, h))
    focus = sorted({f for p in ps for f in p["focus"]})
    return {"max_pages": max(p["max_pages"] for p in ps), "max_depth": max(p["max_depth"] for p in ps),
            "every_h": min(p["every_h"] for p in ps), "revisit": revisit,
            "focus": re.compile(r"/[^?#]*(" + "|".join(FOCUS_WORDS[f] for f in focus) + r")", re.I) if focus else None}
