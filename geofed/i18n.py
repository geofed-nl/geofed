"""The page in the node's languages (frontend only: what the server itself writes stays Dutch).

static/index.html is the template: {{key}} marks a text, filled from locales/<lang>/page.json.
The script's own texts (locales/<lang>/app.json) go into the page as <script id="i18n">, where
app.js reads them with t("key"). Four names are filled by the compiler itself:

    {{lang}}        the language code, for <html lang>
    {{languages}}   links to the node's other languages (?lang=xx), only when it has more than one
    {{i18n}}        the script's texts, as JSON
    {{osm}}         what OpenStreetMap's tags mean (locales/<lang>/osm.json, as JSON): "shop=bakery"
                    → "Bakker", and per key a word for a value it doesn't know ("shop" → "Winkel")

A text missing in a language is taken from Dutch, the language the page is written in; a key that
no language has is an error, so a typo in the template stops the compile.

Values are HTML: some hold inline markup (<b>, <a id=...>) that app.js relies on, so a
translation keeps those tags and ids and only changes the words around them.

    python -m geofed.i18n build [--out DIR] [--langs nl,en]

writes index.<lang>.html for each language, e.g. to look at or to host elsewhere."""
from __future__ import annotations

import argparse
import html
import json
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

LOCALES = Path(__file__).parent / "locales"
TEMPLATE = Path(__file__).parent / "static" / "index.html"
BASE = "nl"  # the language the page is written in, and the fallback for missing texts
COOKIE = "geofed-lang"
CODE = re.compile(r"^[a-z]{2,3}(-[a-z0-9]{2,8})?$")
MARK = re.compile(r"\{\{([a-z0-9_.]+)\}\}")


class I18nError(ValueError):
    pass


def available() -> list[str]:
    """Every language with a folder under locales/ holding page.json."""
    return sorted(p.parent.name for p in LOCALES.glob("*/page.json"))


def _load(lang: str, part: str) -> dict[str, str]:
    path = LOCALES / lang / f"{part}.json"
    if not path.exists():
        return {}
    data: dict[str, str] = json.loads(path.read_text(encoding="utf-8"))
    return data


def texts(lang: str, part: str) -> dict[str, str]:
    """page or app texts of a language, with Dutch for what it lacks."""
    return {**_load(BASE, part), **_load(lang, part)} if lang != BASE else _load(BASE, part)


def check_langs(default: str, langs: list[str]) -> list[str]:
    """The languages a node serves: its default first, each one known. Raises I18nError."""
    out = [default] + [x for x in langs if x != default]
    known = available()
    for x in out:
        if not CODE.match(x) or x not in known:
            raise I18nError(f"language {x!r} has no texts in {LOCALES} (there are: {', '.join(known)})")
    return out


def switch(lang: str, langs: list[str]) -> str:
    """Links to the node's languages (the code, with the name in its own language as the title);
    nothing for a node with one."""
    if len(langs) < 2:
        return ""
    links = ""
    for x in langs:
        current = ' aria-current="true"' if x == lang else ""
        name = html.escape(texts(x, "page").get("language.name", x))
        links += f'<a href="?lang={x}" hreflang="{x}" lang="{x}" title="{name}"{current}>{x.upper()}</a>'

    return f'<span class="langs">{links}</span>'


def compile_page(lang: str, langs: list[str], template: str | None = None) -> str:
    """The page in one language."""
    page, app = texts(lang, "page"), texts(lang, "app")
    script = json.dumps(app, ensure_ascii=False, sort_keys=True).replace("</", "<\\/")
    osm = json.dumps(texts(lang, "osm"), ensure_ascii=False, sort_keys=True).replace("</", "<\\/")
    special = {"lang": lang, "languages": switch(lang, langs), "i18n": script, "osm": osm}

    def fill(m: re.Match[str]) -> str:
        key = m.group(1)
        if key in special:
            return special[key]
        if key not in page:
            raise I18nError(f"no text for {{{{{key}}}}} in {lang} or {BASE}")
        return page[key]
    return MARK.sub(fill, TEMPLATE.read_text(encoding="utf-8") if template is None else template)


def used_keys(template: str | None = None) -> set[str]:
    text = TEMPLATE.read_text(encoding="utf-8") if template is None else template
    return set(MARK.findall(text)) - {"lang", "languages", "i18n", "osm"}


# ---------------------------------------------------------------- choosing a language per request

def accept_language(header: str | None) -> list[str]:
    """The languages in an Accept-Language header, most wanted first ("nl-NL,nl;q=0.9,en;q=0.8")."""
    wanted: list[tuple[float, int, str]] = []
    for i, part in enumerate((header or "").split(",")):
        tag, _, params = part.strip().partition(";")
        q = 1.0
        m = re.search(r"q=([0-9.]+)", params)
        if m:
            try:
                q = float(m.group(1))
            except ValueError:
                q = 0.0
        if tag and q > 0:
            wanted.append((-q, i, tag.strip().lower()))
    return [tag for _, _, tag in sorted(wanted)]


def choose(langs: list[str], asked: str | None, cookie: str | None, header: str | None) -> str:
    """?lang= first, then the cookie it set, then the browser's languages, then the node's default
    (langs[0]). A browser asking for nl-BE gets nl."""
    for x in (asked, cookie):
        if x and x.lower() in langs:
            return x.lower()
    for tag in accept_language(header):
        if tag in langs:
            return tag
        if tag.split("-")[0] in langs:
            return tag.split("-")[0]
    return langs[0]


@dataclass
class Pages:
    """The compiled pages of a node, compiled again when the template or a language file changes
    (an edit shows without a restart; the check is a few stat calls)."""
    langs: list[str]

    def get(self, lang: str) -> str:
        return _compiled(lang, tuple(self.langs), _stamp())


def _stamp() -> tuple[float, ...]:
    files = [TEMPLATE, *sorted(LOCALES.glob("*/*.json"))]
    return tuple(f.stat().st_mtime for f in files)


@lru_cache(maxsize=32)
def _compiled(lang: str, langs: tuple[str, ...], stamp: tuple[float, ...]) -> str:
    return compile_page(lang, list(langs))


def main(argv: list[str] | None = None, prog: str = "python -m geofed.i18n") -> int:
    ap = argparse.ArgumentParser(prog=prog, description="Compile index.html per language.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="write index.<lang>.html")
    b.add_argument("--out", default=".", help="directory to write to (default: here)")
    b.add_argument("--langs", default=",".join(available()), help="comma separated, default: all")
    a = ap.parse_args(argv)
    asked = [x.strip() for x in a.langs.split(",") if x.strip()]
    langs = check_langs(asked[0], asked)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    for lang in langs:
        path = out / f"index.{lang}.html"
        path.write_text(compile_page(lang, langs), encoding="utf-8")
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
