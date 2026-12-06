"""What people looked for and did not find: the searches on this node that found nothing or
little, so its operator sees what is missing (a website to add, a place name for Plaatsen).

Kept per day and per query, counted only: no IP address, no user, no time of day. A
reformulation (the search someone made next, within a minute) is known because the browser
sends the query before it along (prev); the node does not link searches itself. Days older
than KEEP_DAYS are dropped. Stored in the node database (missed, missed_next in node.sqlite).
"""
from __future__ import annotations

import datetime as dt
import sqlite3
from typing import Any

from .index import tokenize
from .nodedb import NodeDB

FEW = 3                 # fewer hits than this: a search that missed
KEEP_DAYS = 30
FOLLOW_S = 60           # the browser sends prev for a search this soon after a missed one
MAX_PER_DAY = 5000      # new queries a day: a flood of nonsense cannot fill the disk
MAX_LEN = 100


def normalized(q: str) -> str:
    """The query as the search reads it: lower case words, without punctuation."""
    return " ".join(tokenize(q or ""))[:MAX_LEN].strip()


class MissedLog:
    def __init__(self, db: NodeDB):
        self.db = db
        self._pruned: str | None = None  # the day old days were last dropped

    def record(self, q: str, hits: int, prev: str | None = None, today: dt.date | None = None) -> None:
        """One search with this many hits. prev: the missed search just before it, if any."""
        query, before = normalized(q), normalized(prev or "")
        if not query:
            return
        day = (today or dt.date.today()).isoformat()
        prune = self._pruned != day
        self._pruned = day
        cutoff = ((today or dt.date.today()) - dt.timedelta(days=KEEP_DAYS - 1)).isoformat()

        def write(db: sqlite3.Connection) -> None:
            if prune:
                db.execute("DELETE FROM missed WHERE day < ?", (cutoff,))
                db.execute("DELETE FROM missed_next WHERE day < ?", (cutoff,))
            if hits < FEW:
                known = db.execute("SELECT 1 FROM missed WHERE day = ? AND query = ?", (day, query)).fetchone()
                if known or db.execute("SELECT count(*) FROM missed WHERE day = ?", (day,)).fetchone()[0] < MAX_PER_DAY:
                    db.execute("INSERT INTO missed VALUES (?, ?, 1, ?) ON CONFLICT (day, query) DO UPDATE SET "
                               "n = n + 1, zero = zero + excluded.zero", (day, query, int(hits == 0)))
            # only after a search that is in the log: prev cannot add queries of its own
            if before and before != query and db.execute(
                    "SELECT 1 FROM missed WHERE day >= ? AND query = ?", (cutoff, before)).fetchone():
                db.execute("INSERT INTO missed_next VALUES (?, ?, ?, 1) ON CONFLICT (day, query, next) DO UPDATE SET "
                           "n = n + 1", (day, before, query))
        self.db.write(write)

    def top(self, days: int = KEEP_DAYS, limit: int = 100, today: dt.date | None = None) -> dict[str, Any]:
        """The missed searches of the last days, those that found nothing most often first,
        each with what people searched next."""
        since = ((today or dt.date.today()) - dt.timedelta(days=days - 1)).isoformat()

        def read(db: sqlite3.Connection) -> list[dict[str, Any]]:
            rows: list[tuple[str, int, int]] = db.execute("SELECT query, sum(n), sum(zero) FROM missed WHERE day >= ? GROUP BY query "
                              "ORDER BY sum(zero) DESC, sum(n) DESC, query LIMIT ?", (since, limit)).fetchall()
            out: list[dict[str, Any]] = []
            for query, n, zero in rows:
                nxt: list[tuple[str, int]] = db.execute("SELECT next, sum(n) FROM missed_next WHERE day >= ? AND query = ? GROUP BY next "
                                 "ORDER BY sum(n) DESC, next LIMIT 5", (since, query)).fetchall()
                out.append({"query": query, "searches": n, "zero": zero,
                            "next": [{"query": q, "times": t} for q, t in nxt]})
            return out
        return {"days": days, "since": since, "few": FEW, "queries": self.db.run(read)}
