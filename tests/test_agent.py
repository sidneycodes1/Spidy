"""Agent tests: memory, planner, workers, orchestrator — no network."""
from spidy.agent.memory import Memory
from spidy.agent.orchestrator import Agent
from spidy.agent.planner import Planner
from spidy.agent.stealth import StealthFetcher, looks_blocked
from spidy.config import Config
from spidy.state import State


def _conn(tmp_path):
    return State(tmp_path / "a.db").conn


def test_memory_remember_recall_forget(tmp_path):
    m = Memory(_conn(tmp_path))
    m.remember("tech:example.com", "finding", "example.com runs Cloudflare", importance=3)
    m.remember("note:1", "note", "nothing much", importance=1)
    rows = m.recall(query="cloudflare")
    assert rows and "Cloudflare" in rows[0]["text"]
    m.forget("tech:example.com")
    assert not m.recall(query="cloudflare")


def test_assets_and_coverage_gaps(tmp_path):
    m = Memory(_conn(tmp_path))
    a = m.ensure_asset("https://e.com/x", "e.com", "page", status=200)
    assert m.ensure_asset("https://e.com/x", "e.com", "page") == a   # idempotent
    gaps = m.coverage_gaps()
    assert gaps and "fetch" in gaps[0]["missing"]
    m.mark_coverage(a, "fetch", 200)
    assert "fetch" not in m.coverage_gaps()[0]["missing"]


def test_intents_queue_dedupes(tmp_path):
    m = Memory(_conn(tmp_path))
    i1 = m.add_intent("fetch x", "https://e.com", "fetch", priority=3)
    i2 = m.add_intent("fetch x", "https://e.com", "fetch", priority=3)
    assert i1 == i2
    got = m.next_intent()
    assert got.id == i1 and got.status == "running"
    m.finish_intent(i1, "done", "ok")
    assert m.next_intent() is None


def test_planner_seeds_gaps_and_links(tmp_path):
    m = Memory(_conn(tmp_path))
    p = Planner(m, max_depth=1, fanout=2)
    p.seed("https://e.com")
    kinds = {r["kind"] for r in m.conn.execute("SELECT kind FROM intents")}
    assert {"fetch", "headers", "paths"} <= kinds
    made = p.plan_from_links(1, ["https://e.com/a", "https://e.com/b", "https://e.com/c"], 0)
    assert made == 2


def test_looks_blocked():
    assert looks_blocked(403, "ok")
    assert looks_blocked(200, "<html>Just a moment...</html>")
    assert not looks_blocked(200, "<html><title>News</title></html>")


class FakeFetcher(StealthFetcher):
    """No network: every URL returns a fixed page with two links."""
    def fetch(self, url, referer=None, allow_browser=True, force_browser=False):
        from spidy.agent.stealth import StealthResult
        html = "<html><title>Page</title><body><a href='/a'>A link here</a>" \
               "<a href='/b'>B link here</a></body></html>"
        return StealthResult(status=200, text=html, url=url, headers={"server": "cloudflare"},
                             used="httpx", elapsed_ms=1)


def test_agent_end_to_end_fake(tmp_path):
    cfg = Config()
    cfg.db_path = tmp_path / "a.db"
    cfg.reports_dir = tmp_path / "r"
    state = State(cfg.db_path)
    agent = Agent(cfg, state.conn, max_depth=1, max_intents=4, seconds=30)
    agent.fetcher = FakeFetcher(cfg)
    agent.workers.fetcher = agent.fetcher
    rep = agent.investigate("https://example.com")
    assert rep.intents_done >= 1
    assert rep.assets >= 1
    assert agent.memory.recall(limit=5)          # it wrote down what it saw
    assert agent.memory.traffic_count() >= 1


def test_agent_note_change_becomes_memory(tmp_path):
    cfg = Config()
    state = State(tmp_path / "a.db")
    agent = Agent(cfg, state.conn)
    agent.note_change("https://news.example.com/feed", "Rates cut by 50bp", "Central bank cuts.")
    rows = agent.memory.recall(query="rates")
    assert rows and "Rates cut" in rows[0]["text"]
