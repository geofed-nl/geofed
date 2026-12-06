"""Per-node index: inverted index with BM25 plus a coarse spatial grid.

Scoring uses BM25 with *caller-supplied* corpus statistics, so a federation
coordinator can gather global document frequencies first (phase 1) and every
node then scores with the same numbers (phase 2). Without that, scores from a
small node and a big node are not comparable.
"""
from __future__ import annotations

import bisect
import datetime as dt
import heapq
import json
import math
import os
import re
import threading
from contextlib import AbstractContextManager, contextmanager
import unicodedata
from collections import Counter, OrderedDict, defaultdict
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Protocol, TextIO, TypedDict, Unpack, overload

import snowballstemmer  # pyright: ignore[reportMissingTypeStubs]  # no stubs; typed via _Stemmer below

from .geo import BBox, haversine_km

if TYPE_CHECKING:
    from .index_sqlite import SqliteIndex

_TOKEN = re.compile(r"\w+", re.UNICODE)
STOPWORDS = frozenset(
    "a an and are as at be by for from has in is it its of on or that the to was "
    "were with de het een en van der die das und le la les et".split())

K1, B = 1.2, 0.75
FRESH_BOOST, FRESH_HALF_LIFE_DAYS = 0.6, 14.0  # recent news / soon events: up to 1.6x
PAST_EVENT_FACTOR = 0.5


def _day(iso: Any) -> dt.date | None:
    try:
        return dt.date.fromisoformat(iso[:10]) if iso else None
    except (TypeError, ValueError):
        return None


def freshness(data: dict[str, Any], today: dt.date) -> float:
    """Ranking factor from a document's date: fresh news and upcoming events first."""
    kind = data.get("kind")
    if kind == "news":
        d = _day(data.get("date"))
        if d:
            return 1 + FRESH_BOOST * 0.5 ** (max((today - d).days, 0) / FRESH_HALF_LIFE_DAYS)
    elif kind == "event":
        start, end = _day(data.get("date")), _day(data.get("ends")) or _day(data.get("date"))
        if end and end < today:
            return PAST_EVENT_FACTOR
        if start:
            return 1 + FRESH_BOOST * 0.5 ** (max((start - today).days, 0) / FRESH_HALF_LIFE_DAYS)
    return 1.0


# ---- top-k pruning ----------------------------------------------------
# A search for a common word should not score every document that has it. Every posting
# gets a key that bounds what the word can add to a document's score, and documents are
# filed by how much freshness can raise their score (a bucket). A search walks each word's
# postings per bucket from the highest key down, and stops as soon as no document it has
# not seen can still beat the k-th best (see pruned_rank). The hits and scores stay those
# of scoring every candidate.

PRUNE_MIN = 2000    # fewer postings than this: scoring them all is cheaper than pruning


def impact(tf: int, length: int, ref: float) -> float:
    """BM25's term part, f·(k1+1)/(f+norm), with ref as the average document length. With the
    real average length A it is at most impact · max(1, A/ref): a longer average only shrinks
    norm, at most by ref/A. So a key computed when a document is indexed (ref: the average
    length then) holds whatever statistics a search brings, and is tight when they are alike."""
    return tf * (K1 + 1) / (tf + K1 * (1 - B + B * length / ref))


def bucket_of(data: dict[str, Any]) -> str:
    """Which freshness bucket a document is in: "p" (never above 1), "nYYYY-MM" (news of
    that month) or "eYYYY-MM" (events starting that month)."""
    kind = data.get("kind")
    if kind in ("news", "event"):
        d = _day(data.get("date"))
        if d:
            return f"{kind[0]}{d.year:04d}-{d.month:02d}"
    return "p"


def bucket_bound(bucket: str, today: dt.date) -> float:
    """The highest freshness() of any document in the bucket, on this day. News is freshest
    on the month's last day, an event on its first (events that ended score less, not more)."""
    if bucket == "p":
        return 1.0
    y, m = int(bucket[1:5]), int(bucket[6:8])
    first = dt.date(y, m, 1)
    if bucket[0] == "n":
        last = dt.date(y + (m == 12), m % 12 + 1, 1) - dt.timedelta(days=1)
        days = max((today - last).days, 0)
    else:
        days = max((first - today).days, 0)
    return 1 + FRESH_BOOST * 0.5 ** (days / FRESH_HALF_LIFE_DAYS)


class Stream[I]:
    """One word's postings in one bucket, highest key first (for pruned_rank). Hands them
    out in growing batches; skip: ids whose stored key may be stale (the caller scores them
    anyway)."""
    FIRST, MOST = 64, 4096
    scale: float  # set by pruned_rank

    def __init__(self, keys: list[float], ids: list[I], ref: float, skip: frozenset[I] = frozenset()):
        self.keys, self.ids, self.ref, self.skip = keys, ids, ref, skip  # ref: the keys' average length
        self.pos, self.batch = 0, self.FIRST

    def _fill(self, n: int) -> None:
        """Have at least n keys loaded, if there are that many (all are, here)."""

    def peek(self) -> float:
        """The highest key not handed out yet (0 when there is none)."""
        self._fill(self.pos + 1)
        return self.keys[self.pos] if self.pos < len(self.keys) else 0.0

    def take(self) -> list[I]:
        self._fill(self.pos + self.batch)
        out = self.ids[self.pos:self.pos + self.batch]
        self.pos += self.batch
        self.batch = min(self.batch * 2, self.MOST)
        return [i for i in out if i not in self.skip] if self.skip else out


GRID_DEG = 0.01  # spatial grid cell size in degrees: about 1.1 x 0.7 km here


# ---- spelling variants: which words are close, and how close ------------
# A word is a spelling variant of a query word when it starts with the same letter and is
# within maxd edits of it (optimal string alignment: a letter put in, left out or changed,
# or two neighbouring letters swapped, "advnet" → "advent"), or sounds the same in Dutch
# (sound_key: "wijk"/"weik", "kerstmarkd"/"kerstmarkt", "Vugt"/"Vught"). Which of the
# variants are the likely ones is edit_cost's: Dutch confusions and neighbouring keys cost less.

def _within_edits(a: str, b: str, maxd: int) -> bool:
    """The optimal string alignment distance between a and b (Levenshtein, plus a swap of two
    neighbouring letters as one edit) is at most maxd (with early exit)."""
    if abs(len(a) - len(b)) > maxd:
        return False
    before = prev = list(range(len(b) + 1))  # before: read from the second row on
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            d = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb))
            if i > 1 and j > 1 and ca != cb and ca == b[j - 2] and a[i - 2] == cb:
                d = min(d, before[j - 2] + 1)
            cur.append(d)
        if min(cur) > maxd:  # a later row is at least this, or the row before it plus one
            return False
        before, prev = prev, cur
    return prev[-1] <= maxd


_SOUNDS = [("sch", "s"), ("ch", "g"), ("ij", "ei"), ("y", "ei"), ("ou", "au"), ("z", "s"), ("v", "f")]
SOUND = "~"  # sound keys are filed with this in front: no indexed word starts with it


