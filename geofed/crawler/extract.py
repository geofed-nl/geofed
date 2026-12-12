"""Dependency-free HTML extraction: title, description, links, language, structured
geo data (schema.org JSON-LD, geo/ICBM meta tags), and what kind of page it is:

* the main content, without menus, sidebars and link lists (see content.py)
* a news article and its publication date
* events: from schema.org data, from agenda listings, or a single event page
* RSS/Atom feeds the site advertises
"""
from __future__ import annotations

import datetime as dt
import html as htmllib
import json
import re
from dataclasses import dataclass, field
from typing import Any, cast
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit, urlunsplit

from . import content as C
from .dates import first_date, norm_iso

SKIP_TAGS = {"script", "style", "noscript", "template", "svg", "iframe", "head"}
BLOCK_TAGS = {"p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "br", "tr", "section",
              "article", "header", "footer", "td", "dd", "dt", "address"}
BINARY_EXT = re.compile(r"\.(pdf|jpe?g|png|gif|webp|svg|ico|zip|rar|7z|gz|mp[34]|mov|avi|"
                        r"docx?|xlsx?|pptx?|odt|ods|exe|dmg|iso|css|js|json|xml|rss|woff2?|ttf)$", re.I)
TRACKING = re.compile(r"^(utm_|fbclid|gclid|mc_|_ga|ref$|sessionid|phpsessid)", re.I)


