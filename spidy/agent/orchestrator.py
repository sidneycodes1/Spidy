"""The agent: planner + workers + memory in one loop.

    investigate(target) -> seed intents -> loop:
        pick next intent
        run it in a worker
        record observation / traffic / coverage
        plan from whatever gaps that opened
    stop when the queue is empty, the budget is spent, or the clock is out.

For the watchlist, `note_change(source_url, headline, summary)` writes what
Spidy saw into memory, so later investigations can say "I know this site from
before". That is the "remembers the former" part: every alert becomes a
memory with a source, a time and an importance.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

from .memory import Memory
from .planner import Planner
from .stealth import StealthFetcher
from .workers import Workers

log = logging.getLogger("spidy.agent")


@dataclass
class AgentReport:
    target: str
    intents_done: int = 0
    intents_failed: int = 0
    assets: int = 0
    observations: int = 0
    notes: list[str] = field(default_factory=list)
    stopped: str = "empty queue"


class Agent:
    def __init__(self, cfg, conn, max_depth: int = 2, fanout: int = 5,
                 max_intents: int = 40, seconds: float = 90.0):
        self.cfg = cfg
        self.memory = Memory(conn)
        self.planner = Planner(self.memory, max_depth=max_depth, fanout=fanout)
        self.fetcher = StealthFetcher(cfg)
        self.workers = Workers(self.memory, self.fetcher, max_depth=max_depth,
                               planner=self.planner)
        self.max_intents = max_intents
        self.seconds = seconds

    # ---- one pass ------------------------------------------------------
    def investigate(self, target: str, goal: str | None = None,
                    use_llm_choice: bool = False) -> AgentReport:
        rep = AgentReport(target=target)
        # intents left 'running' by a crash in an earlier process are reclaimed,
        # or they sit in the queue forever.
        self.memory.reclaim_running()
        self.planner.seed(target, goal)
        started = time.monotonic()
        done = 0
        while done < self.max_intents and time.monotonic() - started < self.seconds:
            intent = self.memory.next_intent()
            if intent is None:
                if self.planner.plan_from_gaps(max_new=5) == 0:
                    rep.stopped = "queue empty"
                    break
                intent = self.memory.next_intent()
                if intent is None:
                    rep.stopped = "queue empty"
                    break
            status, result = self.workers.run(intent)
            self.memory.finish_intent(intent.id, status, result)
            done += 1
            if status == "done":
                rep.intents_done += 1
                if result and ("past the wall" in result or "blocked" in result):
                    rep.notes.append(result)
            else:
                rep.intents_failed += 1
        else:
            rep.stopped = "budget/time"
        rep.assets = self.memory.asset_count()
        rep.observations = int(self.memory.conn.execute(
            "SELECT COUNT(*) FROM observations").fetchone()[0])
        return rep

    # ---- memory from the watcher --------------------------------------
    def note_change(self, source_url: str, headline: str, summary: str,
                    relevant: bool = True) -> None:
        """Every alert the watcher sends is also a memory with its source."""
        import hashlib
        from urllib.parse import urlparse
        host = urlparse(source_url).netloc.lower()
        key = hashlib.sha256(f"{host}|{headline}".encode("utf-8", "replace")).hexdigest()[:12]
        self.memory.remember(
            f"change:{host}:{key}",
            "finding",
            f"{headline} — {summary}".strip(),
            importance=3 if relevant else 1,
            source=source_url,
        )
        self.memory.remember(
            f"seen:{host}", "fact",
            f"watching {host}; last change seen: {headline}", importance=2, source=source_url)
