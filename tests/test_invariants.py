"""Invariant tests: things docs/ARCHITECTURE.md says must always hold.

No network, no LLM: fakes for both.
"""
import json

import spidy.runner as runner_mod
from spidy.config import Config
from spidy.fetch import FetchResult
from spidy.runner import Runner
from spidy.state import State
from spidy.summarize import Summary

RSS_1 = """<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>
<item><title>Rates held</title><link>https://example.com/a</link><guid>1</guid></item>
</channel></rss>"""

RSS_2 = """<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>
<item><title>Rates held</title><link>https://example.com/a</link><guid>1</guid></item>
<item><title>Bank cuts rates</title><link>https://example.com/b</link><guid>2</guid></item>
</channel></rss>"""


class FakeFetcher:
    def __init__(self, body, status=200, error=None):
        self.body, self.status, self.error = body, status, error
        self.calls = 0

    def get(self, url, etag=None, last_modified=None):
        self.calls += 1
        if self.status != 200:
            return FetchResult(status=self.status, error=self.error or f"HTTP {self.status}")
        return FetchResult(status=200, text=self.body, etag="e1", final_url=url)

    def render(self, url):
        return self.get(url)

    def close(self):
        pass


def _setup(tmp_path, body, status=200, gemini_key="k", filter_prompt=None):
    cfg = Config()
    cfg.db_path = tmp_path / "t.db"
    cfg.reports_dir = tmp_path / "r"
    cfg.gemini_key = gemini_key
    cfg.report_base_url = "https://example.com/r/"
    state = State(cfg.db_path)
    sid = state.add_source("https://example.com/feed", "feed", 1, filter_prompt=filter_prompt)
    return cfg, state, sid, FakeFetcher(body, status)


def _baseline_then_change(tmp_path, f, monkeypatch, llm, **kw):
    cfg, state, sid, _ = _setup(tmp_path, RSS_1, **kw)
    Runner(cfg, state, f).run_once()
    state.update_source(sid, last_run=None)
    f.body = RSS_2
    calls = {"n": 0}

    def fake(diff, url, fp, key, model):
        calls["n"] += 1
        if isinstance(llm, Exception):
            raise llm
        return llm

    monkeypatch.setattr(runner_mod, "summarize_change", fake)
    alerts = Runner(cfg, state, f).run_once()
    return alerts, state, sid, calls


def test_no_gemini_call_when_nothing_changed(tmp_path, monkeypatch):
    cfg, state, sid, f = _setup(tmp_path, RSS_1)
    calls = {"n": 0}

    def fake(*a, **k):
        calls["n"] += 1
        return Summary(headline="x", summary="y", used_llm=True)

    monkeypatch.setattr(runner_mod, "summarize_change", fake)
    Runner(cfg, state, f).run_once()          # baseline
    state.update_source(sid, last_run=None)
    assert Runner(cfg, state, f).run_once() == []   # unchanged
    assert calls["n"] == 0


def test_failed_llm_still_alerts_with_raw_diff(tmp_path, monkeypatch):
    f = FakeFetcher(RSS_1)
    alerts, state, sid, _ = _baseline_then_change(
        tmp_path, f, monkeypatch, RuntimeError("gemini is down"))
    assert len(alerts) == 1
    assert alerts[0].summary.used_llm is False
    assert "Bank cuts rates" in (alerts[0].summary.summary + alerts[0].summary.headline)


def test_irrelevant_change_is_stored_not_sent(tmp_path, monkeypatch):
    f = FakeFetcher(RSS_1)
    llm = Summary(headline="Not for you", summary="meh", relevant=False, used_llm=True)
    alerts, state, sid, calls = _baseline_then_change(
        tmp_path, f, monkeypatch, llm, filter_prompt="only rate decisions")
    assert alerts == []
    assert calls["n"] == 1
    row = state.conn.execute("SELECT matched FROM alerts WHERE source_id=?", (sid,)).fetchone()
    assert row is not None and row["matched"] == 0