def sound_key(w: str) -> str:
    """How a Dutch word sounds, roughly: words that are spelled differently but sound the same
    get the same key (ij/ei/y, au/ou, g/ch, sch/s, s/z, f/v, d/t/dt at the end, aa/a and
    other doubled letters)."""
    for a, b in _SOUNDS:
        w = w.replace(a, b)
    w = re.sub(r"(dt|d)$", "t", w)
    return re.sub(r"(.)\1+", r"\1", w)


def _deletes(w: str) -> list[str]:
    """w with one letter left out, never the first (fuzzy variants keep their first letter)."""
    return [w[:i] + w[i + 1:] for i in range(1, len(w))]


def filing_keys(w: str) -> list[str]:
    """The keys a word is filed under for spelling variants: its deletions and its sound."""
    return _deletes(w) + [SOUND + sound_key(w)]


CHEAP = 0.5      # a Dutch confusion, or a doubled letter put in or left out
NEIGHBOUR = 0.75  # a letter changed into one next to it on the keyboard
_CONFUSE = [("ij", "ei"), ("ij", "y"), ("ei", "y"), ("au", "ou"), ("ch", "g"), ("sch", "s"), ("s", "z"), ("f", "v")]
_CONFUSE.extend([(b, a) for a, b in _CONFUSE])
_AT_END = [("dt", "t"), ("dt", "d"), ("d", "t")]
_AT_END.extend([(b, a) for a, b in _AT_END])
_ROWS = ["qwertyuiop", "asdfghjkl", "zxcvbnm"]
_NEAR = {(a, b) for r in _ROWS for a, b in zip(r, r[1:])}
_NEAR.update({(u[i], d[i]) for u, d in zip(_ROWS, _ROWS[1:]) for i in range(len(d))})
_NEAR.update({(b, a) for a, b in _NEAR})


def edit_cost(a: str, b: str) -> float:
    """How far apart two words are as typing or spelling mistakes go: optimal string alignment
    where a Dutch confusion (ij/ei/y, au/ou, g/ch, sch/s, s/z, f/v, d/t/dt at the end) or a
    doubled letter costs CHEAP, a key next to the right one NEIGHBOUR, anything else 1."""
    la, lb = len(a), len(b)
    D = [[0.0] * (lb + 1) for _ in range(la + 1)]
    for i in range(1, la + 1):
        D[i][0] = D[i - 1][0] + (CHEAP if i > 1 and a[i - 1] == a[i - 2] else 1)
    for j in range(1, lb + 1):
        D[0][j] = D[0][j - 1] + (CHEAP if j > 1 and b[j - 1] == b[j - 2] else 1)
    for i in range(1, la + 1):
        for j in range(1, lb + 1):
            ca, cb = a[i - 1], b[j - 1]
            twin_a = (i > 1 and a[i - 2] == ca) or (i < la and a[i] == ca)
            twin_b = (j > 1 and b[j - 2] == cb) or (j < lb and b[j] == cb)
            d = min(D[i - 1][j] + (CHEAP if twin_a else 1), D[i][j - 1] + (CHEAP if twin_b else 1),
                    D[i - 1][j - 1] + (0 if ca == cb else NEIGHBOUR if (ca, cb) in _NEAR else 1))
            if i > 1 and j > 1 and ca != cb and ca == b[j - 2] and a[i - 2] == cb:
                d = min(d, D[i - 2][j - 2] + 1)
            for x, y in _CONFUSE + (_AT_END if i == la and j == lb else []):
                if a.endswith(x, 0, i) and b.endswith(y, 0, j):
                    d = min(d, D[i - len(x)][j - len(y)] + CHEAP)
            D[i][j] = d
    return D[la][lb]


SPELL_COST = 2.0  # one edit more weighs as much as a variant e² ≈ 7 times more common


def spelling_score(word: str, variant: str, df: int, bonus: float = 0.0) -> float:
    """How likely variant is what was meant by word (noisy channel): how common it is, times
    how likely this mistake is (the cost of the edit), on a log scale; bonus: a known name."""
    return math.log1p(df) - SPELL_COST * edit_cost(word, variant) + bonus


def near_keys(t: str, maxd: int, alphabet: Iterable[str]) -> set[str]:
    """The keys to look up for words within maxd (1 or 2) edits of t: a word is a candidate if
    it is one of these keys or filed under one (see _Vocabulary). For one edit: t and its
    deletions; for two, the query side first makes one edit of its own. And its sound key."""
    starts = {t}
    if maxd >= 2:
        for i in range(1, len(t) + 1):
            head, tail = t[:i], t[i:]
            for c in alphabet:
                starts.add(head + c + tail)                # a letter put in
                if tail and c != tail[0]:
                    starts.add(head + c + tail[1:])        # a letter changed
            if tail:
                starts.add(head + tail[1:])                # a letter left out
            if len(tail) > 1 and tail[0] != tail[1]:
                starts.add(head + tail[1] + tail[0] + tail[2:])  # two letters swapped
    keys = set(starts)
    for s in starts:
        keys.update(_deletes(s))
    keys.add(SOUND + sound_key(t))
    return keys


def close_to(t: str, cands: Iterable[str], maxd: int) -> set[str]:
    """The candidates really within maxd edits of t or sounding the same, with its first letter."""
    key = sound_key(t)
    return {w for w in cands if w != t and w and w[0] == t[0] and (_within_edits(t, w, maxd) or sound_key(w) == key)}


def compound_range(prefix: str) -> tuple[str, str]:
    """Bounds of all words starting with prefix, in sorted order."""
    return prefix, prefix + "\U0010ffff"


