"""Duplicate text, two ways:

* Boilerplate: lines that recur on many pages of one site ("Recente berichten",
  opening hours, a newsletter pitch) are removed from each page's text.
* Near-duplicates: pages whose text is (almost) the same as a page already indexed,
  e.g. /homepage/ and /, or one press release on three sites, are indexed once.
  64-bit SimHash over word 3-grams; two texts within 3 bits are duplicates.
"""
from __future__ import annotations

import hashlib
import re
from collections import Counter

_WORD = re.compile(r"\w+", re.UNICODE)


def _h(s: str) -> int:
    return int.from_bytes(hashlib.blake2b(s.encode(), digest_size=8).digest(), "big")


def simhash(text: str) -> int:
    words = _WORD.findall(text.lower())
    grams = [" ".join(words[i:i + 3]) for i in range(max(1, len(words) - 2))] if words else []
    v = [0] * 64
    for g in grams:
        x = _h(g)
        for b in range(64):
            v[b] += 1 if x >> b & 1 else -1
    return sum(1 << b for b in range(64) if v[b] > 0)


class NearDuplicates:
    """Pigeonhole lookup: 3 differing bits leave at least one of four 16-bit bands equal."""

    def __init__(self, max_bits: int = 3):
        self.max_bits = max_bits
        self.bands: list[dict[int, list[tuple[int, str]]]] = [{} for _ in range(4)]

    def find(self, h: int) -> str | None:
        for i, band in enumerate(self.bands):
            for other, key in band.get(h >> (16 * i) & 0xFFFF, ()):
                if (h ^ other).bit_count() <= self.max_bits:
                    return key
        return None

    def add(self, h: int, key: str) -> None:
        for i, band in enumerate(self.bands):
            band.setdefault(h >> (16 * i) & 0xFFFF, []).append((h, key))


class Boilerplate:
    """Per site: which lines appear on so many pages that they are template, not content."""

    MIN_LEN = 12

    def __init__(self, min_pages: int = 3, share: float = 0.3):
        self.min_pages, self.share = min_pages, share
        self.pages = 0
        self.counts: Counter[int] = Counter()

    @staticmethod
    def _key(line: str) -> int:
        return _h(" ".join(_WORD.findall(line.lower())))

    def observe(self, text: str) -> None:
        self.pages += 1
        self.counts.update({self._key(l) for l in text.split("\n") if len(l) >= self.MIN_LEN})

    def is_template(self, line: str) -> bool:
        if len(line) < self.MIN_LEN:
            return False
        n = self.counts[self._key(line)]
        return n >= self.min_pages and n >= self.share * self.pages

    def clean(self, text: str) -> str:
        return "\n".join(l for l in text.split("\n") if not self.is_template(l))
