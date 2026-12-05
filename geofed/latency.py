"""How long each child usually takes to answer, so a search need not wait for a slow one.

An aggregator remembers the answer times of each child's recent searches. When a child has
not answered after its usual time (its p95, at least HEDGE_FLOOR), the aggregator asks it
once more: that helps when a request was lost or stuck behind a slow one. When neither
answer has come after twice that time (at least SLOW_FLOOR), it answers without the child
and marks it `slow`. One slow crawl node out of hundreds then no longer sets the latency of
every search. (Only for crawl nodes: an aggregator answers in time by itself, since it
stops waiting for its own slow crawl nodes.)

A child that answered too late counts with the time it was given. So a child that is
always slow (a large index) earns more time with each search, until its answers fit again;
a single late answer among WINDOW barely moves its p95.
"""
from __future__ import annotations

from collections import defaultdict, deque


class Latency:
    WINDOW = 50          # recent answer times kept per child
    MIN_SAMPLES = 5      # fewer: no deadline yet, wait for the full timeout as before
    HEDGE_FLOOR = 0.15   # s: never ask again sooner than this
    SLOW_FLOOR = 0.5     # s: never give up on a child sooner than this

    def __init__(self) -> None:
        self._times: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=self.WINDOW))

    def record(self, child: str, seconds: float) -> None:
        self._times[child].append(seconds)

    def p95(self, child: str) -> float | None:
        t = self._times.get(child)
        if not t or len(t) < self.MIN_SAMPLES:
            return None
        s = sorted(t)
        return s[min(len(s) - 1, int(0.95 * len(s)))]

    def deadlines(self, child: str, timeout: float) -> tuple[float | None, float | None]:
        """(ask again after, give up after) in seconds; None where the full timeout applies."""
        p = self.p95(child)
        if p is None:
            return None, None
        hedge = max(self.HEDGE_FLOOR, p)
        give_up = max(self.SLOW_FLOOR, 2 * hedge)
        return (hedge if hedge < timeout else None), (give_up if give_up < timeout else None)

