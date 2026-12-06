"""Find the content of a page that matters: the main text, without menus, sidebars,
footers, cookie banners and lists of links, plus repeated "cards" (agenda items,
news teasers) that a listing page is made of.

A small DOM is built with the standard library's HTMLParser. The main content is
found like Readability does: semantic containers first (<article>, <main>), else
the block that holds the most paragraph text with the fewest links.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from html.parser import HTMLParser

Attrs = list[tuple[str, str | None]]  # as HTMLParser gives them

VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source",
        "track", "wbr", "param"}
BLOCK = {"p", "div", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "br", "tr", "table",
         "section", "article", "header", "footer", "main", "aside", "nav", "td", "th", "dd", "dt",
         "dl", "address", "blockquote", "pre", "figure", "figcaption", "form", "hr"}
DROP = {"script", "style", "noscript", "template", "svg", "iframe", "head", "object", "canvas",
        "select", "button", "input", "textarea", "dialog", "picture", "video", "audio"}
JUNK_TAGS = {"nav", "footer", "aside", "form", "menu"}
JUNK_ROLES = {"navigation", "banner", "contentinfo", "complementary", "search", "dialog", "menu", "menubar"}
NEGATIVE = re.compile(
    r"(?:^|[\s_-])(nav|navbar|navigation|menu|menus|submenu|footer|masthead|sidebar|widget|widgets|"
    r"cookie|cookies|consent|gdpr|breadcrumbs?|share|sharing|social|socials|related|comment|comments|"
    r"respond|banner|newsletter|popup|modal|skip|offcanvas|search|zoeken|pagination|pager|toolbar|"
    r"topbar|advert|ads|adverteren|sponsor|sponsors|slider|carousel|n2-ss-slider|screen-reader-text|"
    r"sr-only|visually-hidden)(?:[\s_-]|$)", re.I)
POSITIVE = re.compile(r"(?:^|[\s_-])(content|article|post|entry|main|story|text|body|tekst|bericht|"
                      r"artikel|hentry)(?:[\s_-]|$)", re.I)
HEADINGS = ("h1", "h2", "h3", "h4", "h5", "h6")


class El:
    __slots__ = ("tag", "attrs", "children", "parent", "junk", "in_junk")

    def __init__(self, tag: str, attrs: dict[str, str], parent: "El | None"):
        self.tag, self.attrs, self.parent = tag, attrs, parent
        self.children: list[El | str] = []
        # is_junk() and _in_junk(), worked out once
        self.junk: bool | None = None
        self.in_junk: bool | None = None

    def iter(self) -> Iterator[El]:
        stack: list[El] = [self]
        while stack:
            e = stack.pop()
            yield e
            stack.extend(c for c in reversed(e.children) if isinstance(c, El))

    def find_all(self, *tags: str) -> list["El"]:
        return [e for e in self.iter() if e.tag in tags]

    def find(self, *tags: str) -> "El | None":
        return next((e for e in self.iter() if e.tag in tags), None)

    @property
    def classes(self) -> str:
        return f"{self.attrs.get('class', '')} {self.attrs.get('id', '')}"

    def ancestors(self) -> Iterator[El]:
        p = self.parent
        while p is not None:
            yield p
            p = p.parent

    def __repr__(self) -> str:
        return f"<{self.tag} {self.classes.strip()[:40]}>"


class Builder(HTMLParser):
    # an open <p>/<li>/… is closed implicitly when the next one starts
    IMPLIED = {"p": {"p"}, "li": {"li"}, "dt": {"dt", "dd"}, "dd": {"dt", "dd"}, "tr": {"tr"},
               "td": {"td", "th"}, "th": {"td", "th"}, "option": {"option"}}
    SCOPE = {"ul", "ol", "table", "dl", "div", "section", "article", "body", "select"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = El("#root", {}, None)
        self.cur = self.root

    def handle_starttag(self, tag: str, attrs: Attrs) -> None:
        self._open(tag, attrs)

    def _open(self, tag: str, attrs: Attrs) -> El:
        if tag in self.IMPLIED:
            e = self.cur
            while e.parent is not None and e.tag not in self.SCOPE:  # only the root has no parent
                if e.tag in self.IMPLIED[tag]:
                    self.cur = e.parent
                    break
                e = e.parent
        el = El(tag, {k.lower(): (v or "") for k, v in attrs}, self.cur)
        self.cur.children.append(el)
        if tag not in VOID:
            self.cur = el
        return el

    def handle_startendtag(self, tag: str, attrs: Attrs) -> None:
        self._open_void(tag, attrs)

    def _open_void(self, tag: str, attrs: Attrs) -> El:
        el = El(tag, {k.lower(): (v or "") for k, v in attrs}, self.cur)
        self.cur.children.append(el)
        return el

    def handle_endtag(self, tag: str) -> None:
        e = self.cur
        while e.parent is not None and e.tag != tag:
            e = e.parent
        if e.parent is not None:
            self.cur = e.parent

    def handle_data(self, data: str) -> None:
        if data:
            self.cur.children.append(data)


def parse(html: str) -> El:
    b = Builder()
    try:
        b.feed(html)
        b.close()
    except Exception:  # broken HTML: keep what was parsed
        pass
    return b.root


# ---------------------------------------------------------------- junk & text
def is_junk(e: El) -> bool:
    """Navigation, a footer, a cookie bar, hidden or decorative: not content. (The tree does
    not change after parsing, so the answer is kept on the element.)"""
    if e.junk is None:
        e.junk = _is_junk(e)
    return e.junk


def _is_junk(e: El) -> bool:
    if e.tag in DROP or e.tag in JUNK_TAGS:
        return True
    a = e.attrs
    if a.get("role", "").lower() in JUNK_ROLES or a.get("aria-hidden") == "true" or "hidden" in a:
        return True
    if "display:none" in a.get("style", "").replace(" ", ""):
        return True
    if e.tag == "header" and not any(p.tag in ("article", "main") for p in e.ancestors()):
        return True  # site header; an <article>'s own header holds its title and date
    if e.tag in ("article", "main", "body", "html", "#root"):
        return False
    c = e.classes
    return bool(NEGATIVE.search(c)) and not POSITIVE.search(c)


class Measure:
    """Text and link-text length per element, computed once (junk excluded)."""

    def __init__(self, root: El):
        self.size: dict[int, tuple[int, int]] = {}
        self._walk(root, False)

    def _walk(self, e: El, in_link: bool) -> tuple[int, int]:
        t = l = 0
        link = in_link or e.tag == "a"
        for c in e.children:
            if isinstance(c, str):
                n = len(c.strip())
                t += n
                l += n if link else 0
            elif not is_junk(c):
                ct, cl = self._walk(c, link)
                t, l = t + ct, l + cl
        self.size[id(e)] = (t, l)
        return t, l

    def text_len(self, e: El) -> int:
        return self.size.get(id(e), (0, 0))[0]

    def link_density(self, e: El) -> float:
        t, l = self.size.get(id(e), (0, 0))
        return l / t if t else 0.0


def text_of(e: El, skip: Callable[[El], bool] | None = None) -> str:
    """Readable text with line breaks between blocks."""
    out: list[str] = []

    def walk(x: El) -> None:
        for c in x.children:
            if isinstance(c, str):
                out.append(c)
            elif c.tag in DROP or (skip and skip(c)):
                continue
            else:
                block = c.tag in BLOCK
                if block:
                    out.append("\n")
                walk(c)
                if block:
                    out.append("\n")
    walk(e)
    text = re.sub(r"[ \t\r\f\v ]+", " ", "".join(out))
    return re.sub(r"\s*\n\s*", "\n", text).strip()


# ---------------------------------------------------------------- main content
@dataclass
class Content:
    node: El | None
    text: str
    page_link_density: float  # share of the page's (non-junk) text that is link text
    is_hub: bool              # mostly links: a homepage, overview or menu page


def main_content(root: El) -> Content:
    m = Measure(root)
    body = root.find("body") or root
    page_ld = m.link_density(body)

    def skip(e: El) -> bool:
        # inside the content: drop junk and link lists (related posts, tag clouds, "lees meer")
        if is_junk(e):
            return True
        return e.tag in ("ul", "ol", "div", "section", "table", "nav", "p") and \
            m.link_density(e) > 0.6 and m.text_len(e) < 1500

    node: El | None = None
    articles = [e for e in body.iter() if e.tag == "article" and not _in_junk(e)]
    mains = [e for e in body.iter() if (e.tag == "main" or e.attrs.get("role") == "main") and not _in_junk(e)]
    if len(articles) == 1 and m.text_len(articles[0]) >= 140:
        node = articles[0]
    elif len(articles) <= 1 and mains and m.text_len(mains[0]) >= 140:
        node = _best_block(mains[0], m) or mains[0]
    else:
        node = _best_block(body, m)
    text = text_of(node, skip) if node is not None else ""
    is_hub = page_ld > 0.5 and len(text) < 400
    return Content(node, text, page_ld, is_hub)


def _in_junk(e: El) -> bool:
    """e or one of its ancestors is junk (kept per element, so each is looked at once)."""
    if e.in_junk is None:
        chain: list[El] = []
        x: El | None = e
        while x is not None and x.in_junk is None:
            chain.append(x)
            x = x.parent
        inside = bool(x is not None and x.in_junk)
        for y in reversed(chain):  # from the top down
            inside = y.in_junk = inside or is_junk(y)
    return bool(e.in_junk)


def _best_block(scope: El, m: Measure) -> El | None:
    """Readability-style scoring: paragraphs vote for their parent and grandparent."""
    scores: dict[int, float] = {}
    nodes: dict[int, El] = {}
    for p in scope.iter():
        if p.tag not in ("p", "pre", "td", "blockquote", "dd") or _in_junk(p):
            continue
        t = text_of(p)
        if len(t) < 25 or m.link_density(p) > 0.5:
            continue
        s = 1 + t.count(",") + min(len(t) / 100, 3)
        for parent, share in ((p.parent, 1.0), (p.parent.parent if p.parent else None, 0.5)):
            if parent is not None and parent.tag != "#root":
                scores[id(parent)] = scores.get(id(parent), 0) + s * share
                nodes[id(parent)] = parent
    if not scores:
        # no real paragraphs: take the block with the most non-link text
        best: El | None = None
        best_v = 0.0
        for e in scope.iter():
            if e.tag in ("div", "section", "td", "article", "main") and not _in_junk(e):
                v = m.text_len(e) * (1 - m.link_density(e)) ** 2
                if v > best_v:
                    best, best_v = e, v
        return best
    key = max(scores, key=lambda k: scores[k] * (1 - m.link_density(nodes[k])))
    return nodes[key]


# ---------------------------------------------------------------- cards
@dataclass
class Card:
    node: El
    title: str
    url: str | None      # raw href; resolve against the page URL
    text: str
    datetime: str | None  # from a <time datetime="…"> inside the card


def _signature(e: El) -> str:
    cls = " ".join(sorted(t for t in re.split(r"\s+", e.attrs.get("class", ""))
                          if t and not re.search(r"\d", t)))
    return f"{e.tag}.{cls}"


def find_cards(root: El, min_items: int = 3) -> list[list[Card]]:
    """Groups of ≥ min_items sibling elements that look alike and each hold a link:
    the items of an agenda, a news overview or a search result list."""
    groups: list[list[Card]] = []
    for e in root.iter():
        if _in_junk(e):
            continue
        kids = [c for c in e.children if isinstance(c, El) and c.tag not in DROP]
        by_sig: dict[str, list[El]] = {}
        for c in kids:
            by_sig.setdefault(_signature(c), []).append(c)
        for members in by_sig.values():
            if len(members) < min_items:
                continue
            cards = [card for card in map(_card, members) if card]
            if len(cards) >= min_items and len(cards) >= 0.6 * len(members):
                groups.append(cards)
    return groups


def _card(e: El) -> Card | None:
    link = e if e.tag == "a" else e.find("a")
    if link is None or not link.attrs.get("href"):
        return None
    text = text_of(e, is_junk)
    if not (12 <= len(text) <= 1200):
        return None
    h = e.find(*HEADINGS)
    title = text_of(h) if h is not None else ""
    if not title:
        links = [text_of(a) for a in e.find_all("a")]
        title = max(links, key=len) if links else text.split("\n")[0]
    t = e.find("time")
    return Card(e, title.strip()[:300], link.attrs["href"], text,
                t.attrs.get("datetime") if t is not None else None)
