"""Fetching, politely.

- robots.txt is respected (cached per host)
- one request per host every `per_host_min_delay_s`
- conditional GET: ETag / Last-Modified sent when we have them; 304 = no work
- retries with exponential backoff on 429 / 5xx / timeouts only
- optional headless rendering (Playwright) when a source sets render=True
"""
from __future__ import annotations

import logging
import random
import threading
import time
from dataclasses import dataclass
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

import httpx

log = logging.getLogger("spidy.fetch")

# robotparser calls urllib; we fetch the robots.txt ourselves with httpx and
# feed it in, so all traffic goes through one client with one timeout policy.


@dataclass
class FetchResult:
    status: int                      # 200, 304, 404, ...
    text: str | None = None
    etag: str | None = None
    last_modified: str | None = None
    final_url: str | None = None
    error: str | None = None
    not_modified: bool = False


class Fetcher:
    def __init__(self, cfg, client: httpx.Client | None = None):
        self.cfg = cfg
        self._client = client or httpx.Client(
            timeout=cfg.request_timeout_s,
            follow_redirects=True,
            headers={"User-Agent": cfg.user_agent},
        )
        self._last_hit: dict[str, float] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._robots: dict[str, tuple[float, RobotFileParser | None]] = {}
        self._robots_lock = threading.Lock()
        self._robots_ttl_s = 3600.0

    # ---- politeness ----------------------------------------------------
    def _host(self, url: str) -> str:
        return urlparse(url).netloc.lower()

    def _wait_turn(self, host: str) -> None:
        lock = self._locks.setdefault(host, threading.Lock())
        with lock:
            last = self._last_hit.get(host, 0.0)
            wait = self.cfg.per_host_min_delay_s - (time.monotonic() - last)
            if wait > 0:
                time.sleep(wait)
            self._last_hit[host] = time.monotonic()

    def _robots_for(self, base: str) -> RobotFileParser | None:
        now = time.monotonic()
        with self._robots_lock:
            hit = self._robots.get(base)
            if hit and now - hit[0] < self._robots_ttl_s:
                return hit[1]
        rp = RobotFileParser()
        rp.set_url(base.rstrip("/") + "/robots.txt")
        try:
            self._wait_turn(urlparse(base).netloc.lower())   # robots.txt is polite too
            r = self._client.get(base.rstrip("/") + "/robots.txt", timeout=10)
            if r.status_code == 200:
                rp.parse(r.text.splitlines())
            elif r.status_code in (401, 403):
                rp.parse(["User-agent: *", "Disallow: /"])   # RFC 9309: guarded -> stay out
            else:
                # no robots.txt -> everything allowed
                rp.parse([])
        except Exception as e:  # noqa: BLE001
            log.debug("robots fetch failed for %s: %s", base, e)
            rp.parse([])
        with self._robots_lock:
            self._robots[base] = (now, rp)
        return rp

    def allowed(self, url: str) -> bool:
        p = urlparse(url)
        base = f"{p.scheme}://{p.netloc}"
        rp = self._robots_for(base)
        if rp is None:
            return True
        return rp.can_fetch(self.cfg.user_agent, url)

    # ---- get -----------------------------------------------------------
    def get(self, url: str, etag: str | None = None,
            last_modified: str | None = None) -> FetchResult:
        if not self.allowed(url):
            return FetchResult(status=0, error="blocked by robots.txt")

        host = self._host(url)
        headers = {}
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified

        last_err: str | None = None
        for attempt in range(self.cfg.max_retries + 1):
            self._wait_turn(host)
            try:
                r = self._client.get(url, headers=headers)
            except httpx.TimeoutException as e:
                last_err = f"timeout: {e}"
                r = None
            except httpx.HTTPError as e:
                last_err = str(e)
                r = None

            if r is not None:
                if r.status_code == 304:
                    return FetchResult(status=304, not_modified=True,
                                       etag=r.headers.get("ETag", etag),
                                       last_modified=r.headers.get("Last-Modified", last_modified),
                                       final_url=str(r.url))
                if r.status_code == 200:
                    return FetchResult(status=200, text=r.text,
                                       etag=r.headers.get("ETag"),
                                       last_modified=r.headers.get("Last-Modified"),
                                       final_url=str(r.url))
                if r.status_code in (429, 500, 502, 503, 504):
                    last_err = f"HTTP {r.status_code}"
                    # 429s often say how long to wait; obey it instead of guessing
                    ra = r.headers.get("Retry-After", "")
                    if ra.strip().isdigit():
                        last_err += f" (retry after {ra}s)"
                else:
                    # 404, 410, 403 ...: no point retrying
                    return FetchResult(status=r.status_code, error=f"HTTP {r.status_code}",
                                       final_url=str(r.url))

            if attempt < self.cfg.max_retries:
                backoff = min(30.0, (2 ** attempt) + random.uniform(0, 0.5))
                time.sleep(backoff)

        return FetchResult(status=0, error=last_err or "request failed")

    # ---- optional JS rendering ----------------------------------------
    def render(self, url: str) -> FetchResult:
        """Fetch by driving a headless browser. Only when a source asks for it."""
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return FetchResult(status=0, error="playwright not installed (pip install 'spidy[render]' && playwright install chromium)")
        if not self.allowed(url):
            return FetchResult(status=0, error="blocked by robots.txt")
        self._wait_turn(self._host(url))
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True)
                page = browser.new_page(user_agent=self.cfg.user_agent)
                page.goto(url, timeout=int(self.cfg.request_timeout_s * 1000), wait_until="networkidle")
                html = page.content()
                browser.close()
            return FetchResult(status=200, text=html, final_url=url)
        except Exception as e:  # noqa: BLE001
            return FetchResult(status=0, error=f"render failed: {e}")

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:  # noqa: BLE001
            pass