class _Vocabulary:
    """The indexed words, arranged so query expansion never walks all of them.

    * fuzzy: every word is filed under each of its one-letter deletions (SymSpell). Two
      words one edit apart share a key, so distance 1 is a few lookups; for distance 2
      the query side first makes one edit of its own. And under its sound key (sound_key).
    * compound: a sorted list of the words and one of the words reversed, for prefix and
      suffix ranges with bisect. Words added since the last sort wait in a small set and
      are merged in by settle(), on the write path; words gone are skipped until then.
    """

    def __init__(self) -> None:
        self.words: set[str] = set()
        self.by_delete: dict[str, str | set[str]] = {}
        self.alphabet: set[str] = set()
        self.sorted: list[str] = []
        self.backwards: list[str] = []
        self.fresh: set[str] = set()
        self.gone = 0

    def add(self, w: str) -> None:
        self.words.add(w)
        self.alphabet.update(w)
        for k in filing_keys(w):
            v = self.by_delete.get(k)
            if v is None:
                self.by_delete[k] = w
            elif isinstance(v, str):
                if v != w:
                    self.by_delete[k] = {v, w}
            else:
                v.add(w)
        self.fresh.add(w)

    def remove(self, w: str) -> None:
        self.words.discard(w)
        for k in filing_keys(w):
            v = self.by_delete.get(k)
            if v == w:
                del self.by_delete[k]
            elif isinstance(v, set):
                v.discard(w)
                if len(v) == 1:
                    self.by_delete[k] = next(iter(v))
        if w in self.fresh:
            self.fresh.discard(w)
        else:
            self.gone += 1

    def settle(self, force: bool = False) -> None:
        """Merge the waiting words into the sorted lists once there are enough of them."""
        if force or len(self.fresh) + self.gone > max(256, len(self.sorted) // 20):
            self.sorted = sorted(self.words)
            self.backwards = sorted(w[::-1] for w in self.words)
            self.fresh.clear()
            self.gone = 0

    def _filed(self, k: str) -> Iterable[str]:
        v = self.by_delete.get(k)
        return () if v is None else (v,) if isinstance(v, str) else v

    def near(self, t: str, maxd: int) -> set[str]:
        """Words within maxd (1 or 2) edits of t that start with t's first letter."""
        cands: set[str] = set()
        for k in near_keys(t, maxd, self.alphabet):
            if k in self.words:
                cands.add(k)
            cands.update(self._filed(k))
        return close_to(t, cands, maxd)

    def _range(self, words: list[str], prefix: str) -> list[str]:
        a, b = compound_range(prefix)
        lo = bisect.bisect_left(words, a)
        hi = bisect.bisect_left(words, b)
        return words[lo:hi]

    def longer(self, t: str, extra: int) -> set[str]:
        """Words at least `extra` letters longer that start or end with t."""
        found = set(self._range(self.sorted, t))
        found.update(w[::-1] for w in self._range(self.backwards, t[::-1]))
        found.update(w for w in self.fresh if w.startswith(t) or w.endswith(t))
        return {w for w in found if len(w) >= len(t) + extra and w in self.words}


def _count_down[K](c: Counter[K], k: K) -> None:
    c[k] -= 1
    if not c[k]:
        del c[k]


class _Extent:
    """The bounding box of one owner's located documents, kept up to date as they come and go.

    Four heaps (lowest and highest latitude and longitude) with a count of the positions still
    there: a removed position is dropped from a heap only once it reaches the top. Reading the
    box costs a few heap pops at most, never a walk over all documents."""

    def __init__(self) -> None:
        self.live: Counter[tuple[float, float]] = Counter()
        self.lats: Counter[float] = Counter()
        self.lons: Counter[float] = Counter()
        self.heaps: tuple[list[float], list[float], list[float], list[float]] = ([], [], [], [])  # min lat, -max lat, min lon, -max lon
        self._mu = threading.Lock()  # readers share the index's read lock; this guards the pops

    def add(self, lat: float, lon: float) -> None:
        self.live[lat, lon] += 1
        self.lats[lat] += 1
        self.lons[lon] += 1
        for h, v in zip(self.heaps, (lat, -lat, lon, -lon)):
            heapq.heappush(h, v)

    def remove(self, lat: float, lon: float) -> None:
        _count_down(self.live, (lat, lon))
        _count_down(self.lats, lat)
        _count_down(self.lons, lon)
        if sum(map(len, self.heaps)) > 8 * len(self.live) + 256:  # mostly removed: start afresh
            self.heaps = ([], [], [], [])
            for (la, lo), n in self.live.items():
                for _ in range(n):
                    for h, v in zip(self.heaps, (la, -la, lo, -lo)):
                        h.append(v)
            for h in self.heaps:
                heapq.heapify(h)

    def box(self) -> BBox | None:
        if not self.live:
            return None
        with self._mu:
            out: list[float] = []
            for h, c, sign in zip(self.heaps, (self.lats, self.lats, self.lons, self.lons), (1, -1, 1, -1)):
                while h[0] * sign not in c:
                    heapq.heappop(h)
                out.append(h[0] * sign)
        min_lat, max_lat, min_lon, max_lon = out
        return BBox(min_lon, min_lat, max_lon, max_lat)


COMPOUND_EXTRA = 3  # a compound is at least this many letters longer than the word in it


def pick_variants(terms: Iterable[str], longer: Callable[[str], set[str]], near: Callable[[str, int], set[str]],
                  df: Callable[[str], int], per_kind: int) -> dict[str, dict[str, str]]:
    """variants() for any backend: longer(t) gives compounds, near(t, maxd) spelling variants,
    df(w) a word's document frequency."""
    out: dict[str, dict[str, str]] = {}
    for t in set(terms):
        if len(t) < 4 or t.isdigit():
            continue
        maxd = 2 if len(t) >= 8 else 1
        compound = longer(t)
        fuzzy = near(t, maxd) - compound
        found: dict[str, str] = {}
        # spelling variants: the likely ones first (spelling_score); compounds: the common ones
        ranked = sorted(((spelling_score(t, w, df(w)), df(w), w) for w in fuzzy), reverse=True)
        found.update({w: "fuzzy" for _, n, w in ranked[:per_kind] if n})
        ranked = sorted(((df(w), w) for w in compound), reverse=True)
        found.update({w: "compound" for n, w in ranked[:per_kind] if n})
        if found:
            out[t] = found
    return out


# ---- word forms: stems and the parts of compounds ------------------------
# Besides its words, a document is indexed under two kinds of extra terms, which do not count
# in its length and are never offered as spelling variants (derived()):
#   =stem   the stem of a word whose stem is not the word itself (markten → =markt)
#   +part   the stem of each part of a compound (kerstmarkten → +kerst, +markt)
# A query word then also matches its stem as a word and as =stem (markt finds markten, and
# markten finds markt), and +stem (markt is found inside kerstmarkt). See the node's
# word_forms for the query side.
STEM, PART = "=", "+"
SPLIT_MIN_DF = 2   # a part of a compound is a word in at least this many documents
PART_MIN = 4       # and at least this long
LINKS = ("", "s", "en", "e")  # what Dutch puts between the parts: advent-s-zondag, boek-en-kast


class _Stemmer(Protocol):
    def stemWord(self, word: str) -> str: ...


_porter: _Stemmer = snowballstemmer.stemmer("dutch_porter")  # pyright: ignore[reportUnknownMemberType]  # untyped lang parameter


def derived(term: str) -> bool:
    """A stem or compound part (STEM, PART), not a word."""
    return term[:1] in (STEM, PART)


@lru_cache(maxsize=100_000)
def stem(w: str) -> str:
    """The Dutch stem of a word: the Snowball (Porter) stemmer until it changes no more, then a
    final z, v or doubled letter as Dutch spells the word on its own (huizen → huis, brieven →
    brief, zwemmen → zwem). fiets and fietsen, huis and huizen get the same stem."""
    if not w.isalpha():
        return w
    for _ in range(4):
        n = _porter.stemWord(w)
        if n == w:
            break
        w = n
    w = re.sub(r"z$", "s", re.sub(r"v$", "f", w))
    return re.sub(r"([^aeiou])\1$", r"\1", w)


def split_candidates(w: str) -> set[str]:
    """Every string split_compound may ask about: the parts of w long enough to be one."""
    if len(w) < 2 * PART_MIN or not w.isalpha():
        return set()
    return {w[i:j] for i in range(len(w)) for j in range(i + PART_MIN, len(w) + 1) if (i, j) != (0, len(w))}


def split_compound(w: str, known: Callable[[str], bool], parts: int = 3) -> list[str] | None:
    """w as known words, with LINKS between them (kerstmarkt → kerst, markt; adventszondag →
    advent, zondag), into at most `parts` parts; the longest first part first. None: no split."""
    if len(w) < 2 * PART_MIN or not w.isalpha():
        return None
    for i in range(len(w) - PART_MIN, PART_MIN - 1, -1):
        head = w[:i]
        if not known(head):
            continue
        for link in LINKS:
            if not w.startswith(link, i):
                continue
            rest = w[i + len(link):]
            if len(rest) < PART_MIN:
                continue
            if known(rest):
                return [head, rest]
            if parts > 2 and (more := split_compound(rest, known, parts - 1)):
                return [head, *more]
    return None


def index_terms(token_lists: list[list[str]], df: Callable[[set[str]], dict[str, int]]) -> list[Counter[str]]:
    """What each of a batch of documents (their words) is indexed under: its words and their
    stems and compound parts. df(words): their document frequency in the index; a part is
    known if it is in SPLIT_MIN_DF documents, counting those of the batch."""
    batch: Counter[str] = Counter()
    for toks in token_lists:
        batch.update(set(toks))
    long = [w for w in batch if len(w) >= 2 * PART_MIN and w.isalpha()]
    # what split_compound asks, in two rounds instead of every part of every word: how each word
    # starts and ends, then (where its start is a word) how the rest after it starts
    ends = {x for w in long for i in range(PART_MIN, len(w) - PART_MIN + 1) for x in (w[:i], w[i:])}
    seen: dict[str, int] = df(ends) if ends else {}

    def known(x: str) -> bool:
        return seen.get(x, 0) + batch.get(x, 0) >= SPLIT_MIN_DF

    mids = {r[:j] for w in long for i in range(PART_MIN, len(w) - PART_MIN + 1) if known(w[:i])
            for r in (w[i:], w[i + 1:], w[i + 2:]) if len(r) >= 2 * PART_MIN
            for j in range(PART_MIN, len(r) - PART_MIN + 1)} - ends
    seen.update(df(mids) if mids else {})
    extra: dict[str, list[str]] = {}
    out: list[Counter[str]] = []
    for toks in token_lists:
        tf = Counter(toks)
        for w, n in list(tf.items()):
            if w not in extra:
                s = stem(w)
                extra[w] = ([STEM + s] if s != w else []) + [PART + stem(p) for p in split_compound(w, known) or ()]
            for x in extra[w]:
                tf[x] += n
        out.append(tf)
    return out


def doc_tokens(doc: dict[str, Any]) -> list[str]:
    """The words a document is indexed under: the title counts twice."""
    text = " ".join(str(doc.get(k) or "") for k in ("title", "title", "body"))
    text += " " + " ".join(doc.get("tags") or [])
    return tokenize(text)


def tokenize(text: str) -> list[str]:
    text = unicodedata.normalize("NFKD", text.lower())
    text = "".join(c for c in text if not unicodedata.combining(c))
    return [t for t in _TOKEN.findall(text) if len(t) > 1 and t not in STOPWORDS]


@dataclass
class Stats:
    n_docs: int = 0
    total_len: int = 0
    df: dict[str, int] = field(default_factory=dict[str, int])

    def merge(self, o: "Stats") -> None:
        self.n_docs += o.n_docs
        self.total_len += o.total_len
        for t, c in o.df.items():
            self.df[t] = self.df.get(t, 0) + c

    @property
    def avgdl(self) -> float:
        return self.total_len / self.n_docs if self.n_docs else 1.0

    def idf(self, t: str) -> float:
        """BM25's idf of a term (always above 0)."""
        df = self.df.get(t, 0)
        return math.log(1 + (self.n_docs - df + 0.5) / (df + 0.5))

    def to_dict(self) -> dict[str, Any]:
        return {"n_docs": self.n_docs, "total_len": self.total_len, "df": self.df}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Stats":
        return cls(d["n_docs"], d["total_len"], dict(d["df"]))


@dataclass
class Doc:
    id: str
    owner: str
    data: dict[str, Any]
    length: int
    tf: dict[str, int]  # a Counter, or (SqliteIndex) a dict of only the query's words
    lat: float | None
    lon: float | None
    bucket: str = "p"  # see bucket_of

    @property
    def has_location(self) -> bool:
        return self.lat is not None and self.lon is not None


Group = list[tuple[str, float]]  # a query word's weighted alternatives
Ranked = tuple[float, float | None, Doc, float]  # rank(): (score, distance, doc, factor)


def grid_cell(lat: float, lon: float) -> tuple[int, int]:
    return (math.floor(lat / GRID_DEG), math.floor(lon / GRID_DEG))


class RWLock:
    """Many readers at once, or one writer. A waiting writer goes first: new readers wait for it,
    so a stream of searches cannot starve a crawl's writes. Not reentrant."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._readers = 0
        self._writer = False
        self._waiting = 0

    @contextmanager
    def read(self) -> Generator[None]:
        with self._cond:
            while self._writer or self._waiting:
                self._cond.wait()
            self._readers += 1
        try:
            yield
        finally:
            with self._cond:
                self._readers -= 1
                if not self._readers:
                    self._cond.notify_all()

    @contextmanager
    def write(self) -> Generator[None]:
        with self._cond:
            self._waiting += 1
            while self._writer or self._readers:
                self._cond.wait()
            self._waiting -= 1
            self._writer = True
        try:
            yield
        finally:
            with self._cond:
                self._writer = False
                self._cond.notify_all()


class _Impact:
    """One word's postings per bucket, highest impact() first, as the index was when built;
    dirty: documents changed since (scored apart, their entries here skipped)."""

    def __init__(self, lists: dict[str, tuple[list[float], list[str]]], ref: float):
        self.lists, self.ref = lists, ref
        self.dirty: set[str] = set()
        self.size = sum(len(ids) for _, ids in lists.values())

    @classmethod
    def build(cls, t: str, ix: "LocalIndex") -> "_Impact":
        n = sum(ix.n_docs.values())
        ref = sum(ix.total_len.values()) / n if n else 1.0  # this index's average length
        ref = ref or 1.0
        rows: dict[str, list[tuple[float, str]]] = defaultdict(list)
        for i in ix.postings.get(t, ()):
            d = ix.docs[i]
            rows[d.bucket].append((impact(d.tf[t], d.length, ref), i))
        lists: dict[str, tuple[list[float], list[str]]] = {}
        for b, r in rows.items():
            r.sort(reverse=True)
            lists[b] = ([x[0] for x in r], [x[1] for x in r])
        return cls(lists, ref)


class _Dated:
    """The documents of one kind in date order (for dated_rank), as the index was when built,
    and those with an end date; dirty: documents changed since (considered apart)."""

    def __init__(self, ix: "LocalIndex", kind: str):
        rows = sorted((d.data["date"], i) for i, d in ix.docs.items()
                      if d.data.get("kind", "page") == kind and d.data.get("date"))
        self.dates: list[str] = [r[0] for r in rows]
        self.ids: list[str] = [r[1] for r in rows]
        self.ending: list[tuple[str, str, str]] = [(ix.docs[i].data["ends"], date, i) for date, i in rows if ix.docs[i].data.get("ends")]
        self.dirty: set[str] = set()


class LocalIndex:
    """In-memory index with an append-only JSONL log for durability. Safe to use from several
    threads: searches run side by side (a read lock), a change waits for them (the write lock).
    The node calls it from worker threads, so a long search never stops the event loop."""

    def __init__(self, data_dir: str | None = None):
        self.docs: dict[str, Doc] = {}
        self.postings: dict[str, set[str]] = defaultdict(set)
        self.grid: dict[tuple[int, int], set[str]] = defaultdict(set)  # only cells with documents
        self.unlocated: set[str] = set()  # documents about the owner's whole area
        self.n_docs: Counter[str] = Counter()     # per owner, kept up to date by _put and _delete,
        self.total_len: Counter[str] = Counter()  # so statistics never walk all documents
        self.vocab = _Vocabulary()                # for query expansion
        self.extents: dict[str, _Extent] = defaultdict(_Extent)  # per owner, for gossip
        self.prune = True  # top-k pruning (pruned_rank); off: score every candidate
        self.version = 0  # goes up with every write (see _changed)
        self.on_change: Callable[[int], object] | None = None  # called with the new version after a write, in the writer's thread
        self._impact: OrderedDict[str, _Impact] = OrderedDict()  # common words' postings by key
        self._impact_lock = threading.Lock()  # searches side by side build them
        self._dated: dict[str, _Dated] = {}  # per kind its documents by date (news, events)
        self._lock = RWLock()
        self._log: TextIO | None = None
        if data_dir:
            os.makedirs(data_dir, exist_ok=True)
            path = os.path.join(data_dir, "docs.jsonl")
            db = os.path.join(data_dir, "index.sqlite")
            if not os.path.exists(path) and os.path.exists(db):  # coming from SQLite: take it over once
                self._import_sqlite(data_dir, path)
            if os.path.exists(path):
                self.replay(path)
                self._compact(path)
            self.vocab.settle(force=True)
            self._log = open(path, "a", encoding="utf-8")

    # ---- persistence -------------------------------------------------
    def _import_sqlite(self, data_dir: str, path: str) -> None:
        from .index_sqlite import SqliteIndex
        old = SqliteIndex(data_dir)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            for d in old.docs.values():
                f.write(json.dumps({"op": "put", "owner": d.owner, "doc": d.data}) + "\n")
        old.close()
        os.replace(path + ".tmp", path)
        for ext in ("", "-wal", "-shm"):
            if os.path.exists(old.path + ext):
                os.replace(old.path + ext, old.path + ext + ".imported")

    def replay(self, path: str) -> None:
        """The log's documents as they are now, indexed as one batch (so compounds are split
        with every word known)."""
        docs: dict[str, tuple[dict[str, Any], str]] = {}
        with open(path, encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                rec = json.loads(line)
                if rec["op"] == "put":
                    docs.pop(rec["doc"]["id"], None)  # in the order of its last put
                    docs[rec["doc"]["id"]] = (rec["doc"], rec["owner"])
                elif rec["op"] == "del":
                    docs.pop(rec["id"], None)
        self._put_batch(list(docs.values()))

    def _compact(self, path: str) -> None:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            for d in self.docs.values():
                f.write(json.dumps({"op": "put", "owner": d.owner, "doc": d.data}) + "\n")
        os.replace(tmp, path)

    def close(self) -> None:
        """Close the append log (docs.jsonl); later changes are kept in memory only."""
        if self._log:
            self._log.close()
            self._log = None

    def _append(self, rec: dict[str, Any]) -> None:
        if self._log:
            self._log.write(json.dumps(rec) + "\n")
            self._log.flush()

    # ---- mutation ----------------------------------------------------
    def reading(self) -> AbstractContextManager[None]:
        """For code outside the index that walks over self.docs: hold this while doing so."""
        return self._lock.read()

    def put(self, doc: dict[str, Any], owner: str) -> None:
        self.put_many([doc], owner)

    def put_many(self, docs: list[dict[str, Any]], owner: str) -> None:
        with self._lock.write():
            self._put_batch([(doc, owner) for doc in docs])
            for doc in docs:
                self._append({"op": "put", "owner": owner, "doc": doc})
            self.vocab.settle()
            if docs:
                self._changed()

    def delete(self, doc_id: str) -> bool:
        with self._lock.write():
            ok = self._delete(doc_id)
            self.vocab.settle()
            if ok:
                self._append({"op": "del", "id": doc_id})
                self._changed()
            return ok

    def _changed(self) -> None:
        """A write went through (holding the write lock): the version goes up, and whoever
        listens (the node: its result cache, its parents) hears it."""
        self.version += 1
        if self.on_change:
            self.on_change(self.version)

    def _put_batch(self, items: list[tuple[dict[str, Any], str]]) -> None:
        tokens = [doc_tokens(doc) for doc, _ in items]
        tfs = index_terms(tokens, lambda words: {w: len(self.postings.get(w, ())) for w in words})
        for (doc, owner), toks, tf in zip(items, tokens, tfs):
            self._put(doc, owner, len(toks), tf)

    def _put(self, doc: dict[str, Any], owner: str, length: int, tf: Counter[str]) -> None:
        self._delete(doc["id"])
        loc = doc.get("location")
        lat: float | None
        lon: float | None
        lat, lon = (loc["lat"], loc["lon"]) if loc else (None, None)
        d = Doc(doc["id"], owner, doc, length, tf, lat, lon, bucket_of(doc))
        self.docs[d.id] = d
        if (c := self._dated.get(doc.get("kind", "page"))) is not None:
            c.dirty.add(d.id)
        self.n_docs[owner] += 1
        self.total_len[owner] += d.length
        for t in d.tf:
            if t not in self.postings and not derived(t):
                self.vocab.add(t)
            self.postings[t].add(d.id)
            if t in self._impact:
                self._impact[t].dirty.add(d.id)
        if lat is not None and lon is not None:  # d.has_location
            self.grid[grid_cell(lat, lon)].add(d.id)
            self.extents[owner].add(lat, lon)
        else:
            self.unlocated.add(d.id)

    def _delete(self, doc_id: str) -> bool:
        d = self.docs.pop(doc_id, None)
        if not d:
            return False
        if (c := self._dated.get(d.data.get("kind", "page"))) is not None:
            c.dirty.add(doc_id)
        self.n_docs[d.owner] -= 1
        self.total_len[d.owner] -= d.length
        if not self.n_docs[d.owner]:
            del self.n_docs[d.owner], self.total_len[d.owner]
        for t in d.tf:
            if t in self._impact:
                self._impact[t].dirty.add(doc_id)
            s = self.postings.get(t)
            if s:
                s.discard(doc_id)
                if not s:
                    del self.postings[t]
                    if not derived(t):
                        self.vocab.remove(t)
        lat, lon = d.lat, d.lon
        if lat is not None and lon is not None:  # d.has_location
            cell = self.grid.get(grid_cell(lat, lon))
            if cell is not None:
                cell.discard(doc_id)
                if not cell:
                    del self.grid[grid_cell(lat, lon)]
            self.extents[d.owner].remove(lat, lon)
        else:
            self.unlocated.discard(doc_id)
        return True

    # ---- introspection -----------------------------------------------
    def _covers(self, owners: set[str] | None) -> bool:
        """Do these owners hold every document here? (On a crawl node: always.)"""
        return owners is None or all(o in owners for o in self.n_docs)

    def _df(self, t: str, owners: set[str] | None, every: bool) -> int:
        ids = self.postings.get(t, ())
        return len(ids) if every or owners is None else sum(1 for i in ids if self.docs[i].owner in owners)

    def count(self, owners: set[str] | None = None) -> int:
        with self._lock.read():
            return len(self.docs) if owners is None else sum(self.n_docs[o] for o in owners)

    def extent(self, owner: str) -> BBox | None:
        """Bounding box of located docs this node owns (advertised via gossip)."""
        with self._lock.read():
            e = self.extents.get(owner)
            return e.box() if e else None

    def stats(self, terms: Iterable[str], owners: set[str] | None) -> Stats:
        with self._lock.read():
            return self._stats(terms, owners)

    def _stats(self, terms: Iterable[str], owners: set[str] | None) -> Stats:
        """O(number of terms) when the owners hold every document; else df walks the postings."""
        every = self._covers(owners)
        held: Mapping[str, int] = self.n_docs if owners is None else {o: self.n_docs[o] for o in owners}
        n = sum(held.values())
        total = sum(self.total_len[o] for o in held)
        return Stats(n, total, {t: self._df(t, owners, every) for t in set(terms)})

    def variants(self, terms: Iterable[str], owners: set[str] | None,
                 per_kind: int = 10) -> dict[str, dict[str, str]]:
        """Indexed words related to each query term, for query expansion:

        * "fuzzy": a likely typo or spelling variant (adventzondag → adventszondag);
          1 edit for words of 4+ letters, 2 edits from 8 letters.
        * "compound": a longer word that starts or ends with the term. Dutch and
          German glue words together, so "zondag" should also find "adventszondag".

        Returns {term: {variant: kind}}, at most per_kind of each kind (most common first).
        """
        with self._lock.read():
            every = self._covers(owners)

            def df(t: str) -> int:
                return self._df(t, owners, every)

            return pick_variants(terms, lambda t: self.vocab.longer(t, COMPOUND_EXTRA),
                                 self.vocab.near, df, per_kind)

    # ---- search ------------------------------------------------------
    @overload
    def _geo_candidates(self, bbox: BBox, limit: None = None) -> set[str]: ...
    @overload
    def _geo_candidates(self, bbox: BBox, limit: int) -> set[str] | None: ...

    def _geo_candidates(self, bbox: BBox, limit: int | None = None) -> set[str] | None:
        """Located documents in the grid cells the box touches (search checks the exact box).
        With a limit: None as soon as there would be more than that, then the caller's own
        (smaller) candidates are cheaper to check one by one."""
        lat0, lon0 = grid_cell(bbox.min_lat, bbox.min_lon)
        lat1, lon1 = grid_cell(bbox.max_lat, bbox.max_lon)
        if (lat1 - lat0 + 1) * (lon1 - lon0 + 1) > len(self.grid):  # a big box: walk the filled cells
            cells = (s for (a, o), s in self.grid.items() if lat0 <= a <= lat1 and lon0 <= o <= lon1)
        else:
            cells = (self.grid[c] for c in ((a, o) for a in range(lat0, lat1 + 1)
                                             for o in range(lon0, lon1 + 1)) if c in self.grid)
        out: set[str] = set()
        for s in cells:
            out |= s
            if limit is not None and len(out) > limit:
                return None
        return out

    def search(self, terms: list[str], stats: Stats | None, *, owners: set[str] | None = None,
               bbox: BBox | None = None, circle: tuple[float, float, float] | None = None,
               near: tuple[float, float] | None = None, half_life_km: float = 500.0,
               k: int = 10, groups: list[list[tuple[str, float]]] | None = None,
               kind: str | None = None, date_from: str | None = None, sort: str = "relevance",
               today: dt.date | None = None, past_events: bool = False,
               area_in: bool = False, explain: bool = False) -> list[dict[str, Any]]:
        """Return top-k hits. circle = (lat, lon, radius_km); near = (lat, lon) boost.

        groups expands each query term into weighted alternatives, e.g.
        [[("adventzondag", 1.0), ("adventszondag", 0.8)], ...]: a document scores the
        best alternative of every group, so a doc matching two variants of one word
        is not counted twice. Without groups every term is its own group.

        kind: only "page", "news" or "event" documents. date_from: only documents dated
        (events: ending) on or after this ISO date. sort: "relevance" (with a freshness
        boost for news and events), "newest" (date descending) or "soonest" (ascending).
        past_events: also return events that ended before today (hidden by default).
        area_in: documents without a position are about the owner's whole area; they pass
        a bbox or circle filter when that area meets it (the caller knows the area).
        explain: every hit also gets "_m", what its score is made of, so it can be scored
        again with other statistics (rescore()): the document's length, the factor for
        freshness and distance, and per group the matched terms with weight and frequency.
        """
        groups, terms = query_groups(terms, groups)
        with self._lock.read():
            if circle and not bbox:
                bbox = BBox.around(*circle)
            filters = Filters(owners=owners, bbox=bbox, circle=circle, near=near, half_life_km=half_life_km,
                              kind=kind, date_from=date_from, past_events=past_events, area_in=area_in)
            if (self.prune and terms and sort == "relevance"
                    and sum(len(self.postings.get(t, ())) for t in terms) >= PRUNE_MIN
                    and not (bbox and self._geo_candidates(bbox, limit=max(PRUNE_MIN, len(self.docs) // 2)) is not None)):
                # many documents have the words, and the place (if any) holds at least half of all
                # documents: a smaller one narrows the candidates down better than pruning does
                stats = stats or self._stats(terms, owners)
                streams, extra = self._streams(terms, kind)
                top = pruned_rank(streams, lambda ids: [self.docs[i] for i in ids], terms, groups, stats,
                                  k=k, today=today, extra=extra, **filters)
                return [as_hit(x, groups, explain) for x in top]
            if self.prune and not terms and kind and sort in ("soonest", "newest"):
                today = today or dt.date.today()
                batches, extra = self._by_date(kind, sort, date_low(kind, today.isoformat(), date_from, past_events))
                top = dated_rank(batches, extra, [], groups, Stats(), k=k, sort=sort, today=today, **filters)
                return [as_hit(x, groups, explain) for x in top]
            if terms:
                cand: set[str] = set()
                for t in terms:
                    cand |= self.postings.get(t, set())
                if bbox:
                    near_box = self._geo_candidates(bbox, limit=len(cand))
                    if near_box is not None:  # else fewer to check by word than by place
                        cand &= near_box | (self.unlocated if area_in else set())
            elif bbox:
                cand = self._geo_candidates(bbox) | (self.unlocated if area_in else set())
            else:
                cand = set(self.docs)
            stats = stats or self._stats(terms, owners)  # already holding the read lock
            top = rank((self.docs[i] for i in cand), terms, groups, stats, k=k, sort=sort, today=today, **filters)
            return [as_hit(x, groups, explain) for x in top]

    # ---- postings by key, for pruned_rank -------------------------------
    IMPACT_CACHED = 20_000_000  # postings kept sorted at most (the least recently searched go)

    def _impact_of(self, t: str) -> "_Impact":
        """t's postings per bucket, highest key first. Built when first searched (only for a word
        with PRUNE_MIN postings or more; a rarer one is sorted on the spot) and kept; documents
        that changed since are marked dirty, and once that is a fiftieth, it is built again."""
        n = len(self.postings.get(t, ()))
        if n < PRUNE_MIN:
            return _Impact.build(t, self)
        with self._impact_lock:
            c = self._impact.get(t)
            if c is None or len(c.dirty) > max(256, n // 50):
                c = self._impact[t] = _Impact.build(t, self)
                total = sum(x.size for x in self._impact.values())
                while total > self.IMPACT_CACHED and len(self._impact) > 1:
                    total -= self._impact.popitem(last=False)[1].size
            self._impact.move_to_end(t)
            return c

    def _by_date(self, kind: str, sort: str, low: str | None) -> tuple[Iterator[list[Doc]], list[Doc]]:
        """The documents of this kind from the day low on, in date order (earliest first for
        soonest), in batches; and those to consider apart (begun before low and still running,
        or changed since the order was built)."""
        with self._impact_lock:
            c = self._dated.get(kind)
            if c is None or len(c.dirty) > max(256, len(c.ids) // 50):
                c = self._dated[kind] = _Dated(self, kind)
            dirty = frozenset(c.dirty)
        start = bisect.bisect_left(c.dates, low) if low else 0
        extra = [self.docs[i] for i in dirty if i in self.docs and self.docs[i].data.get("kind", "page") == kind
                 and self.docs[i].data.get("date")]
        if low:
            extra += [self.docs[i] for ends, date, i in c.ending if ends >= low and date < low and i not in dirty]

        def batches() -> Iterator[list[Doc]]:
            size, pos, end = 64, start, len(c.ids)
            while (pos < end) if sort == "soonest" else (end > pos):
                if sort == "soonest":
                    part, pos = c.ids[pos:pos + size], pos + size
                else:
                    part, end = c.ids[max(pos, end - size):end][::-1], max(pos, end - size)
                yield [self.docs[i] for i in part if i not in dirty]
                size = min(size * 2, 4096)
        return batches(), extra

    def _streams(self, terms: list[str], kind: str | None) -> tuple[dict[str, dict[str, Stream[str]]], set[str]]:
        """Streams per bucket and word, and the documents whose keys may be stale."""
        streams: dict[str, dict[str, Stream[str]]] = defaultdict(dict)
        extra: set[str] = set()
        for t in terms:
            c = self._impact_of(t)
            dirty = frozenset(c.dirty)  # a copy: changes wait for the read lock, but to be sure
            extra |= {i for i in dirty if i in self.docs and t in self.docs[i].tf}
            for b, (keys, ids) in c.lists.items():
                if kind and b != "p" and b[0] != kind[0]:
                    continue  # a bucket of news or events, and only the other kind is asked for
                streams[b][t] = Stream(keys, ids, c.ref, dirty)
        return streams, extra


def weighted(groups: list[Group], idf: dict[str, float]) -> list[Group]:
    """Each group's alternatives with their weight times idf, where an alternative never gets a
    higher idf than the query word it stands for (the first of its group): a rarer form of a
    word (a stem, a compound, a part) must not score above the word itself."""
    out: list[Group] = []
    for g in groups:
        head = idf[g[0][0]] if g else 0.0
        out.append([(t, w * (idf[t] if i == 0 else min(idf[t], head))) for i, (t, w) in enumerate(g)])
    return out


def query_groups(terms: list[str], groups: list[Group] | None) -> tuple[list[Group], list[str]]:
    """The query as groups of weighted alternatives, and all distinct terms in it."""
    if groups is None:
        groups = [[(t, 1.0)] for t in terms]
    return groups, list(dict.fromkeys(t for g in groups for t, _ in g))


class Filters(TypedDict):
    """search()'s filters, as rank() takes them."""
    owners: set[str] | None
    bbox: BBox | None
    circle: tuple[float, float, float] | None
    near: tuple[float, float] | None
    half_life_km: float
    kind: str | None
    date_from: str | None
    past_events: bool
    area_in: bool


