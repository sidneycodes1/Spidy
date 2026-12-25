"""Diff: what actually changed. Pure functions, no I/O, unit-tested.

The rules (docs/ARCHITECTURE.md §2.5):
- list/feed: new item ids are new; same id with a new title hash is changed.
- text: compare by block (line), then sentence-level difflib inside changed
  blocks to produce the "what changed" snippet.
- noise guard: ignore tiny changes.
"""
from __future__ import annotations

import difflib
import hashlib
from dataclasses import dataclass, field

from .extract import Item, norm_text


@dataclass
class DiffResult:
    changed: bool = False
    new_items: list[Item] = field(default_factory=list)
    changed_items: list[tuple[Item, str]] = field(default_factory=list)  # item, old title
    removed_items: list[Item] = field(default_factory=list)
    old_text: str = ""
    new_text: str = ""
    added_lines: list[str] = field(default_factory=list)
    removed_lines: list[str] = field(default_factory=list)
    snippet: str = ""
    change_hash: str = ""

    def summary_lines(self, limit: int = 20) -> list[str]:
        out: list[str] = []
        for it in self.new_items[:limit]:
            out.append(f"+ {it.title}")
        for it, old in self.changed_items[:limit]:
            out.append(f"~ {old}  ->  {it.title}")
        for ln in self.added_lines[:limit]:
            out.append(f"+ {ln}")
        return out


def _hash(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8", "replace")).hexdigest()[:32]


def diff_items(old: dict[str, str | None], new_items: list[Item],
               min_chars: int = 10, old_titles: dict[str, str] | None = None) -> DiffResult:
    """old: item_id -> title_hash. old_titles: item_id -> last title, for the report."""
    res = DiffResult()
    old_titles = old_titles or {}
    for it in new_items:
        if it.id not in old:
            res.new_items.append(it)
        elif old[it.id] and old[it.id] != it.title_hash:
            res.changed_items.append((it, old_titles.get(it.id, "")))
    res.changed = bool(res.new_items or res.changed_items)
    if res.changed:
        # the new title hash is part of the key: A->B then B->C are two different
        # changes and the second must not be debounced away by the first.
        key = "|".join(sorted(i.id for i in res.new_items) +
                       [f"{i.id}:{i.title_hash}" for i, _ in res.changed_items])
        res.change_hash = _hash(key)
    return res


def _lines(text: str) -> list[str]:
    return [norm_text(l) for l in (text or "").splitlines() if norm_text(l)]


def diff_text(old_text: str, new_text: str, min_chars: int = 40,
              similarity_threshold: float = 0.98) -> DiffResult:
    res = DiffResult(old_text=old_text or "", new_text=new_text or "")
    a, b = _lines(old_text), _lines(new_text)
    if a == b:
        return res
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    add: list[str] = []
    rem: list[str] = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        if tag in ("replace", "delete"):
            rem.extend(a[i1:i2])
        if tag in ("replace", "insert"):
            add.extend(b[j1:j2])

    changed_chars = sum(len(x) for x in add) + sum(len(x) for x in rem)
    whole_a = " ".join(a)
    whole_b = " ".join(b)
    ratio = difflib.SequenceMatcher(None, whole_a, whole_b, autojunk=False).ratio()
    if changed_chars < min_chars:
        # noise: too small to be a real change
        return res
    # a near-identical ratio only means "formatting shuffles the same text" for a
    # long document; for a short page a real edit can sit above 98% similarity.
    if ratio > similarity_threshold and len(whole_a) > 2000:
        return res

    res.added_lines, res.removed_lines = add, rem
    res.snippet = "\n".join([f"- {x}" for x in rem[:10]] + [f"+ {x}" for x in add[:10]])
    res.changed = True
    res.change_hash = _hash("|".join(add) + "||" + "|".join(rem))
    return res


def diff_number(old: float | None, new: float | None, threshold: float | None) -> DiffResult:
    res = DiffResult()
    if old == new or new is None:
        return res
    if threshold is not None:
        # alert only when the move crosses the threshold in absolute terms
        crossed = old is None or abs(new - old) >= threshold
        if not crossed:
            return res
    res.changed = True
    res.snippet = f"{old} -> {new}"
    res.change_hash = _hash(f"{old}->{new}")
    return res
