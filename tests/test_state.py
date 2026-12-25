import json

from spidy.state import State


def test_state_roundtrip(tmp_path):
    s = State(tmp_path / "x.db")
    sid = s.add_source("https://e.com/f", "feed", 30, filter_prompt="rates")
    got = s.get_source(sid)
    assert got.url == "https://e.com/f" and got.interval_min == 30 and got.filter_prompt == "rates"
    s.set_paused(sid, True)
    assert s.get_source(sid).paused
    s.bump_gemini("2026-12-25")
    s.bump_gemini("2026-12-25")
    assert s.gemini_calls_today("2026-12-25") == 2
    s.set_chat("42", "link", {"url": "x"})
    assert json.loads(s.get_chat("42")["draft"]) == {"url": "x"}
    s.remove_source(sid)
    assert s.list_sources() == []
