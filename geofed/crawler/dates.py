"""Find and normalise dates in Dutch and English web pages.

Dates come back as sortable ISO strings: "2026-12-11" or "2026-12-11T16:00" (local
time as written on the page; time zones are dropped, which is fine for a local index).
"""
from __future__ import annotations

import datetime as dt
import re
from email.utils import parsedate_to_datetime

MONTHS = {
    "jan": 1, "januari": 1, "january": 1, "feb": 2, "febr": 2, "februari": 2, "february": 2,
    "mrt": 3, "maart": 3, "mar": 3, "march": 3, "apr": 4, "april": 4, "mei": 5, "may": 5,
    "jun": 6, "juni": 6, "june": 6, "jul": 7, "juli": 7, "july": 7, "aug": 8, "augustus": 8,
    "august": 8, "sep": 9, "sept": 9, "september": 9, "okt": 10, "oktober": 10, "oct": 10,
    "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}
_MON = "|".join(sorted(MONTHS, key=len, reverse=True))
_TIME = r"(?:[^\d\n]{0,14}?\b([01]?\d|2[0-3])[:.]([0-5]\d)\b)?"
_DAY_MONTH = re.compile(rf"\b(\d{{1,2}})(?:e|ste|de|st|nd|rd|th)?\s+({_MON})\.?(?:\s+(\d{{4}}))?{_TIME}", re.I)
_MONTH_DAY = re.compile(rf"\b({_MON})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?(?:\s+(\d{{4}}))?{_TIME}", re.I)
_NUMERIC = re.compile(rf"\b(\d{{1,2}})[-/.](\d{{1,2}})[-/.](\d{{4}})\b{_TIME}")
_ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2}))?")


def _fmt(d: dt.date, hh: str | None = None, mm: str | None = None) -> str:
    return f"{d.isoformat()}T{int(hh):02d}:{int(mm):02d}" if hh is not None and mm is not None else d.isoformat()


def _resolve_year(day: int, month: int, year: str | None, today: dt.date, future: bool) -> dt.date | None:
    """A date without a year: events are probably upcoming, news is probably recent."""
    try:
        if year:
            return dt.date(int(year), month, day)
        d = dt.date(today.year, month, day)
    except ValueError:
        return None
    if future and d < today - dt.timedelta(days=7):
        d = d.replace(year=d.year + 1)
    elif not future and d > today + dt.timedelta(days=1):
        d = d.replace(year=d.year - 1)
    return d


def find_dates(text: str, today: dt.date | None = None, future: bool = False) -> list[tuple[int, str]]:
    """All dates in text as (position, iso), in order of appearance."""
    today = today or dt.date.today()
    found: list[tuple[int, int, str]] = []  # (start, end, iso)
    for m in _ISO.finditer(text):
        try:
            found.append((m.start(), m.end(), _fmt(dt.date(int(m[1]), int(m[2]), int(m[3])), m[4], m[5])))
        except ValueError:
            pass
    for m in _NUMERIC.finditer(text):  # dd-mm-yyyy, the Dutch convention
        d = _resolve_year(int(m[1]), int(m[2]), m[3], today, future)
        if d:
            found.append((m.start(), m.end(), _fmt(d, m[4], m[5])))
    for m in _DAY_MONTH.finditer(text):
        d = _resolve_year(int(m[1]), MONTHS[m[2].lower()], m[3], today, future)
        if d:
            found.append((m.start(), m.end(), _fmt(d, m[4], m[5])))
    for m in _MONTH_DAY.finditer(text):
        d = _resolve_year(int(m[2]), MONTHS[m[1].lower()], m[3], today, future)
        if d:
            found.append((m.start(), m.end(), _fmt(d, m[4], m[5])))
    # earliest first; of overlapping matches keep the longest (it carries the year/time)
    found.sort(key=lambda f: (f[0], -(f[1] - f[0])))
    out: list[tuple[int, str]] = []
    last_end = -1
    for a, b, iso in found:
        if a >= last_end:
            out.append((a, iso))
            last_end = b
    return out


def first_date(text: str, today: dt.date | None = None, future: bool = False) -> str | None:
    found = find_dates(text, today, future)
    return found[0][1] if found else None


def norm_iso(value: object) -> str | None:
    """Normalise a machine-readable date (ISO 8601, RFC 822 from RSS) to our ISO form."""
    if not value or not isinstance(value, str):
        return None
    v = value.strip()
    m = _ISO.match(v)
    if m:
        try:
            return _fmt(dt.date(int(m[1]), int(m[2]), int(m[3])), m[4], m[5])
        except ValueError:
            return None
    try:
        d = parsedate_to_datetime(v)  # "Fri, 04 Dec 2026 10:00:00 +0100"
        return _fmt(d.date(), str(d.hour), str(d.minute))
    except (TypeError, ValueError, IndexError):
        return None


def to_date(iso: str | None) -> dt.date | None:
    try:
        return dt.date.fromisoformat(iso[:10]) if iso else None
    except ValueError:
        return None