def rank(docs: Iterable[Doc], terms: list[str], groups: list[Group], stats: Stats, *,
         owners: set[str] | None = None, bbox: BBox | None = None,
         circle: tuple[float, float, float] | None = None, near: tuple[float, float] | None = None,
         half_life_km: float = 500.0, k: int = 10, kind: str | None = None, date_from: str | None = None,
         sort: str = "relevance", today: dt.date | None = None, past_events: bool = False,
         area_in: bool = False) -> list[Ranked]:
    """The best k of the candidate documents, as (score, distance, doc, factor): every filter
    is checked here, so a backend may hand over more candidates than match. A document needs
    in data only kind, date and ends, and in tf only the query's terms."""
    today = today or dt.date.today()
    today_s = today.isoformat()
    avgdl = stats.avgdl
    idf = {t: stats.idf(t) for t in set(terms)}
    wgroups = weighted(groups, idf)

    def scored() -> Iterator[Ranked]:
        for d in docs:
            if owners is not None and d.owner not in owners:
                continue
            if kind and d.data.get("kind", "page") != kind:
                continue
            if (not past_events and d.data.get("kind") == "event"
                    and (d.data.get("ends") or d.data.get("date") or today_s)[:10] < today_s):
                continue
            if date_from or sort != "relevance":
                when = d.data.get("date")
                if not when:
                    continue
                if date_from and (d.data.get("ends") or when)[:10] < date_from:
                    continue
            dist = None
            if bbox or circle or near:
                lat, lon = d.lat, d.lon
                if lat is None or lon is None:  # not d.has_location
                    if (bbox or circle) and not area_in:
                        continue
                else:
                    if bbox and not bbox.contains(lon, lat):
                        continue
                    if circle and haversine_km(circle[0], circle[1], lat, lon) > circle[2]:
                        continue
                    if near:
                        dist = haversine_km(near[0], near[1], lat, lon)
            text = 0.0
            norm = K1 * (1 - B + B * d.length / avgdl)
            for g in wgroups:
                best = 0.0
                for t, wi in g:
                    f = d.tf.get(t, 0)
                    if f:
                        best = max(best, wi * f * (K1 + 1) / (f + norm))
                text += best
            mult = 1.0
            if d.data.get("kind") in ("news", "event"):
                mult *= freshness(d.data, today)
            if near:
                # distance decay with a half-life; docs without location get the floor
                decay = 0.5 ** (dist / half_life_km) if dist is not None else 0.0
                mult *= 0.3 + 0.7 * decay
            yield (text if terms else 1.0) * mult, dist, d, mult

    if sort == "newest":
        return heapq.nlargest(k, scored(), key=lambda x: (x[2].data["date"], x[0]))
    if sort == "soonest":
        return heapq.nsmallest(k, scored(), key=lambda x: (x[2].data["date"], -x[0]))
    return heapq.nlargest(k, scored(), key=lambda x: x[0])


