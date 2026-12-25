"""Runner with a fake fetcher: no network, no LLM. End-to-end of the pipeline."""
from spidy.config import Config
from spidy.fetch import FetchResult
from spidy.runner import Runner
from spidy.state import State

RSS_1 = """<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>
<item><title>Rates held</title><link>https://example.com/a</link><guid>1</guid></item>
</channel></rss>"""

RSS_2 = """<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>
<item><title>Rates held</title><link>https://example.com/a</link><guid>1</guid></item>
<item><title>Bank cuts rates</title><link>https://example.com/b</link><guid>2</guid></item>
</channel></rss>"""


class FakeFetcher:
    def __init__(self, body):
        self.body = body
        self.calls = 0

    def get(self, url, etag=None, last_modified=None):
        self.calls += 1
        return FetchResult(status=200, text=self.body, etag="e1", final_url=url)

    def render(self, url):
        return self.get(url)

    def close(self):
        pass


def _setup(tmp_path, body):
    cfg = Config()
    cfg.db_path = tmp_path / "t.db"
    cfg.reports_dir = tmp_path / "r"
    cfg.gemini_key = ""
    cfg.report_base_url = "https://example.com/r/"
    state = State(cfg.db_path)
    sid = state.add_source("https://example.com/feed", "feed", 1)
    return cfg, state, sid, FakeFetcher(body)


def test_first_run_baselines_no_alert(tmp_path):
    """First look at a new source is silent: no dump of 40 entries at once."""
    cfg, state, sid, f = _setup(tmp_path, RSS_1)
    r = Runner(cfg, state, f)
    assert r.run_once() == []
    assert state.last_snapshot(sid) is not None


def test_new_item_alerts_once(tmp_path):
    cfg, state, sid, f = _setup(tmp_path, RSS_1)
    Runner(cfg, state, f).run_once()
    state.update_source(sid, last_run=None)
    f.body = RSS_2
    alerts = Runner(cfg, state, f).run_once()
    assert len(alerts) == 1
    assert "Bank cuts rates" in alerts[0].diff.new_items[0].title
    assert alerts[0].report_url and alerts[0].report_id
    assert (cfg.reports_dir / (alerts[0].report_id + ".html")).exists()
    # same change next time does not alert again
    state.update_source(sid, last_run=None)
    assert Runner(cfg, state, f).run_once() == []
