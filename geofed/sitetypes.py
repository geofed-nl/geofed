"""What kind of website an entry in the crawl list is, and how that steers its crawl.

A site has one or more types. Each type has a crawl profile; a site with several types
gets the most generous of each setting (the most pages, the deepest links, the most
frequent visits), and the links its types care about are visited first.

    overheid     gemeente, provincie, waterschap: many pages, changing slowly
    bedrijf      a shop or company: a few pages (who, where, what), rarely changing
    vereniging   a club or foundation: news and an agenda, a modest site
    nieuws       a news site: articles via the feed and news pages, visited daily
    evenementen  an agenda: events first, visited daily so new ones show up soon
    persoonlijk  a personal site or blog: a few pages, visited rarely

The types are also shown with every search result from the site.
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any, TypedDict

DAY = 24  # hours


class TypeProfile(TypedDict):
    label: str
    max_pages: int
    max_depth: int
    every_h: int
    revisit: dict[str, float]
    focus: list[str]


TYPES: dict[str, TypeProfile] = {
    "overheid":    {"label": "Overheid",    "max_pages": 500, "max_depth": 4, "every_h": 7 * DAY,
                    "revisit": {"page": 14 * DAY}, "focus": ["news", "event"]},
    "bedrijf":     {"label": "Bedrijf",     "max_pages": 30,  "max_depth": 2, "every_h": 30 * DAY,
                    "revisit": {"page": 30 * DAY}, "focus": []},
    "vereniging":  {"label": "Vereniging",  "max_pages": 100, "max_depth": 3, "every_h": 7 * DAY,
                    "revisit": {"page": 14 * DAY}, "focus": ["news", "event"]},
    "nieuws":      {"label": "Nieuws",      "max_pages": 300, "max_depth": 3, "every_h": 1 * DAY,
                    "revisit": {"news_fresh": 3, "page": 30 * DAY}, "focus": ["news"]},
    "evenementen": {"label": "Evenementen", "max_pages": 200, "max_depth": 3, "every_h": 1 * DAY,
                    "revisit": {"event_upcoming": 12, "page": 30 * DAY}, "focus": ["event"]},
    "persoonlijk": {"label": "Persoonlijk", "max_pages": 20,  "max_depth": 2, "every_h": 30 * DAY,
                    "revisit": {"page": 30 * DAY}, "focus": []},
}
ORDER = list(TYPES)

# where on a website the news and the agenda usually live (path words, Dutch and English)
FOCUS_WORDS = {
    "news": r"nieuws|news|actueel|actualiteit|berichten?|blog|artikel|persbericht|pers",
    "event": r"agenda|evenement|events?|activiteit|kalender|programma|uitagenda|voorstelling",
}


class TypeError_(ValueError):
    pass


def clean(types: str | Iterable[str] | None) -> list[str]:
    """Known types only, each once, in the fixed order."""
    if types is None:
        return []
    if isinstance(types, str):
        types = [types]
    bad = [t for t in types if t not in TYPES]
    if bad:
        raise TypeError_(f"onbekend type {', '.join(map(repr, bad))}; kies uit {', '.join(ORDER)}")
    return [t for t in ORDER if t in set(types)]


def profile(types: list[str], defaults: dict[str, Any]) -> dict[str, Any]:
    """The crawl settings for a site with these types (none: the node's defaults, no schedule)."""
    ps = [TYPES[t] for t in types if t in TYPES]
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


def labels(types: list[str]) -> list[str]:
    return [TYPES[t]["label"] for t in types if t in TYPES]