def pruned_rank[I](streams: Mapping[str, Mapping[str, Stream[I]]], fetch: Callable[[list[I]], Iterable[Doc]],
                   terms: list[str], groups: list[Group], stats: Stats, *, k: int, today: dt.date | None = None,
                   extra: Iterable[I] = (), **filters: Unpack[Filters]) -> list[Ranked]:
    """What rank() returns for sort="relevance", without scoring every candidate.

    streams: per bucket, per word, its postings by key (Stream); fetch(ids): those documents
    as Doc (tf: at least the query's words); extra: ids to score in any case (their keys may
    be stale). The threshold algorithm: take the next batch from the word and bucket that can
    still add the most, score its new documents exactly (rank), and stop when the k-th best
    beats what any document not seen yet could reach. In a bucket that is at most

        bucket_bound · Σ_groups max_(word, weight) weight·idf·next key·max(1, avgdl/ref)

    (a document not seen yet has every word's posting still ahead, at most the next key; ref:
    the average length the keys were computed with, see impact(); distance only lowers a score). It stops
    when the k-th best reaches that, so of documents that tie with it, it may keep others
    than rank() would; rank() keeps whichever it met first, too. A word in nearly every
    document, without fresh news or events, stops after the first batches."""
    if k <= 0:
        return []
    today = today or dt.date.today()
    wgroups = weighted(groups, {t: stats.idf(t) for t in set(terms)})
    weight: dict[str, float] = {}  # per word its highest weight, times idf
    for g in wgroups:
        for t, wi in g:
            weight[t] = max(weight.get(t, 0.0), wi)
    avgdl = stats.avgdl
    for ss in streams.values():
        for s in ss.values():
            s.scale = max(1.0, avgdl / s.ref)
    bound = {b: bucket_bound(b, today) for b in streams}
    best: list[Ranked] = []
    seen: set[I] = set()

    def score(ids: Iterable[I]) -> None:
        nonlocal best
        ids = [i for i in ids if i not in seen]
        if ids:
            seen.update(ids)
            new = rank(fetch(ids), terms, groups, stats, k=k, today=today, sort="relevance", **filters)
            best = heapq.nlargest(k, best + new, key=lambda x: x[0])

    score(extra)
    while True:
        top, reach = None, 0.0
        for b, ss in streams.items():
            r = bound[b] * sum(max((wi * ss[t].peek() * ss[t].scale for t, wi in g if t in ss),
                                   default=0.0) for g in wgroups)
            if r > reach:
                top, reach = b, r
        if top is None or (len(best) >= k and best[-1][0] >= reach):
            return best
        ss = streams[top]
        score(ss[max(ss, key=lambda t: weight[t] * ss[t].peek() * ss[t].scale)].take())


