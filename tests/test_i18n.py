"""The page in the node's languages: compiled from index.html and geofed/locales/, chosen per request."""
import asyncio
import json
import re
import shutil
from pathlib import Path

import httpx
import pytest

from geofed import i18n
from geofed.node import Config, create_app

ROOT = Path(__file__).resolve().parent.parent
APP_JS = ROOT / "geofed" / "static" / "app.js"


def test_every_text_in_the_template_is_in_dutch_and_every_dutch_text_is_used() -> None:
    page = i18n.texts("nl", "page")
    used = i18n.used_keys()
    assert used <= set(page), sorted(used - set(page))
    assert set(page) - used == {"language.name"}, sorted(set(page) - used)


def test_the_script_texts_and_the_keys_app_js_asks_for_match() -> None:
    app = i18n.texts("nl", "app")
    js = APP_JS.read_text(encoding="utf-8")
    plain = set(re.findall(r'\bt\("([a-z0-9_.]+)"', js))
    counted = set(re.findall(r'\btn\("([a-z0-9_.]+)"', js))
    wanted = plain | {f"{k}.{form}" for k in counted for form in ("one", "other")}
    assert wanted <= set(app), sorted(wanted - set(app))


def test_other_languages_only_have_dutch_keys() -> None:
    for lang in i18n.available():
        for part in ("page", "app", "osm"):
            extra = set(i18n._load(lang, part)) - set(i18n._load("nl", part))
            assert not extra, (lang, part, sorted(extra))


def test_the_dutch_page_is_complete() -> None:
    html = i18n.compile_page("nl", ["nl"])
    assert '<html lang="nl">' in html and "{{" not in html
    data = re.search(r'<script type="application/json" id="i18n">(.*?)</script>', html, re.S)
    assert data is not None and json.loads(data.group(1)) == i18n.texts("nl", "app")
    names = re.search(r'<script type="application/json" id="osm-names">(.*?)</script>', html, re.S)
    assert names is not None and json.loads(names.group(1)) == i18n.texts("nl", "osm")
    assert 'class="langs"' not in html  # one language: no switch


def test_choosing_a_language() -> None:
    langs = ["nl", "en", "fy"]
    assert i18n.choose(langs, None, None, None) == "nl"                            # the node's own
    assert i18n.choose(langs, None, None, "de-DE,en-GB;q=0.8,nl;q=0.5") == "en"     # the browser's best match
    assert i18n.choose(langs, None, None, "fy-NL") == "fy"                          # a region of a language
    assert i18n.choose(langs, None, "fy", "en") == "fy"                             # chosen before
    assert i18n.choose(langs, "EN", "fy", "nl") == "en"                             # chosen now
    assert i18n.choose(langs, "xx", None, "zz, en;q=0") == "nl"                     # nothing it has
    assert i18n.accept_language("nl;q=0.5, en , de;q=0.9") == ["en", "de", "nl"]


def test_a_node_without_texts_for_its_language_does_not_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEOFED_LANG", "xx")
    with pytest.raises(i18n.I18nError):
        Config()
    monkeypatch.setenv("GEOFED_LANG", "nl")
    monkeypatch.setenv("GEOFED_LANGS", "nl,zz")
    with pytest.raises(i18n.I18nError):
        Config()


@pytest.fixture
def two_languages(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """The real Dutch texts plus a partial English: what it lacks comes from Dutch."""
    locales = tmp_path / "locales"
    shutil.copytree(i18n.LOCALES / "nl", locales / "nl")
    (locales / "en").mkdir()
    (locales / "en" / "page.json").write_text(json.dumps({"language.name": "English", "nav.home": "Home",
                                                          "search.more": "More results"}))
    monkeypatch.setattr(i18n, "LOCALES", locales)
    i18n._compiled.cache_clear()
    monkeypatch.setenv("GEOFED_LANG", "nl")
    monkeypatch.setenv("GEOFED_LANGS", "nl,en")
    return locales


def test_each_visitor_gets_their_language(two_languages: Path) -> None:
    app = create_app(Config())

    async def go() -> None:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as c:
            nl = await c.get("/", headers={"Accept-Language": "de, nl;q=0.5"})
            assert '<html lang="nl">' in nl.text and nl.headers["content-language"] == "nl"
            assert "Meer resultaten" in nl.text and "accept-language" in nl.headers["vary"].lower()
            assert "set-cookie" not in nl.headers

            en = await c.get("/", headers={"Accept-Language": "en-GB,en;q=0.9"})
            assert '<html lang="en">' in en.text and "More results" in en.text
            assert "Laatste nieuws" in en.text  # not translated yet: Dutch
            assert '<a href="?lang=en" hreflang="en" lang="en" title="English" aria-current="true">EN</a>' in en.text
            assert '<a href="?lang=nl" hreflang="nl" lang="nl" title="Nederlands">NL</a>' in en.text

            chose = await c.get("/?lang=nl", headers={"Accept-Language": "en"})
            assert '<html lang="nl">' in chose.text and "geofed-lang=nl" in chose.headers["set-cookie"]
            c.cookies.set("geofed-lang", "nl")
            assert '<html lang="nl">' in (await c.get("/", headers={"Accept-Language": "en"})).text  # remembered
            assert '<html lang="en">' in (await c.get("/contact?lang=en")).text

    asyncio.run(go())
    i18n._compiled.cache_clear()


def test_build_writes_a_page_per_language(two_languages: Path, tmp_path: Path) -> None:
    assert i18n.main(["build", "--out", str(tmp_path / "out"), "--langs", "nl,en"]) == 0
    assert '<html lang="en">' in (tmp_path / "out" / "index.en.html").read_text(encoding="utf-8")
    assert '<html lang="nl">' in (tmp_path / "out" / "index.nl.html").read_text(encoding="utf-8")
    i18n._compiled.cache_clear()


def test_osm_names_are_for_the_main_keys_that_say_what_a_place_is() -> None:
    """locales/<lang>/osm.json: "key=value" → what the place is, and per key a word for a value
    it has no name for. The main keys (sitetypes.MAIN_KEYS), each with its own word, and the
    cuisine a place card shows."""
    from geofed.sitetypes import MAIN_KEYS, RULES, TAG_KEY
    names = i18n.texts("nl", "osm")
    assert set(MAIN_KEYS) <= set(names)  # a word for every main key
    for k, v in names.items():
        key, _, value = k.partition("=")
        assert (key in MAIN_KEYS or key == "cuisine") and v.strip() == v and v, k
        assert not value or TAG_KEY.fullmatch(key) and value == value.strip(), k
    # every value a crawl rule names has a name of its own
    for key, values, _ in RULES:
        assert all(f"{key}={v}" in names for v in values or ()), key
    assert names["shop=bakery"] == "Bakker" and names["amenity=fire_station"] == "Brandweer"
    assert names["cuisine=french"] == "Frans"
