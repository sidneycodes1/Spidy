"""Extract: bytes -> a clean model. See docs/ARCHITECTURE.md §2.3.

Kinds:
- feed     RSS/Atom -> items
- list     list page -> items, using a CSS-selector recipe (or autodetect)
- article  main text only, boilerplate stripped
- number   one number (a price, an index) -> value

Recipes are YAML in recipes/<name>.yaml and are data, not code.
"""
from __future__ import annotations

import hashlib
import logging
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urljoin, urlparse, urlunparse

import feedparser
import yaml
from bs4 import BeautifulSoup

log = logging.getLogger("spidy.extract")

RECIPES_DIR = Path(__file__).resolve().parent.parent / "recipes"

# Words that change on every visit and must not count as "a change".
NOISE_PATTERNS = [
    r"\bupdated\b[^.]{0,20}\b(?:ago|minutes?|hours?|seconds?)\b",
    r"\b\d+\s*(?:seconds?|minutes?|mins?|hours?|days?)\s*ago\b",
    r"\b\d[\d,]*\s+(?:views?|visitors?|readers?)\b",
]

URL_TRACKING_PARAMS = re.compile(r"^(utm_|ref$|fbclid|gclid|mc_cid|mc_eid)")


def norm_text(s: str) -> str:
    """NFKC, collapse whitespace, strip the usual live tickers."""
    s = unicodedata.normalize("NFKC", s or "")
    for pat in NOISE_PATTERNS:
        s = re.sub(pat, " ", s, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", s).strip()


def canonical_url(url: str) -> str:
    """Strip fragments, tracking params and session ids."""
    p = urlparse(url.strip())
    parts = p._replace(fragment="")
    clean = [(k, v) for k, v in (
        kv.split("=", 1) for kv in parts.query.split("&") if "=" in kv
    ) if not URL_TRACKING_PARAMS.match(k)]
    q = urlencode(clean)
    return urlunparse(parts._replace(query=q))


@dataclass
class Item:
    id: str
    title: str
    link: str | None = None
    date: str | None = None
    summary: str | None = None

    @property
    def title_hash(self) -> str:
        """Title AND summary: an edited description under the same id is a change too."""
        blob = (self.title or "") + "\x1e" + (self.summary or "")
        return hashlib.sha256(blob.encode("utf-8", "replace")).hexdigest()[:32]


@dataclass
class Extracted:
    kind: str
    items: list[Item] = None  # type: ignore[assignment]
    text: str = ""             # article prose, or a rendered list for the record
    number: float | None = None
    note: str = ""

    def __post_init__(self):
        if self.items is None:
            self.items = []

    @property
    def content_hash(self) -> str:
        """What the diff compares. One string, stable across runs."""
        h = hashlib.sha256()
        if self.kind in ("feed", "list"):
            for it in sorted(self.items, key=lambda i: i.id):
                h.update(it.id.encode())
                h.update(b"\x00")
                h.update(it.title_hash.encode())   # title + summary
                h.update(b"\x1e")
        elif self.kind == "number":
            h.update(repr(self.number).encode())
        else:
            h.update(self.text.encode("utf-8", "replace"))
        return h.hexdigest()

    def blob(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "items": [{"id": i.id, "title": i.title, "link": i.link, "date": i.date}
                      for i in self.items],
            "number": self.number,
        }


# ---------------------------------------------------------------------------
# recipes
# ---------------------------------------------------------------------------

_RECIPE_NAME = re.compile(r"^[A-Za-z0-9_-]+(\.yaml)?$")


def load_recipe(name: str | None) -> dict[str, Any]:
    if not name:
        return {}
    if not _RECIPE_NAME.match(name):
        log.warning("bad recipe name: %r", name)
        return {}
    p = RECIPES_DIR / (name if name.endswith(".yaml") else f"{name}.yaml")
    if not p.exists():
        log.warning("recipe not found: %s", p)
        return {}
    with p.open(encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return data if isinstance(data, dict) else {}


def save_recipe(name: str, recipe: dict[str, Any]) -> Path:
    RECIPES_DIR.mkdir(parents=True, exist_ok=True)
    p = RECIPES_DIR / f"{name}.yaml"
    with p.open("w", encoding="utf-8") as f:
        f.write("# Spidy recipe — data, not code.\n")
        yaml.safe_dump(recipe, f, sort_keys=False, allow_unicode=True)
    return p


# ---------------------------------------------------------------------------
# feeds
# ---------------------------------------------------------------------------

def looks_like_feed(body: str) -> bool:
    head = (body or "")[:4000].lstrip().lower()
    return head.startswith("<?xml") and ("<rss" in head or "<feed" in head or "<rdf" in head) \
        or head.startswith("<rss") or head.startswith("<feed")


def extract_feed(body: str, base_url: str = "") -> Extracted:
    parsed = feedparser.parse(body)
    items: list[Item] = []
    for e in parsed.entries[:200]:
        link = canonical_url(e.get("link") or "")
        iid = (e.get("id") or e.get("guid") or link or (e.get("title") or "")).strip()
        if not iid:
            continue
        items.append(Item(
            id=iid,
            title=norm_text(e.get("title") or ""),
            link=link or None,
            date=e.get("published") or e.get("updated") or None,
            summary=norm_text(e.get("summary") or "")[:500] or None,
        ))
    return Extracted(kind="feed", items=items)


# ---------------------------------------------------------------------------
# list pages
# ---------------------------------------------------------------------------

def extract_list(body: str, recipe: dict[str, Any] | None = None, base_url: str = "") -> Extracted:
    recipe = recipe or {}
    soup = BeautifulSoup(body, "html.parser")
    for sel in recipe.get("strip_selectors", []) or []:
        for el in soup.select(sel):
            el.decompose()

    item_sel = recipe.get("item_selector")
    title_sel = recipe.get("title_selector")
    link_sel = recipe.get("link_selector")
    date_sel = recipe.get("date_selector")

    nodes = soup.select(item_sel) if item_sel else []
    items: list[Item] = []
    for n in nodes[:200]:
        t_el = n.select_one(title_sel) if title_sel else n
        a_el = n.select_one(link_sel) if link_sel else (n if n.name == "a" else n.find("a"))
        title = norm_text(t_el.get_text(" ", strip=True) if t_el else "")
        link = urljoin(base_url, a_el.get("href")) if a_el and a_el.get("href") else None
        if link:
            link = canonical_url(link)
        if not title and not link:
            continue
        iid = link or hashlib.sha256(title.encode()).hexdigest()[:32]
        d_el = n.select_one(date_sel) if date_sel else None
        items.append(Item(id=iid, title=title, link=link, date=(d_el.get_text(strip=True) if d_el else None)))

    if nodes:
        return Extracted(kind="list", items=items,
                         text="\n".join(f"• {i.title}  {i.link or ''}" for i in items),
                         note="recipe")

    # --- generic fallback: repeated blocks that look like headlines ---
    cands: dict[tuple[str, str], list[str]] = {}
    for a in soup.find_all("a", href=True):
        t = norm_text(a.get_text(" ", strip=True))
        if len(t) < 15 or len(t) > 300:
            continue
        link = canonical_url(urljoin(base_url, a["href"]))
        if not link.startswith("http"):
            continue
        cands.setdefault((a.parent.name if a.parent else "?", a.parent.get("class", ["?"])[0] if a.parent and a.parent.get("class") else "?"), []).append(link)
    if cands:
        best = max(cands.items(), key=lambda kv: len(kv[1]))
        if len(best[1]) >= 5:
            seen: set[str] = set()
            auto_items: list[Item] = []
            for a in soup.find_all("a", href=True):
                t = norm_text(a.get_text(" ", strip=True))
                if len(t) < 15 or len(t) > 300:
                    continue
                link = canonical_url(urljoin(base_url, a["href"]))
                if link in seen or not link.startswith("http"):
                    continue
                seen.add(link)
                auto_items.append(Item(id=link, title=t, link=link))
            return Extracted(kind="list", items=auto_items[:200],
                             text="\n".join(f"• {i.title}  {i.link or ''}" for i in auto_items[:200]),
                             note="auto-detected list (no recipe)")

    return Extracted(kind="list", items=[], text="", note="no items found — needs a recipe")


# ---------------------------------------------------------------------------
# articles
# ---------------------------------------------------------------------------

def extract_article(body: str, recipe: dict[str, Any] | None = None, base_url: str = "") -> Extracted:
    recipe = recipe or {}
    soup = BeautifulSoup(body, "html.parser")
    for sel in recipe.get("strip_selectors", []) or []:
        for el in soup.select(sel):
            el.decompose()
    try:
        from trafilatura import extract as tf_extract
        txt = tf_extract(str(soup)) or ""
    except Exception:  # noqa: BLE001
        txt = soup.get_text("\n", strip=True)
    # keep block newlines: diff_text compares line by line, so collapsing the
    # whole article onto one line makes every small edit look like noise.
    lines = [norm_text(ln) for ln in txt.splitlines()]
    return Extracted(kind="article", text="\n".join(ln for ln in lines if ln))


# ---------------------------------------------------------------------------
# numbers
# ---------------------------------------------------------------------------

_NUM = re.compile(r"-?\d[\d,]*\.?\d*")


def extract_number(body: str, recipe: dict[str, Any] | None = None, base_url: str = "") -> Extracted:
    recipe = recipe or {}
    sel = recipe.get("number_selector")
    soup = BeautifulSoup(body, "html.parser")
    el = soup.select_one(sel) if sel else soup
    raw = el.get_text(" ", strip=True) if el else ""
    m = _NUM.search(raw.replace("$", "").replace("€", "").replace("£", ""))
    if not m:
        return Extracted(kind="number", number=None, note="no number found")
    try:
        val = float(m.group(0).replace(",", ""))
    except ValueError:
        return Extracted(kind="number", number=None, note=f"could not parse {m.group(0)!r}")
    return Extracted(kind="number", number=val, note=norm_text(raw)[:200])


# ---------------------------------------------------------------------------
# dispatcher
# ---------------------------------------------------------------------------

def extract(kind: str, body: str, recipe: dict[str, Any] | None = None,
            base_url: str = "") -> Extracted:
    recipe = recipe or {}
    if kind == "feed":
        return extract_feed(body, base_url)
    if kind == "list":
        return extract_list(body, recipe, base_url)
    if kind == "article":
        return extract_article(body, recipe, base_url)
    if kind == "number":
        return extract_number(body, recipe, base_url)
    raise ValueError(f"unknown kind: {kind}")


def detect_kind(body: str, base_url: str = "") -> str:
    """What is this page? Used by the bot at setup, so it can tell the user."""
    if looks_like_feed(body):
        return "feed"
    ex = extract_list(body, None, base_url)
    if ex.items:
        return "list"
    return "article"