def date_low(kind: str | None, today_s: str, date_from: str | None, past_events: bool) -> str | None:
    """The first day a document of this kind can end on and still pass rank()'s filters (None:
    any day): today for events (unless past events are asked for), and date_from."""
    lows = [d for d in ((today_s if kind == "event" and not past_events else None), date_from) if d]
    return max(lows) if lows else None


def dated_rank(batches: Iterable[list[Doc]], extra: Iterable[Doc], terms: list[str], groups: list[Group],
               stats: Stats, *, k: int, sort: str, today: dt.date | None = None,
               **filters: Unpack[Filters]) -> list[Ranked]:
    """What rank() returns for sort="soonest" or "newest", from documents handed over in date
    order (batches: earliest first for soonest, latest first for newest) instead of all of them.
    extra: documents to consider in any case (those that started before the first day but still
    run, and ones whose place in the order may be stale). It stops once it has k and a batch ends
    past the k-th's date: every document of that date has then been seen, so ties are settled
    by score as rank() settles them."""
    if k <= 0:
        return []
    soonest = sort == "soonest"
    key: Callable[[Ranked], tuple[Any, float]] = \
        (lambda x: (x[2].data["date"], -x[0])) if soonest else (lambda x: (x[2].data["date"], x[0]))
    pick = heapq.nsmallest if soonest else heapq.nlargest
    best = rank(extra, terms, groups, stats, k=k, sort=sort, today=today, **filters)
    for batch in batches:
        if not batch:
            continue
        best = pick(k, best + rank(batch, terms, groups, stats, k=k, sort=sort, today=today, **filters), key=key)
        if len(best) >= k:
            last, kth = batch[-1].data.get("date") or "", best[-1][2].data["date"]
            if (last > kth) if soonest else (last < kth):
                break
    return best


