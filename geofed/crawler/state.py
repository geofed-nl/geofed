"""What the crawler remembers between runs, so a recrawl only does new work.

Per URL: validators (ETag, Last-Modified), a hash of the extracted content, when it
was fetched, what kind of page it was, the documents it produced and its links.

* Conditional requests: an unchanged page answers 304 and costs almost nothing.
* Unchanged content is not re-indexed; changed pages replace their old documents,
  and documents a page no longer produces (a removed event) are deleted.
* Pages that are gone (404/410) have their documents deleted.
* Revisit policy: hubs, feeds and fresh news are checked every run; old news
  articles and past events rarely; other pages weekly. Skipped pages still pass
  on their stored links, so the crawl reaches the same pages as before.
"""
from __future__ import annotations

import datetime as dt
import json
import time
from pathlib import Path

from .dates import to_date

HOUR = 3600.0
# Bump when extraction changes what a page becomes (content, kind, events, dates): pages
# processed by an older version are fetched and processed again, not answered with a 304.
EXTRACTOR_VERSION = 7  # 7: event dates from eventSchedule, event ids by their page
DEFAULT_REVISIT_HOURS = {
    "hub": 0,          # overview pages and homepages: this is where new content appears
    "feed": 0,
    "news_fresh": 6,   # published in the last 14 days
    "news_old": 24 * 90,
    "event_upcoming": 24,
    "event_past": 24 * 365,
    "page": 24 * 7,
    "error": 24,
}


class CrawlState:
    def __init__(self, path: str | Path | None = None, data: dict | None = None,
                 revisit_hours: dict | None = None):
        self.path = Path(path) if path else None
        if data is None and self.path and self.path.exists():
            data = json.loads(self.path.read_text(encoding="utf-8"))
        data = data or {}
        self.pages: dict[str, dict] = data.get("pages", {})
        self.feeds: dict[str, dict] = data.get("feeds", {})   # feed url -> {host, local, fetched, etag, lm}
        self.sites: dict[str, dict] = data.get("sites", {})   # host -> {local, lat, lon}
        self.revisit = {**DEFAULT_REVISIT_HOURS, **(revisit_hours or {})}

    def to_dict(self) -> dict:
        return {"pages": self.pages, "feeds": self.feeds, "sites": self.sites}

    def save(self) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.to_dict(), ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    def doc_ids(self) -> set[str]:
        return {d for p in self.pages.values() for d in p.get("docs", [])}

    # ---- revisit policy -------------------------------------------------
    def category(self, entry: dict, today: dt.date) -> str:
        kind = entry.get("kind", "page")
        if entry.get("status", 200) >= 400:
            return "error"
        if kind == "news":
            pub = to_date(entry.get("published"))
            return "news_fresh" if pub and (today - pub).days <= 14 else "news_old"
        if kind == "event":
            end = to_date(entry.get("last_event"))
            return "event_upcoming" if not end or end >= today else "event_past"
        return kind if kind in self.revisit else "page"

    def due(self, entry: dict | None, now: float | None = None, today: dt.date | None = None) -> bool:
        if not entry or not entry.get("fetched") or entry.get("v") != EXTRACTOR_VERSION:
            return True
        now = now or time.time()
        hours = self.revisit[self.category(entry, today or dt.date.today())]
        return now - entry["fetched"] >= hours * HOUR