def test_tell_me_everything_ignores_relevant_false(tmp_path, monkeypatch):
    f = FakeFetcher(RSS_1)
    llm = Summary(headline="Sent anyway", summary="x", relevant=False, used_llm=True)
    alerts, state, sid, _ = _baseline_then_change(
        tmp_path, f, monkeypatch, llm, filter_prompt=None)
    assert len(alerts) == 1


def test_three_failures_auto_pause_and_notice(tmp_path):
    cfg, state, sid, f = _setup(tmp_path, RSS_1, status=500)
    notices = []
    for _ in range(3):
        state.update_source(sid, last_run=None)
        r = Runner(cfg, state, f)
        r.run_once()
        notices += r.notices
    assert state.get_source(sid).paused
    assert len(notices) == 1 and "Paused source" in notices[0]
    assert str(sid) in notices[0]


def test_auto_pause_only_after_three(tmp_path):
    cfg, state, sid, f = _setup(tmp_path, RSS_1, status=500)
    for _ in range(2):
        state.update_source(sid, last_run=None)
        r = Runner(cfg, state, f)
        r.run_once()
        assert r.notices == []
    assert not state.get_source(sid).paused


def test_robots_blocked_counts_as_failure(tmp_path):
    cfg, state, sid, f = _setup(tmp_path, RSS_1)
    f.status = 0
    f.error = "blocked by robots.txt"
    state.update_source(sid, last_run=None)
    Runner(cfg, state, f).run_once()
    got = state.get_source(sid)
    assert got.fail_count == 1 and "robots" in (got.last_error or "")


def test_gone_source_paused_and_notice(tmp_path):
    cfg, state, sid, f = _setup(tmp_path, RSS_1, status=404)
    r = Runner(cfg, state, f)
    r.run_once()
    assert state.get_source(sid).paused and state.get_source(sid).last_status == "gone"
    assert r.notices and "gone" in r.notices[0]


def test_resume_resets_fail_count(tmp_path):
    cfg, state, sid, f = _setup(tmp_path, RSS_1)
    state.update_source(sid, fail_count=3, paused=1, last_error="boom")
    state.set_paused(sid, False)
    got = state.get_source(sid)
    assert got.paused is False and got.fail_count == 0 and got.last_error is None


def test_sandbox_rejects_bad_targets(tmp_path):
    from spidy.agent.sandbox import Sandbox, clean_target
    assert clean_target("example.com") == "example.com"
    for bad in ("example.com; rm -rf /", "-oX", "a b", ""):
        try:
            clean_target(bad)
            raised = False
        except ValueError:
            raised = True
        assert raised, bad
    box = Sandbox(timeout=2)
    res = box.run("curl_headers", "x; echo hi")
    assert not res.ok and "bad scan target" in res.error


def test_stealth_honours_robots(tmp_path, monkeypatch):
    import httpx
    from spidy.agent.stealth import StealthFetcher

    class R:
        status_code = 200
        text = "User-agent: *\nDisallow: /private\n"

    monkeypatch.setattr(httpx, "get", lambda *a, **k: R())
    cfg, state, sid, _ = _setup(tmp_path, RSS_1)
    f = StealthFetcher(cfg)
    assert f.allowed("https://example.com/public")
    assert not f.allowed("https://example.com/private/x")
    res = f.fetch("https://example.com/private/x")
    assert res.status == 0 and "robots" in res.note


def test_alert_markdown_is_escaped():
    from spidy.notify import Telegram

    class TG(Telegram):
        def __init__(self):
            super().__init__("tok")
            self.last = None

        def call(self, method, **params):
            self.last = params
            return {"ok": True}

    tg = TG()
    tg.send_alert(1, "Rates_hit 5% *now*", "a_b `c` [d]", "https://e.com/r/x.html")
    txt = tg.last["text"]
    assert "*Rates\\_hit 5% \\*now\\**" in txt
    assert "a\\_b" in txt and "\\`c\\`" in txt and "\\[d" in txt
    assert txt.endswith("https://e.com/r/x.html")