def as_hit(top: Ranked, groups: list[Group], explain: bool, data: dict[str, Any] | None = None) -> dict[str, Any]:
    """A ranked document as a search hit (data: its full data, when rank() had only a part)."""
    sc, dist, d, mult = top
    h: dict[str, Any] = {**(data if data is not None else d.data), "score": round(sc, 6), "owner": d.owner,
         "distance_km": None if dist is None else round(dist, 1)}
    if explain:
        h["_m"] = {"len": d.length, "mult": mult,
                   "g": [[[t, w, d.tf[t]] for t, w in g if d.tf.get(t)] for g in groups]}
    return h


def rescore(hit: dict[str, Any], stats: Stats, skip: list[set[str]] | None = None,
            allow: list[set[str]] | None = None, heads: list[str] | None = None) -> float:
    """A hit's score again, with other statistics (those of a larger part of the federation),
    from what search(explain=True) put in hit["_m"]. skip: per group, terms not to count
    (spelling variants of a word that does occur somewhere after all); allow: per group, the
    only terms to count (the variants the whole federation settled on); heads: per group the
    query word, whose idf its alternatives never exceed (see weighted)."""
    m = hit["_m"]
    if not m["g"]:
        return m["mult"]  # no words in the query: only freshness and distance
    norm = K1 * (1 - B + B * m["len"] / stats.avgdl)
    text = 0.0
    for i, g in enumerate(m["g"]):
        best = 0.0
        for t, w, f in g:
            if (skip and t in skip[i]) or (allow and t not in allow[i]):
                continue
            idf = stats.idf(t)
            if heads and t != heads[i]:
                idf = min(idf, stats.idf(heads[i]))
            best = max(best, w * idf * f * (K1 + 1) / (f + norm))
        text += best
    return text * m["mult"]


BACKENDS = ("memory", "sqlite")


def open_index(data_dir: str | None = None, backend: str | None = None) -> LocalIndex | SqliteIndex:
    """The index for a node: "memory" (LocalIndex, the default) or "sqlite" (SqliteIndex, for
    large crawl nodes). backend None: GEOFED_INDEX, else memory. Either takes over the other's
    stored documents the first time it opens a data directory."""
    backend = backend or os.environ.get("GEOFED_INDEX") or "memory"
    if backend == "memory":
        return LocalIndex(data_dir)
    if backend == "sqlite":
        from .index_sqlite import SqliteIndex
        return SqliteIndex(data_dir)
    raise ValueError(f"GEOFED_INDEX must be one of {', '.join(BACKENDS)}, not {backend!r}")
