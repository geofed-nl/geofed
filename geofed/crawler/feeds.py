"""RSS 2.0, RSS 1.0 (RDF) and Atom feeds: the cheapest way to find a site's new articles."""
from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass

from .dates import norm_iso
from .extract import normalize_url


@dataclass
class FeedItem:
    url: str
    title: str
    published: str | None


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def parse_feed(xml: str, base: str) -> list[FeedItem]:
    try:
        root = ET.fromstring(xml.lstrip("﻿ \n\r\t"))
    except ET.ParseError:
        return []
    items: list[FeedItem] = []
    for el in root.iter():
        if _local(el.tag) not in ("item", "entry"):
            continue
        link, title, date = None, "", None
        for c in el:
            name = _local(c.tag)
            if name == "link":
                href = c.get("href")  # Atom: <link href="…"/>; RSS: <link>…</link>
                rel = c.get("rel", "alternate")
                if href and rel == "alternate":
                    link = href
                elif (c.text or "").strip() and not link:
                    link = (c.text or "").strip()
            elif name == "title":
                title = (c.text or "").strip()
            elif name in ("pubdate", "published", "date", "issued") and not date:
                date = norm_iso((c.text or "").strip())
            elif name in ("updated", "modified") and not date:
                date = norm_iso((c.text or "").strip())
        url = normalize_url(link, base) if link else None
        if url:
            items.append(FeedItem(url, title, date))
    return items
