"""Workers: execute one intent. Small, bounded, non-destructive.

Each worker returns (status, result_text) and writes an observation plus a
traffic record. They share the StealthFetcher and the Memory.
"""
from __future__ import annotations

import logging
from urllib.parse import urlparse

from . import probes
from .memory import Intent, Memory
from .stealth import StealthFetcher

log = logging.getLogger("spidy.agent.workers")


class Workers:
    def __init__(self, memory: Memory, fetcher: StealthFetcher, max_depth: int = 2,
                 planner=None):
        self.memory = memory
        self.fetcher = fetcher
        self.max_depth = max_depth
        self.planner = planner

    def run(self, intent: Intent):
        fn = {
            "fetch": self._fetch,
            "headers": self._headers,
            "links": self._links,
            "paths": self._paths,
            "feed": self._feed,
            "summarise": self._summarise,
        }.get(intent.kind)
        if fn is None:
            return "failed", f"unknown intent kind {intent.kind}"
        try:
            return fn(intent)
        except Exception as e:  # noqa: BLE001
            log.exception("worker crashed on intent %s", intent.id)
            self.memory.observe(None, intent.id, "error", str(e)[:500])
            return "failed", str(e)[:300]

    # ---- helpers -------------------------------------------------------
    def _asset_for(self, url: str, kind: str, status: int | None,
                   ctype: str | None, title: str | None) -> int:
        return self.memory.ensure_asset(url, urlparse(url).netloc.lower(), kind,
                                        status=status, content_type=ctype, title=title)

    def _record(self, asset_id: int, intent: Intent, res, referer=None):
        self.memory.record_traffic(asset_id, intent.id, res.method, res.url or intent.target or "",
                                   res.status, {"referer": referer} if referer else {},
                                   res.headers or {}, res.text, res.elapsed_ms)

    # ---- workers -------------------------------------------------------
    def _fetch(self, intent: Intent):
        url = intent.target or ""
        res = self.fetcher.fetch(url, allow_browser=True)
        if res.status == 0:
            self.memory.observe(None, intent.id, "fetch_error", res.note)
            # mark it tried so the gap planner stops re-queueing the same dead URL
            a_id = self.memory.ensure_asset(url, urlparse(url).netloc.lower(), "page")
            self.memory.mark_coverage(a_id, "fetch", 0)
            return "failed", res.note or "no response"
        ctype = (res.headers or {}).get("content-type", "") if res.headers else ""
        title = None
        if res.text:
            from bs4 import BeautifulSoup
            s = BeautifulSoup(res.text[:200000], "html.parser")
            if s.title:
                title = s.title.get_text(" ", strip=True)[:200]
        a_id = self._asset_for(url, "page", res.status, ctype, title)
        self.memory.mark_coverage(a_id, "fetch", res.status)
        self._record(a_id, intent, res)
        self.memory.observe(a_id, intent.id, "fetch",
                            {"status": res.status, "used": res.used, "blocked": res.blocked,
                             "title": title, "bytes": len(res.text or "")})
        if res.blocked and res.used != "browser":
            # fetch() already tried the browser if plain HTTP was blocked; only
            # force it when the browser was not the thing that answered.
            b = self.fetcher.fetch(url, allow_browser=True, force_browser=True)
            if b.status and not b.blocked:
                self._record(a_id, intent, b)
                self.memory.observe(a_id, intent.id, "fetch_browser",
                                    {"status": b.status, "used": b.used, "bytes": len(b.text or "")})
                self._follow(a_id, intent, b.text or "", b.url or url)
                return "done", f"browser got past the wall on {url} (HTTP {b.status})"
            self.memory.remember(f"wall:{urlparse(url).netloc}",
                                 "lesson", f"{url} is guarded by a bot wall that a browser "
                                 f"did not clear (HTTP {res.status})", importance=3)
            return "done", f"blocked at {url} (HTTP {res.status})"

        self._follow(a_id, intent, res.text or "", res.url or url)
        return "done", f"fetched {url} HTTP {res.status} ({len(res.text or '')} chars)"

    def _follow(self, asset_id: int, intent: Intent, html: str, base_url: str) -> None:
        if self.planner is None:
            return
        links = probes.extract_links(html, base_url, same_host=True, limit=40)
        if links:
            self.memory.mark_coverage(asset_id, "links", None)
            self.memory.observe(asset_id, intent.id, "links", links[:40])
            self.planner.plan_from_links(intent.id, links, depth=intent.depth)

    def _headers(self, intent: Intent):
        url = intent.target or ""
        res = self.fetcher.fetch(url, allow_browser=False)
        if res.status == 0:
            a_id = self.memory.ensure_asset(url, urlparse(url).netloc.lower(), "page")
            self.memory.mark_coverage(a_id, "headers", 0)
            return "failed", res.note or "no response"
        h = probes.headers_of(res)
        tech = probes.detect_tech(res.status, h, res.text)
        a_id = self._asset_for(url, "page", res.status, h.get("content-type"), None)
        self.memory.mark_coverage(a_id, "headers", res.status)
        self._record(a_id, intent, res)
        interesting = probes.summarise_headers(h)
        self.memory.observe(a_id, intent.id, "headers",
                            {"status": res.status, "tech": tech, "headers": interesting})
        if tech:
            self.memory.remember(f"tech:{urlparse(url).netloc}",
                                 "finding", f"{urlparse(url).netloc} looks like: {', '.join(tech)}",
                                 importance=2, source=url)
        return "done", f"headers for {url}: HTTP {res.status}, tech={tech}"

    def _links(self, intent: Intent):
        url = intent.target or ""
        res = self.fetcher.fetch(url, allow_browser=True)
        if res.status == 0:
            return "failed", res.note or "no response"
        a_id = self._asset_for(url, "page", res.status, None, None)
        self.memory.mark_coverage(a_id, "links", res.status)
        links = probes.extract_links(res.text or "", res.url or url, same_host=True, limit=60)
        self.memory.observe(a_id, intent.id, "links", links[:60])
        made = self.planner.plan_from_links(intent.id, links, intent.depth) if self.planner else 0
        return "done", f"{len(links)} links on {url}, queued {made}"

    def _paths(self, intent: Intent):
        base = (intent.target or "").rstrip("/")
        found: list[str] = []
        for path in probes.COMMON_PATHS:
            url = base + path
            res = self.fetcher.fetch(url, allow_browser=False)
            host = urlparse(url).netloc.lower()
            if res.status and res.status < 400:
                found.append(f"{path} -> {res.status}")
                a_id = self.memory.ensure_asset(url, host, "endpoint", status=res.status,
                                                content_type=(res.headers or {}).get("content-type"))
                self.memory.mark_coverage(a_id, "paths", res.status)
                self._record(a_id, intent, res)
                self.memory.observe(a_id, intent.id, "endpoint",
                                    {"path": path, "status": res.status,
                                     "bytes": len(res.text or "")})
        self.memory.remember(f"paths:{urlparse(base).netloc}", "finding",
                             f"{base} public paths: {', '.join(found) or 'none obvious'}",
                             importance=2, source=base)
        return "done", f"{len(found)} public paths on {base}"

    def _feed(self, intent: Intent):
        # a feed is read and parsed like a fetch; workers/fetch already records
        # everything. Kept as its own kind for the planner.
        return self._fetch(intent)

    def _summarise(self, intent: Intent):
        rows = self.memory.recall(query=intent.target, limit=8)
        text = "\n".join(f"- {r['text']}" for r in rows)
        self.memory.observe(None, intent.id, "recall", text or "nothing known")
        return "done", f"recalled {len(rows)} memories for {intent.target}"
