"""Spelling correction measured against tests/spelling_cases.txt: each misspelling is searched
on a crawl node whose pages hold the intended words, and the first suggestion is checked.

precision: of the suggestions made, the share that was the intended word (a suggestion for
a correct word counts against it). recall: of the misspellings, the share corrected to the
intended word. Run with -s to see the report; the floors below catch a change that makes
correction worse (raise them when it gets better)."""
import asyncio
import random
from pathlib import Path
from typing import Any

import httpx
import pytest

from geofed.index import tokenize
from geofed.node import Config, Node, create_app

CASES = Path(__file__).with_name("spelling_cases.txt")
ROOT = Path(__file__).resolve().parent.parent
MIN_PRECISION, MIN_RECALL = 0.95, 0.9
# more common words near the correct ones: a correction must not jump to these
NEIGHBOURS = {"band": 40, "kerst": 30, "parken": 3, "molens": 4, "koren": 2, "banken": 3}


def cases() -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for line in CASES.read_text(encoding="utf-8").splitlines():
        line = line.split("#")[0].strip()
        if not line:
            continue
        typo, _, intended = (s.strip() for s in line.partition("->"))
        assert len(tokenize(typo)) == 1 and tokenize(intended) == [intended], line
        out.append((typo, intended))
    return out


def corpus(pairs: list[tuple[str, str]]) -> list[dict[str, Any]]:
    """The intended words on 20 to 49 pages each, a third of the misspellings on one page too
    (pages have typos), and a few more common neighbours of the correct words."""
    rnd = random.Random(4)
    df = {w: 20 + (i * 7) % 30 for i, w in enumerate(dict.fromkeys(i for _, i in pairs))}
    df.update(NEIGHBOURS)
    df.update({t: 1 for n, (t, i) in enumerate(pairs) if t != i and n % 3 == 0})
    words = [w for w, n in df.items() if n > 1]  # other words on the page: no typos
    docs: list[dict[str, Any]] = []
    for w, n in df.items():
        for j in range(n):
            docs.append({"id": f"{w}-{j}", "title": w.capitalize(), "body": " ".join([w] + rnd.sample(words, 3)),
                         "location": {"lat": 51.655, "lon": 5.29}})
    return docs


def test_spelling_precision_and_recall(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for k, v in {"GEOFED_NODE_ID": "vught", "GEOFED_URL": "http://vught", "GEOFED_RESULT_CACHE": "0",
                 "GEOFED_REGION": str(ROOT / "regions" / "vught.geojson"), "GEOFED_DATA_DIR": str(tmp_path)}.items():
        monkeypatch.setenv(k, v)
    node: Node = create_app(Config()).state.node
    pairs = cases()

    async def go() -> list[tuple[str, str, str | None]]:
        node.http = httpx.AsyncClient()
        await node.ingest(corpus(pairs))
        out: list[tuple[str, str, str | None]] = []
        for typo, intended in pairs:
            r = await node.search(typo, None, None, None, 500.0, 10, 5.0)
            out.append((typo, intended, (r["spelling"].get(tokenize(typo)[0]) or [None])[0]))
        await node.http.aclose()
        return out

    results = asyncio.run(go())
    typos = [r for r in results if r[0] != r[1]]
    right = [r for r in typos if r[2] == r[1]]
    made = [r for r in results if r[2]]
    precision = len(right) / len(made) if made else 1.0
    recall = len(right) / len(typos)
    wrong = [f"{t} -> {got or '(niets)'} (bedoeld: {i})" for t, i, got in results if got != (i if t != i else None)]
    print(f"\nspelling: {len(typos)} misspellings, {len(results) - len(typos)} correct words; "
          f"precision {precision:.2f}, recall {recall:.2f}" + "".join(f"\n  {w}" for w in wrong))
    assert precision >= MIN_PRECISION and recall >= MIN_RECALL, (precision, recall, wrong)
