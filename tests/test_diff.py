"""Diff is pure code and must never invent a change. These tests guard that."""
from spidy.diff import diff_items, diff_number, diff_text
from spidy.extract import Item


def _it(i, t):
    return Item(id=i, title=t)


def test_new_items_detected():
    old = {"a": "h1"}
    new = [_it("a", "Alpha"), _it("b", "Beta")]
    d = diff_items(old, new)
    assert d.changed
    assert [i.id for i in d.new_items] == ["b"]


def test_unchanged_items_no_change():
    old = {"a": _it("a", "Alpha").title_hash}
    d = diff_items(old, [_it("a", "Alpha")])
    assert not d.changed


def test_changed_title_detected():
    old = {"a": _it("a", "Alpha old").title_hash}
    d = diff_items(old, [_it("a", "Alpha new")])
    assert d.changed and len(d.changed_items) == 1


def test_text_tiny_change_is_noise():
    a = "The central bank held rates steady at 5.25% on Thursday."
    b = "The central bank held rates steady at 5.25% on Thursday. "
    assert not diff_text(a, b).changed


def test_text_real_change_detected():
    a = "The central bank held rates steady at 5.25% on Thursday. Inflation is two percent."
    b = "The central bank cut rates to 5.00% on Thursday. Inflation is two percent."
    d = diff_text(a, b)
    assert d.changed
    assert "+" in d.snippet and "-" in d.snippet


def test_number_threshold():
    assert not diff_number(100.0, 100.4, threshold=1.0).changed
    assert diff_number(100.0, 101.5, threshold=1.0).changed
    assert not diff_number(100.0, 100.0, threshold=1.0).changed