# ---- fixes from the audit -------------------------------------------------

RSS_3 = RSS_2.replace("Bank cuts rates", "Bank raises rates")
RSS_4 = RSS_2.replace("Bank cuts rates", "Bank holds rates")


def test_same_item_second_distinct_change_not_debounced(tmp_path):
    cfg, state, sid, f = _setup(tmp_path, RSS_1, gemini_key="")
    Runner(cfg, state, f).run_once()
    f.body = RSS_2
    state.update_source(sid, last_run=None)
    assert len(Runner(cfg, state, f).run_once()) == 1
    f.body = RSS_4
    state.update_source(sid, last_run=None)
    assert len(Runner(cfg, state, f).run_once()) == 1      # B -> C must alert
    assert "Bank holds rates" in state.conn.execute(
        "SELECT title FROM items WHERE source_id=? AND item_id='2'", (sid,)).fetchone()["title"]


def test_debounced_change_still_advances_items(tmp_path):
    cfg, state, sid, f = _setup(tmp_path, RSS_1, gemini_key="")
    Runner(cfg, state, f).run_once()
    f.body = RSS_2
    state.update_source(sid, last_run=None)
    Runner(cfg, state, f).run_once()
    # a repeat of the exact same diff hash (title back to B from another state)
    state.update_source(sid, last_run=None)
    f.body = RSS_3
    Runner(cfg, state, f).run_once()
    assert state.conn.execute(
        "SELECT title FROM items WHERE source_id=? AND item_id='2'", (sid,)).fetchone()["title"] \
        == "Bank raises rates"


def test_dry_run_stores_nothing(tmp_path):
    cfg, state, sid, f = _setup(tmp_path, RSS_1)
    Runner(cfg, state, f).run_once(dry=True)
    assert state.last_snapshot(sid) is None
    assert state.get_source(sid).last_run is None
    assert state.get_source(sid).etag is None


def test_undelivered_alert_is_retried(tmp_path):
    from spidy.bot import Bot

    class TG:
        def __init__(self):
            self.ok = False
            self.sent = []

        def send_alert(self, chat, headline, summary, url):
            if not self.ok:
                return {"ok": False}
            self.sent.append((headline, url))
            return {"ok": True}

        def send(self, chat, text, **k):
            return {"ok": True}

    cfg, state, sid, f = _setup(tmp_path, RSS_1, gemini_key="")
    cfg.owner_chat_id = "1"
    Runner(cfg, state, f).run_once()
    f.body = RSS_2
    state.update_source(sid, last_run=None)
    alerts = Runner(cfg, state, f).run_once()
    tg = TG()
    bot = Bot(cfg, state, tg)
    assert bot.push_alerts(alerts) == []          # Telegram down: not delivered
    assert len(state.unsent_alerts()) == 1
    tg.ok = True
    assert bot.push_pending() == 1                 # next tick: re-sent
    assert state.unsent_alerts() == []
    assert tg.sent and tg.sent[0][1].startswith("https://example.com/r/")


def test_feed_description_change_is_a_change(tmp_path):
    from spidy.extract import extract_feed
    a = extract_feed(RSS_1.replace("</item>", "<description>old text here</description></item>"))
    b = extract_feed(RSS_1.replace("</item>", "<description>new text here</description></item>"))
    assert a.items[0].title_hash != b.items[0].title_hash
    assert a.content_hash != b.content_hash


def test_article_small_edit_is_detected():
    from spidy.diff import diff_text
    a = "Quarterly dividend will be 12 cents per share.\nRevenue rose 3 percent this year."
    b = "Quarterly dividend will be 14 cents per share.\nRevenue rose 3 percent this year."
    d = diff_text(a, b)
    assert d.changed and "14 cents" in d.snippet