def normalize_url(url: str, base: str | None = None) -> str | None:
    if base:
        url = urljoin(base, url)
    try:
        p = urlsplit(url.strip())
    except ValueError:
        return None
    if p.scheme not in ("http", "https") or not p.hostname:
        return None
    host = p.hostname.lower()
    port = f":{p.port}" if p.port and p.port not in (80, 443) else ""
    path = p.path or "/"
    if BINARY_EXT.search(path):
        return None
    query = urlencode([(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
                       if not TRACKING.match(k)])
    return urlunsplit((p.scheme, host + port, path, query, ""))


def host_of(url: str) -> str:
    """Site key: host without 'www.', plus the port if it is non-standard."""
    h = urlsplit(url).netloc.lower().rsplit("@", 1)[-1]
    h = h.removesuffix(":80").removesuffix(":443")
    return h[4:] if h.startswith("www.") else h


@dataclass
class Event:
    name: str
    start: str | None             # ISO date or date-time
    end: str | None = None
    url: str | None = None
    description: str = ""
    venue: str = ""               # place name and address, as one line
    street: str = ""              # street and number of the venue, if given
    locality: str = ""
    postal_code: str = ""
    geo: tuple[float, float] | None = None
    status: str = ""              # e.g. "cancelled"
    source: str = "jsonld"        # jsonld | microdata | listing | page


@dataclass
class Page:
    url: str
    title: str = ""
    description: str = ""
    text: str = ""                # all visible text (address and postcode evidence lives in footers)
    main_text: str = ""           # the content that matters, for the search index
    lang: str | None = None
    canonical: str | None = None
    links: list[str] = field(default_factory=list[str])
    geo_points: list[tuple[float, float]] = field(default_factory=list[tuple[float, float]])  # (lat, lon)
    postal_codes: list[str] = field(default_factory=list[str])
    addresses: list[str] = field(default_factory=list[str])   # postal addresses of the site itself (not of event venues)
    contact: dict[str, str] = field(default_factory=dict[str, str])  # phone, email, opening_hours (contact_of)
    noindex: bool = False
    nofollow: bool = False
    kind: str = "page"            # page | news | event | hub
    published: str | None = None  # news: publication date
    events: list[Event] = field(default_factory=list[Event])
    feeds: list[str] = field(default_factory=list[str])
    frames: list[str] = field(default_factory=list[str])  # embedded pages (an agenda widget): part of this page


class _Parser(C.Builder):
    """One pass over the HTML: the element tree (for the main content, events and news) and,
    alongside, the title, meta tags, links, JSON-LD and the page's text."""

    def __init__(self) -> None:
        super().__init__()
        self.skip = 0
        self.in_title = False
        self.in_jsonld = False
        self.title: list[str] = []
        self.text: list[str] = []
        self.jsonld: list[str] = []
        self.meta: dict[str, str] = {}
        self.links: list[str] = []
        self.lang: str | None = None
        self.canonical: str | None = None
        self.feeds: list[str] = []
        self.frames: list[str] = []
        self.tels: list[str] = []     # tel: links
        self.mails: list[str] = []    # mailto: links

    def handle_starttag(self, tag: str, attrs: C.Attrs) -> None:
        self._start(tag, self._open(tag, attrs).attrs)

    def handle_startendtag(self, tag: str, attrs: C.Attrs) -> None:
        self._start(tag, self._open_void(tag, attrs).attrs)
        self._end(tag)

    def handle_endtag(self, tag: str) -> None:
        super().handle_endtag(tag)
        self._end(tag)

    def _start(self, tag: str, a: dict[str, str]) -> None:
        if tag == "html" and a.get("lang"):
            self.lang = a["lang"].split("-")[0].lower()
        elif tag == "title":
            self.in_title = True
        elif tag == "script" and "ld+json" in a.get("type", ""):
            self.in_jsonld = True
        elif tag == "meta":
            key = (a.get("name") or a.get("property") or "").lower()
            if key:
                self.meta[key] = a.get("content", "")
        elif tag == "link" and "canonical" in a.get("rel", "").lower():
            self.canonical = a.get("href")
        elif (tag == "link" and "alternate" in a.get("rel", "").lower()
              and a.get("type", "").lower() in ("application/rss+xml", "application/atom+xml") and a.get("href")):
            self.feeds.append(a["href"])
        elif tag in ("iframe", "frame") and a.get("src"):
            self.frames.append(a["src"])  # embedded agendas and widgets live on other pages
        elif tag == "a" and a.get("href", "").strip().lower().startswith(("tel:", "mailto:")):
            href = a["href"].strip()
            (self.tels if href.lower().startswith("tel:") else self.mails).append(href.split(":", 1)[1])
        elif tag == "a" and a.get("href") and "nofollow" not in a.get("rel", ""):
            self.links.append(a["href"])
        if tag in SKIP_TAGS:
            self.skip += 1
        if tag in BLOCK_TAGS:
            self.text.append("\n")

    def _end(self, tag: str) -> None:
        if tag == "title":
            self.in_title = False
        elif tag == "script":
            self.in_jsonld = False
        if tag in SKIP_TAGS and self.skip:
            self.skip -= 1

    def handle_data(self, data: str) -> None:
        super().handle_data(data)
        if self.in_title:
            self.title.append(data)
        elif self.in_jsonld:
            self.jsonld.append(data)
        elif not self.skip:
            self.text.append(data)


def _walk_jsonld(obj: Any, points: list[tuple[float, float]], postcodes: list[str],
                 addresses: list[str] | None = None, in_event: bool = False) -> None:
    if isinstance(obj, list):
        for o in cast(list[Any], obj):
            _walk_jsonld(o, points, postcodes, addresses, in_event)
    elif isinstance(obj, dict):
        obj = cast(dict[str, Any], obj)
        types = obj.get("@type")
        in_event = in_event or any("Event" in str(x) for x in (cast(list[Any], types) if isinstance(types, list) else [types]))
        geo = obj.get("geo")
        if isinstance(geo, dict):
            geo = cast(dict[str, Any], geo)
            try:
                points.append((float(geo["latitude"]), float(geo["longitude"])))
            except (KeyError, TypeError, ValueError):
                pass
        found = obj.get("address")
        addr = cast(dict[str, Any], found) if isinstance(found, dict) else None
        if addr is not None and addr.get("postalCode"):
            postcodes.append(str(addr["postalCode"]))
        if addresses is not None and not in_event and addr is not None:  # an event's venue is not the site's address
            a = address_line(addr.get("streetAddress"), addr.get("postalCode"), addr.get("addressLocality"))
            if a and a not in addresses:
                addresses.append(a)
        for v in obj.values():
            if isinstance(v, (dict, list)):
                _walk_jsonld(v, points, postcodes, addresses, in_event)


def address_line(street: object, postcode: object, locality: object) -> str | None:
    """'Taalstraat 1', '5261 BD', 'Vught' → 'Taalstraat 1, 5261 BD Vught' (a street and a postcode or place needed)."""
    line = " ".join(str(street or "").split())
    if not line or not re.search(r"\d", line) or re.match(r"(?i)postbus|antwoordnummer|p\.?o\.? box", line):
        return None  # no number, or a PO box: not a place you can stand
    rest = " ".join(x for x in (" ".join(str(postcode or "").split()), " ".join(str(locality or "").split())) if x)
    return f"{line}, {rest}" if rest else None


# "Taalstraat 1, 5261 BD Vught" or the same over two lines, in the text of a page (a full postcode needed)
ADDRESS_NL = re.compile(
    r"(?P<street>[A-Z\u00C0-\u017F][\w\u00C0-\u017F'.\-]*(?:[ \t][\w\u00C0-\u017F'.\-]+){0,4}?)[ \t]+"
    r"(?P<nr>\d{1,5}(?:[ \t]?[a-zA-Z])?(?:[-/]\d{1,4})?)[ \t]*[,\n][ \t]*"
    r"(?P<pc>[1-9]\d{3}[ \t]?(?!SA|SD|SS)[A-Z]{2})[ \t]+(?P<town>[A-Z\u00C0-\u017F'][\w\u00C0-\u017F'\-]+(?:[ \t][A-Z][\w\u00C0-\u017F'\-]+)?)")


PARTICLES = {"van", "de", "der", "den", "het", "'t", "tot", "ter", "ten", "te", "op", "in", "aan", "bij", "la", "le", "du"}


def _street_name(words: str) -> str:
    """'Kom langs op Sint Elisabethstraat' → 'Sint Elisabethstraat': the capitalised words (and
    particles like 'van', 'tot') right before the house number."""
    ws = words.split()
    i = len(ws)
    while i > 0 and (ws[i - 1][:1].isupper() or ws[i - 1].lower() in PARTICLES):
        i -= 1
    keep = ws[i:]
    while keep and keep[0].lower() in PARTICLES and len(keep) > 1 and not keep[0][:1].isupper():
        keep = keep[1:]
    return " ".join(keep) or ws[-1]


def text_addresses(text: str, limit: int = 5) -> list[str]:
    out: list[str] = []
    for m in ADDRESS_NL.finditer(text):
        a = address_line(f"{_street_name(m['street'])} {m['nr']}", m["pc"], m["town"])
        if a and a not in out:
            out.append(a)
        if len(out) >= limit:
            break
    return out


POSTCODE_NL = re.compile(r"\b([1-9]\d{3})\s?(?!SA|SD|SS)([A-Z]{2})\b")
EVENT_WORDS = re.compile(r"(?:^|[/_\-\s])(agenda|evenement|evenementen|events?|activiteit|activiteiten|"
                         r"kalender|klender|calendar|uitagenda|programma|voorstelling|voorstellingen|"
                         r"concert|concerten|tickets?)(?:$|[/_\-\s.])", re.I)
NEWS_WORDS = re.compile(r"(?:^|[/_\-\s])(nieuws|news|actueel|actualiteiten|blog|berichten|bericht|"
                        r"persbericht|persberichten|nieuwsbericht|article|artikel)(?:$|[/_\-\s.])", re.I)
NEWS_TYPES = {"newsarticle", "article", "blogposting", "reportagenewsarticle", "analysisnewsarticle",
              "opinionnewsarticle", "livebloposting", "liveblogposting", "socialmediaposting"}
# overview pages: an agenda's day/month/list views, archives, page 2 of the news
OVERVIEW_TITLE = re.compile(r"^\s*(evenementen|events?|agenda|activiteiten|kalender|klender|archief|archive|"
                            r"nieuws|news|berichten|blog|uitagenda)\b|\b(pagina|page)\s+\d+\b", re.I)
OVERVIEW_PATH = re.compile(r"/(page|pagina)/\d+|[?&](page|paged|pagina|pg)=\d+|/\d{4}-\d{2}(-\d{2})?/?$|"
                           r"/(lijst|list|maand|month|dag|day|week|vandaag|today|categorie|category|tag)/", re.I)
DATE_CLASS = re.compile(r"published|entry-date|post-date|pubdate|posted|updated|datum|(^|[\s_-])date([\s_-]|$)", re.I)


def extract(html: str, url: str, today: dt.date | None = None,
            feed_date: str | None = None) -> Page:
    """feed_date: publication date of this URL according to the site's RSS/Atom feed."""
    today = today or dt.date.today()
    p = _Parser()
    try:
        p.feed(html)
        p.close()
    except Exception:  # broken HTML: keep what we parsed so far
        pass
    text = re.sub(r"[ \t\r\f\v]+", " ", "".join(p.text))
    text = re.sub(r"\s*\n\s*", "\n", text).strip()
    robots = p.meta.get("robots", "").lower()
    page = Page(
        url=url,
        title=" ".join("".join(p.title).split())[:300],
        description=htmllib.unescape(p.meta.get("description") or p.meta.get("og:description") or "").strip()[:500],
        text=text,
        lang=p.lang,
        canonical=normalize_url(p.canonical, url) if p.canonical else None,
        noindex="noindex" in robots,
        nofollow="nofollow" in robots,
    )
    seen: set[str] = set()
    for href in p.links:
        n = normalize_url(href, url)
        if n and n not in seen:
            seen.add(n)
            page.links.append(n)
    for src in p.frames:
        n = normalize_url(src, url)
        if n and n not in page.frames and not re.search(r"youtube|vimeo|google\.|facebook|instagram|"
                                                         r"twitter|spotify|soundcloud|maps\.", n):
            page.frames.append(n)
    for href in p.feeds:
        n = _feed_url(href, url)
        # site feeds only: not comment feeds, and not the page's own feed (WordPress gives every
        # post one, /slug/feed/, which lists its comments)
        own = url.rstrip("/") + "/"
        if (n and n not in page.feeds and not re.search(r"/comments?/|reacties", n)
                and not (n.startswith(own) and n != own and urlsplit(url).path not in ("", "/"))):
            page.feeds.append(n)

    objects: list[dict[str, Any]] = []
    for block in p.jsonld:
        try:
            data = json.loads(block)
        except ValueError:
            continue
        _walk_jsonld(data, page.geo_points, page.postal_codes, page.addresses)
        _flatten(data, objects)
    pos = p.meta.get("geo.position") or p.meta.get("icbm")
    if pos:
        try:
            lat, lon = (float(x) for x in re.split(r"[;,]\s*", pos.strip())[:2])
            page.geo_points.append((lat, lon))
        except ValueError:
            pass
    page.contact = contact_of(p.jsonld, p.tels, p.mails)
    page.postal_codes += ["".join(m) for m in POSTCODE_NL.findall(text)]
    page.addresses += [a for a in text_addresses(text) if a not in page.addresses]

    # ---- structure: main content, events, news
    root = p.root
    content = C.main_content(root)
    page.main_text = content.text
    path = urlsplit(url).path
    h1 = root.find("h1")
    heading = C.text_of(h1) if h1 is not None else ""

    page.events = _jsonld_events(objects, url) or _microdata_events(root, url, today)
    if not page.events:
        page.events = _listing_events(root, url, f"{path} {page.title} {heading}", today)

    page.published, is_news = _news_date(objects, p.meta, root, content, today)
    if feed_date and not page.published:
        page.published, is_news = feed_date, True
    elif feed_date:
        is_news = True
    single_event = (len(page.events) == 1 and (page.events[0].url in (None, url) or
                                               normalize_url(page.events[0].url or "", url) == url))
    overview = (len(page.events) >= 2 or bool(OVERVIEW_PATH.search(url))
                or bool(OVERVIEW_TITLE.search(heading or page.title)))
    if overview and not single_event:
        page.kind = "hub"  # a listing: its items are documents of their own
    elif single_event:
        page.kind = "event"
    elif not page.events and not content.is_hub and _looks_like_event_page(path, heading):
        start = _first_date_in(content, today, future=True)
        if start:
            page.kind = "event"
            page.events = [Event(heading or page.title, start, url=url, description=page.main_text[:1000],
                                 source="page")]
    if page.kind == "page":
        if is_news and page.published and not content.is_hub:
            page.kind = "news"
        elif content.is_hub:
            page.kind = "hub"
    return page


def _feed_url(href: str, base: str) -> str | None:
    """Like normalize_url, but feed URLs may end in .xml/.rss."""
    try:
        u = urlsplit(urljoin(base, href.strip()))
    except ValueError:
        return None
    return urlunsplit((u.scheme, u.netloc.lower(), u.path or "/", u.query, "")) if u.scheme in ("http", "https") else None


# ---------------------------------------------------------------- schema.org JSON-LD
# ---- contact details: a website's own phone, e-mail and opening hours
DAYS = {"monday": "Mo", "tuesday": "Tu", "wednesday": "We", "thursday": "Th", "friday": "Fr",
        "saturday": "Sa", "sunday": "Su", "publicholidays": "PH"}
WEEK = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"]
NOT_THE_SITE = {"event", "person", "offer", "review", "jobposting", "product"}  # their phone isn't the site's
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")


def phone_number(raw: object) -> str | None:
    """A phone number as written, if it looks like one (8 to 15 digits). schema.org allows a
    list ("telephone": ["+31…", …]): the first that is one."""
    if isinstance(raw, list):
        return next((x for x in map(phone_number, cast("list[object]", raw)) if x), None)
    text = " ".join(unquote(str(raw or "")).split()).removeprefix("tel:").strip()
    return text if 8 <= len(re.sub(r"\D", "", text)) <= 15 and re.fullmatch(r"[\d\s+()./-]+", text) else None


def email_address(raw: object) -> str | None:
    """An e-mail address, lower case (from a list: the first that is one)."""
    if isinstance(raw, list):
        return next((x for x in map(email_address, cast("list[object]", raw)) if x), None)
    text = unquote(str(raw or "")).removeprefix("mailto:").split("?")[0].strip()
    return text.lower() if EMAIL.fullmatch(text) else None


def _hhmm(t: object) -> str | None:
    m = re.match(r"(\d{1,2}):(\d{2})", str(t or ""))
    return f"{int(m[1]):02d}:{m[2]}" if m else None


def opening_hours(obj: dict[str, Any]) -> str | None:
    """schema.org openingHours ("Mo-Fr 08:00-17:00", OSM's own syntax) or
    openingHoursSpecification, as OSM's opening_hours: "Mo-Fr 08:00-17:00; Sa 09:00-12:00"."""
    given: Any = obj.get("openingHours")
    if isinstance(given, str) and given.strip():
        return " ".join(given.split())
    if isinstance(given, list) and given:
        return "; ".join(" ".join(str(x).split()) for x in cast(list[Any], given) if str(x).strip()) or None
    spec: Any = obj.get("openingHoursSpecification")
    specs: list[Any] = cast(list[Any], spec) if isinstance(spec, list) else [spec] if isinstance(spec, dict) else []
    hours: dict[str, list[str]] = {}
    for raw in specs:
        if not isinstance(raw, dict):
            continue
        sp = cast(dict[str, Any], raw)
        if sp.get("validFrom") or sp.get("validThrough"):
            continue  # a holiday or a season: not the usual week
        opens, closes = _hhmm(sp.get("opens")), _hhmm(sp.get("closes"))
        if not opens or not closes:
            continue
        raw_days: Any = sp.get("dayOfWeek")
        days = cast(list[Any], raw_days) if isinstance(raw_days, list) else [raw_days]
        for d in days:
            day = DAYS.get(str(d or "").rsplit("/", 1)[-1].lower())
            if day:
                span = "off" if opens == closes == "00:00" else f"{opens}-{closes}"
                if span not in hours.setdefault(day, []):
                    hours[day].append(span)
    if not hours:
        return None
    # consecutive days with the same hours together: Mo-Fr 08:00-17:00
    rules: list[str] = []
    order = [d for d in WEEK + ["PH"] if d in hours]
    i = 0
    while i < len(order):
        j = i
        while (j + 1 < len(order) and hours[order[j + 1]] == hours[order[i]] and order[j + 1] != "PH"
               and WEEK.index(order[j + 1]) == WEEK.index(order[j]) + 1):
            j += 1
        days = order[i] if i == j else f"{order[i]}-{order[j]}" if j > i + 1 else f"{order[i]},{order[j]}"
        rules.append(f"{days} {','.join(hours[order[i]])}")
        i = j + 1
    return "; ".join(rules)


def _contact_objects(data: Any, out: list[dict[str, Any]], skip: bool = False) -> None:
    """The JSON-LD objects that may say how to reach the website's owner: an Organization,
    LocalBusiness, Place and the like, nested too, but not an event, a person or an offer."""
    if isinstance(data, list):
        for d in cast(list[Any], data):
            _contact_objects(d, out, skip)
    elif isinstance(data, dict):
        obj = cast(dict[str, Any], data)
        skip = skip or bool(_types(obj) & NOT_THE_SITE) or any(t.endswith("event") for t in _types(obj))
        if not skip and "@type" in obj:
            out.append(obj)
        for v in obj.values():
            if isinstance(v, (dict, list)):
                _contact_objects(v, out, skip)


def contact_of(jsonld: list[str], tels: list[str], mails: list[str]) -> dict[str, str]:
    """A page's phone, e-mail and opening hours: schema.org data first, then its first tel: and
    mailto: links."""
    out: dict[str, str] = {}
    objects: list[dict[str, Any]] = []
    for block in jsonld:
        try:
            _contact_objects(json.loads(block), objects)
        except ValueError:
            continue
    for o in objects:
        for key, value in (("phone", phone_number(o.get("telephone"))), ("email", email_address(o.get("email"))),
                           ("opening_hours", opening_hours(o))):
            if value and key not in out:
                out[key] = value
    phone = next((x for x in map(phone_number, tels) if x), None)
    email = next((x for x in map(email_address, mails) if x), None)
    if phone and "phone" not in out:
        out["phone"] = phone
    if email and "email" not in out:
        out["email"] = email
    return out


def _flatten(data: Any, out: list[dict[str, Any]]) -> None:
    """All typed objects in a JSON-LD block, including those inside @graph."""
    if isinstance(data, list):
        for d in cast(list[Any], data):
            _flatten(d, out)
    elif isinstance(data, dict):
        data = cast(dict[str, Any], data)
        if "@graph" in data:
            _flatten(data["@graph"], out)
        if "@type" in data:
            out.append(data)


def _types(obj: dict[str, Any]) -> set[str]:
    t: Any = obj.get("@type", [])
    return {x.lower() for x in (cast(list[Any], t) if isinstance(t, list) else [t]) if isinstance(x, str)}


def _clean(s: object) -> str:
    """JSON-LD text is often HTML, sometimes escaped twice."""
    if not isinstance(s, str):
        return ""
    s = htmllib.unescape(htmllib.unescape(s)).replace("\\n", " ").replace("\\t", " ")
    s = re.sub(r"<[^>]+>", " ", s)
    return " ".join(s.split())


def _first(v: Any) -> Any:
    if isinstance(v, list):
        items = cast(list[Any], v)
        return items[0] if items else items
    return v


def _jsonld_events(objects: list[dict[str, Any]], page_url: str) -> list[Event]:
    events: list[Event] = []
    for o in objects:
        types = _types(o)
        if not any(t.endswith("event") for t in types) or "eventseries" in types:
            continue
        name = _clean(o.get("name"))
        start = norm_iso(_first(o.get("startDate")))
        # the dates it actually happens on: some sites put the date the item was created in
        # startDate (visitvught.nl: 2022 for a run in December 2026) and the real ones in eventSchedule
        schedule = o.get("eventSchedule")
        items: list[Any] = cast(list[Any], schedule) if isinstance(schedule, list) else [schedule]
        sched = sorted(d for d in (norm_iso(_first(cast(dict[str, Any], x).get("startDate"))) for x in
                                   items if isinstance(x, dict)) if d)
        if sched and (not start or start[:10] < sched[0][:10]):
            start = sched[0]
        if not name or not start:
            continue
        ev = Event(name, start, norm_iso(_first(o.get("endDate"))),
                   normalize_url(_first(o.get("url")) or "", page_url) or None, _clean(o.get("description"))[:2000])
        loc = _first(o.get("location"))
        if isinstance(loc, str):
            ev.venue = _clean(loc)
        elif isinstance(loc, dict):
            loc = cast(dict[str, Any], loc)
            addr = loc.get("address")
            parts = [_clean(loc.get("name"))]
            if isinstance(addr, dict):
                addr = cast(dict[str, Any], addr)
                ev.locality = _clean(addr.get("addressLocality"))
                ev.postal_code = _clean(addr.get("postalCode"))
                ev.street = _clean(addr.get("streetAddress"))
                parts += [ev.street, ev.postal_code, ev.locality]
            elif isinstance(addr, str):
                parts.append(_clean(addr))
            ev.venue = ", ".join(x for x in dict.fromkeys(parts) if x)
            geo = loc.get("geo")
            if isinstance(geo, dict):
                geo = cast(dict[str, Any], geo)
                try:
                    ev.geo = (float(geo["latitude"]), float(geo["longitude"]))
                except (KeyError, TypeError, ValueError):
                    pass
        status = str(o.get("eventStatus", ""))
        if "Cancelled" in status:
            ev.status = "cancelled"
        elif "Postponed" in status:
            ev.status = "postponed"
        events.append(ev)
    return events


def _microdata_events(root: C.El, page_url: str, today: dt.date) -> list[Event]:
    events: list[Event] = []
    for e in root.iter():
        if "itemscope" not in e.attrs or not re.search(r"schema\.org/\w*Event$", e.attrs.get("itemtype", "")):
            continue
        props: dict[str, str] = {}
        for x in e.iter():
            prop = x.attrs.get("itemprop")
            if prop and prop not in props:
                props[prop] = (x.attrs.get("content") or x.attrs.get("datetime") or x.attrs.get("href")
                               or C.text_of(x))
        name = _clean(props.get("name"))
        start = norm_iso(props.get("startDate")) or first_date(props.get("startDate", ""), today, True)
        if name and start:
            events.append(Event(name, start, norm_iso(props.get("endDate")),
                                normalize_url(props.get("url", ""), page_url) or None,
                                _clean(props.get("description"))[:2000], _clean(props.get("location")),
                                source="microdata"))
    return events


# ---------------------------------------------------------------- agenda listings
def _listing_events(root: C.El, page_url: str, context: str, today: dt.date) -> list[Event]:
    """An agenda without structured data: a list of similar cards that each carry a date."""
    eventish = bool(EVENT_WORDS.search(context))
    newsish = bool(NEWS_WORDS.search(context))
    best: list[Event] = []
    for cards in C.find_cards(root):
        dated: list[tuple[C.Card, str]] = []
        for c in cards:
            start = norm_iso(c.datetime) or first_date(c.text, today, future=True)
            if start:
                dated.append((c, start))
        if len(dated) < 3 or len(dated) < 0.6 * len(cards):
            continue
        upcoming = sum(1 for _, d in dated if d[:10] >= today.isoformat())
        if not (eventish or (upcoming >= 0.6 * len(dated) and not newsish)):
            continue
        events: list[Event] = []
        for c, start in dated:
            desc = c.text.replace(c.title, "", 1).strip()
            events.append(Event(c.title, start, url=normalize_url(c.url, page_url) if c.url else None,
                                description=desc[:1000], source="listing"))
        if len(events) > len(best):
            best = events
    return best


def _looks_like_event_page(path: str, heading: str) -> bool:
    segs = [s for s in path.split("/") if s]
    # /agenda/kerstconcert/ is an event; /agenda/ itself is the overview
    return len(segs) >= 2 and bool(EVENT_WORDS.search("/" + "/".join(segs[:-1]) + "/"))


def _first_date_in(content: C.Content, today: dt.date, future: bool) -> str | None:
    if content.node is not None:
        for t in content.node.find_all("time"):
            d = norm_iso(t.attrs.get("datetime")) or first_date(C.text_of(t), today, future)
            if d:
                return d
    return first_date(content.text[:400], today, future)


# ---------------------------------------------------------------- news
def _news_date(objects: list[dict[str, Any]], meta: dict[str, str], root: C.El, content: C.Content,
               today: dt.date) -> tuple[str | None, bool]:
    """(publication date, looks like a news/blog article)."""
    for o in objects:
        if _types(o) & NEWS_TYPES:
            d = norm_iso(_first(o.get("datePublished"))) or norm_iso(_first(o.get("dateCreated")))
            if d:
                return d, True
    d = norm_iso(meta.get("article:published_time") or meta.get("og:article:published_time")
                 or meta.get("datepublished") or meta.get("dc.date") or meta.get("date"))
    if d:
        return d, meta.get("og:type", "article") == "article"
    node = content.node
    if node is None:
        return None, False
    # WordPress posts and hAtom entries are blog/news items
    marked = any(re.search(r"(^|\s)(type-post|hentry|h-entry|single-post|post-template)(\s|$)",
                           e.attrs.get("class", "")) for e in [node, *node.ancestors()] if e.tag != "#root")
    body = root.find("body")
    if body is not None and re.search(r"(^|\s)single-post(\s|$)", body.attrs.get("class", "")):
        marked = True
    date = None
    for t in node.find_all("time"):
        date = norm_iso(t.attrs.get("datetime")) or first_date(C.text_of(t), today)
        if date:
            break
    if not date:
        for e in node.iter():
            if e is not node and (DATE_CLASS.search(e.classes) or e.attrs.get("itemprop") == "datePublished") \
                    and not C.is_junk(e):
                date = first_date(C.text_of(e)[:80], today)
                if date:
                    break
    if not date:
        date = first_date(content.text[:300], today)
    if date and date[:10] > (today + dt.timedelta(days=1)).isoformat():
        date = None  # a future date is not a publication date
    return date, bool(date) and (marked or bool(NEWS_WORDS.search(urlsplit(_canon(root) or "").path or "")))


def _canon(root: C.El) -> str | None:
    for e in root.iter():
        if e.tag == "link" and "canonical" in e.attrs.get("rel", ""):
            return e.attrs.get("href")
    return None
