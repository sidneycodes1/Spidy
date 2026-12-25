"""Planner: decides what to investigate next.

The planner is deliberately dumb and legible. It does not invent goals from
thin air; it reads the memory and the coverage table and turns gaps into
intents:

  - a host that has never been fetched         -> fetch it
  - a page fetched once, never looked at its  -> read its headers
    headers
  - a page with links never visited            -> crawl a few same-host links
  - a host with no robots.txt / feed checked    -> probe the public paths
  - a finding with importance >= 3             -> remember it in words

That is the "planning engine" in the shape that actually works for a crawler:
every intent is small, checkable, and produces an observation. The LLM (Gemini)
is asked to pick among open intents only when there are several, and always
falls back to the deterministic order.
"""
from __future__ import annotations

import logging
from urllib.parse import urlparse

from .memory import Intent, Memory

log = logging.getLogger("spidy.agent.planner")


def normalise_target(target: str) -> str:
    """'example.com/x' -> 'https://example.com/x'; keeps a scheme that is there."""
    t = (target or "").strip()
    if not t.startswith(("http://", "https://")):
        t = "https://" + t.lstrip("/")
    if not urlparse(t).netloc:
        raise ValueError(f"not a web address: {target!r}")
    return t


class Planner:
    def __init__(self, memory: Memory, max_depth: int = 2, fanout: int = 5):
        self.memory = memory
        self.max_depth = max_depth
        self.fanout = fanout

    # ---- seed ----------------------------------------------------------
    def seed(self, target: str, goal: str | None = None) -> int:
        """Turn a target the user gave us into the first intents."""
        target = normalise_target(target)
        host = urlparse(target).netloc.lower()
        a_id = self.memory.ensure_asset(target, host, "host")
        self.memory.add_intent(
            goal or f"investigate {target}", target, "fetch", priority=5, depth=0)
        self.memory.add_intent(
            f"read headers of {target}", target, "headers", priority=4, depth=0)
        self.memory.add_intent(
            f"probe public paths on {host}", f"{urlparse(target).scheme}://{host}", "paths",
            priority=3, depth=0)
        self.memory.remember(
            f"asset:{a_id}", "fact", f"target {target} given by the user", importance=3, source=target)
        return a_id

    # ---- gap-driven planning -------------------------------------------
    def plan_from_gaps(self, max_new: int = 10) -> int:
        """Look at uncovered assets and queue small intents for them."""
        made = 0
        for gap in self.memory.coverage_gaps():
            asset = gap["asset"]
            if asset["url"] is None:
                continue
            for probe in gap["missing"]:
                if made >= max_new:
                    return made
                prio = 3 if probe == "fetch" else 2
                self.memory.add_intent(
                    f"{probe} {asset['url']}", asset["url"], probe, priority=prio)
                made += 1
        return made

    # ---- link-driven planning ------------------------------------------
    def plan_from_links(self, parent_intent_id: int, links: list[str],
                        depth: int, limit: int | None = None) -> int:
        if depth >= self.max_depth:
            return 0
        limit = limit or self.fanout
        made = 0
        for url in links[:limit]:
            host = urlparse(url).netloc.lower()
            a_id = self.memory.ensure_asset(url, host, "link")
            if self.memory.is_covered(a_id, "fetch"):
                continue
            self.memory.add_intent(f"crawl {url}", url, "fetch",
                                   priority=max(1, 3 - depth), depth=depth + 1,
                                   parent=parent_intent_id)
            made += 1
        return made

    # ---- optional LLM choice -------------------------------------------
    def choose_with_llm(self, intents: list[Intent], api_key: str | None,
                        model: str = "gemini-2.0-flash") -> Intent | None:
        """Let Gemini pick among open intents when there are several. Optional."""
        if not intents:
            return None
        if not api_key or len(intents) == 1:
            return intents[0]
        try:
            import httpx
            listing = "\n".join(f"{i.id}. [{i.kind}] {i.goal}" for i in intents[:20])
            prompt = ("You are planning the next step of a read-only web investigation. "
                      "Pick the single most useful next task from this list and answer with "
                      "only its number.\n" + listing)
            r = httpx.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                params={"key": api_key},
                json={"contents": [{"parts": [{"text": prompt}]}],
                      "generationConfig": {"temperature": 0.1, "maxOutputTokens": 10}},
                timeout=20,
            )
            if r.status_code != 200:
                return intents[0]
            text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
            import re
            m = re.search(r"\d+", text)
            if m:
                pick = int(m.group(0))
                for i in intents:
                    if i.id == pick:
                        return i
        except Exception as e:  # noqa: BLE001
            log.debug("planner llm failed: %s", e)
        return intents[0]