def test_article_extract_keeps_line_breaks():
    from spidy.extract import extract_article
    html = "<article><p>First paragraph with enough words to keep.</p>" \
           "<p>Second paragraph that is long enough too.</p></article>"
    ex = extract_article(html)
    assert "\n" in ex.text


def test_number_none_keeps_previous_value(tmp_path):
    from spidy.extract import Extracted
    cfg, state, sid, f = _setup(tmp_path, '<span id="p">100</span>')
    state.update_source(sid, kind="number")
    from spidy import runner as rm
    exts = iter([Extracted(kind="number", number=100.0), Extracted(kind="number", number=None),
                 Extracted(kind="number", number=105.0)])
    orig = rm.extract
    rm.extract = lambda *a, **k: next(exts)
    try:
        f.body = "x"
        Runner(cfg, state, f).run_once()                       # baseline 100
        state.update_source(sid, last_run=None)
        assert Runner(cfg, state, f).run_once() == []          # None: no alert, no snapshot
        assert state.get_source(sid).last_status == "extract_error"
        state.update_source(sid, last_run=None)
        alerts = Runner(cfg, state, f).run_once()              # 100 -> 105
        assert len(alerts) == 1 and "100.0 -> 105.0" in alerts[0].diff.snippet
    finally:
        rm.extract = orig


def test_telegram_offset_persisted(tmp_path):
    from spidy.bot import Bot

    class TG:
        def __init__(self):
            self._offset = 0
            self.calls = 0

        def updates(self, poll_timeout=25):
            self.calls += 1
            if self.calls == 1:
                self._offset = 7
                return [{"update_id": 6, "message": {"chat": {"id": 5}, "text": "/help"}}]
            return []

        def send(self, *a, **k):
            return {"ok": True}

    cfg, state, sid, f = _setup(tmp_path, RSS_1)
    tg = TG()
    Bot(cfg, state, tg).poll_once(poll_timeout=0)
    assert state.get_kv("tg_offset") == "7"
    tg2 = TG()                    # fresh process, like the next Actions tick
    Bot(cfg, state, tg2).poll_once(poll_timeout=0)
    assert tg2._offset == 7


def test_interval_parsing_accepts_words_and_junk(tmp_path):
    from spidy.bot import Bot

    class TG:
        def __init__(self):
            self.msgs = []

        def send(self, chat, text, **k):
            self.msgs.append(text)
            return {"ok": True}

    cfg, state, sid, f = _setup(tmp_path, RSS_1)
    tg = TG()
    bot = Bot(cfg, state, tg)
    bot._got_interval("1", "30 minutes", {})
    assert json.loads(state.get_chat("1")["draft"])["interval_min"] == 30
    bot._got_interval("1", "soon", {"url": "x"})
    assert "Send minutes" in tg.msgs[-1]
    bot._got_interval("1", "inf", {"url": "x"})
    assert "Send minutes" in tg.msgs[-1]


def test_planner_normalises_bare_host(tmp_path):
    from spidy.agent.memory import Memory
    from spidy.agent.planner import Planner, normalise_target
    assert normalise_target("example.com/x") == "https://example.com/x"
    m = Memory(State(tmp_path / "a.db").conn)
    Planner(m).seed("example.com")
    targets = [r["target"] for r in m.conn.execute("SELECT target FROM intents")]
    assert "https://example.com" in targets and "https://" not in targets


def test_coverage_gaps_skips_covered_assets(tmp_path):
    from spidy.agent.memory import Memory
    m = Memory(State(tmp_path / "a.db").conn)
    for i in range(30):
        a = m.ensure_asset(f"https://e.com/{i}", "e.com", "page")
        for p in ("fetch", "headers", "links"):
            m.mark_coverage(a, p, 200)
    fresh = m.ensure_asset("https://e.com/new", "e.com", "page")
    gaps = m.coverage_gaps()
    assert [g["asset"]["id"] for g in gaps] == [fresh]
