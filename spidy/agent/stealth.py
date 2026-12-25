"""Stealth fetching: get past the walls that turn away plain scripts.

What this does (and does not) do:

- Rotates realistic browser header sets, Accept-Language, Referer, sec-ch-ua,
  and sec-fetch-* to look like a normal Chrome navigation, not `python-httpx`.
- Keeps a cookie jar per host (so JS-set cookies survive between requests).
- Jitters the per-host delay so traffic is not a metronome.
- Falls back to headless Chromium (Playwright) when the response looks like a
  challenge wall (Cloudflare "Just a moment", "Enable JavaScript", 403/503 with
  a JS challenge, or an empty body on an HTML page). The real browser solves
  ordinary JS challenges itself; we never solve a CAPTCHA for the user.
- If `curl_cffi` is installed, uses its browser TLS fingerprint first, because
  TLS fingerprint is what most bot walls actually check.

What it cannot do: bypass a CAPTCHA that needs a human, or a login/paywall.
We say so instead of pretending.
"""
from __future__ import annotations

import logging
import random
import threading
import time
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx

log = logging.getLogger("spidy.stealth")

BROWSER_HEADERS = [
    {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "sec-ch-ua": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "Accept-Language": "en-US,en;q=0.9",
    },
    {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "sec-ch-ua": '"Chromium";v="131", "Not_A Brand";v="24", "Google Chrome";v="131"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"macOS"',
        "Accept-Language": "en-GB,en;q=0.9",
    },
    {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0",
        "Accept-Language": "en-US,en;q=0.5",
    },
]

ACCEPT_HTML = ("text/html,application/xhtml+xml,application/xml;q=0.9,"
               "image/avif,image/webp,*/*;q=0.8")

CHALLENGE_MARKERS = (
    "just a moment", "checking your browser", "enable javascript and cookies",
    "cf-chl", "challenge-platform", "attention required", "access denied",
    "verify you are human", "ddos-guard", "captcha-delivery",
)


@dataclass
class StealthResult:
    status: int
    text: str | None = None
    url: str | None = None
    headers: dict | None = None
    method: str = "GET"
    used: str = "httpx"          # httpx | curl_cffi | browser | none
    elapsed_ms: int = 0
    blocked: bool = False
    note: str = ""


def looks_blocked(status: int, text: str | None) -> bool:
    if status in (403, 429, 503):
        return True
    low = (text or "")[:5000].lower()
    return any(m in low for m in CHALLENGE_MARKERS)


class StealthFetcher:
    def __init__(self, cfg, session_dir=None):
        self.cfg = cfg
        self.session_dir = session_dir
        self._jar: dict[str, httpx.Cookies] = {}
        self._last_hit: dict[str, float] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._cffi = None
        try:
            from curl_cffi import requests as curl_requests  # type: ignore
            self._cffi = curl_requests
        except Exception:  # noqa: BLE001
            self._cffi = None
        self._robots: dict[str, object] = {}

    # ---- robots.txt: the agent is polite too ----------------------------
    def allowed(self, url: str) -> bool:
        """robots.txt for the crawl user agent ('*'), cached per scheme://host.
        A missing or unreachable robots.txt allows everything, as on the web."""
        from urllib.robotparser import RobotFileParser
        p = urlparse(url)
        base = f"{p.scheme}://{p.netloc}"
        if base not in self._robots:
            rp = RobotFileParser()
            try:
                r = httpx.get(base + "/robots.txt", timeout=10,
                              headers={"User-Agent": self._headers().get("User-Agent", "*")})
                rp.parse(r.text.splitlines() if r.status_code == 200 else [])
            except Exception as e:  # noqa: BLE001
                log.debug("robots fetch failed for %s: %s", base, e)
                rp.parse([])
            self._robots[base] = rp
        try:
            return self._robots[base].can_fetch("*", url)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            return True

    # ---- per-host politeness -------------------------------------------
    def _wait(self, host: str) -> None:
        lock = self._locks.setdefault(host, threading.Lock())
        with lock:
            base = self.cfg.per_host_min_delay_s
            delay = base * random.uniform(1.0, 1.4)   # never faster than the promised 5s
            last = self._last_hit.get(host, 0.0)
            wait = delay - (time.monotonic() - last)
            if wait > 0:
                time.sleep(wait)
            self._last_hit[host] = time.monotonic()

    def _cookies(self, host: str) -> httpx.Cookies:
        if host not in self._jar:
            self._jar[host] = httpx.Cookies()
        return self._jar[host]

    def _headers(self, referer: str | None = None) -> dict:
        h = dict(random.choice(BROWSER_HEADERS))
        try:  # brotli only if the decoder is installed, else the body comes back garbled
            import brotli  # noqa: F401
            enc = "gzip, deflate, br"
        except Exception:  # noqa: BLE001
            enc = "gzip, deflate"
        h.update({
            "Accept": ACCEPT_HTML,
            "Accept-Encoding": enc,
            "Upgrade-Insecure-Requests": "1",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "same-origin" if referer else "none",
            "Sec-Fetch-User": "?1",
            "DNT": "1",
            "Connection": "keep-alive",
        })
        if referer:
            h["Referer"] = referer
        return h

    # ---- transports ----------------------------------------------------
    def _http(self, url: str, referer: str | None = None, timeout: float | None = None):
        host = urlparse(url).netloc.lower()
        self._wait(host)
        t0 = time.monotonic()
        headers = self._headers(referer)
        with httpx.Client(timeout=timeout or self.cfg.request_timeout_s,
                          follow_redirects=True, headers=headers,
                          cookies=self._cookies(host)) as c:
            r = c.get(url)
            self._jar[host] = c.cookies
        ms = int((time.monotonic() - t0) * 1000)
        return StealthResult(status=r.status_code, text=r.text, url=str(r.url),
                             headers=dict(r.headers), method="GET", used="httpx",
                             elapsed_ms=ms)

    def _curl_cffi(self, url: str, referer: str | None = None,
                   timeout: float | None = None) -> StealthResult | None:
        if self._cffi is None:
            return None
        host = urlparse(url).netloc.lower()
        self._wait(host)
        t0 = time.monotonic()
        try:
            r = self._cffi.get(
                url,
                impersonate="chrome",
                headers={k: v for k, v in self._headers(referer).items()
                         if not k.startswith("Accept-Encoding")},
                timeout=timeout or self.cfg.request_timeout_s,
                allow_redirects=True,
            )
            ms = int((time.monotonic() - t0) * 1000)
            return StealthResult(status=r.status_code, text=r.text, url=str(r.url),
                                 headers=dict(r.headers), used="curl_cffi",
                                 elapsed_ms=ms)
        except Exception as e:  # noqa: BLE001
            log.debug("curl_cffi failed for %s: %s", url, e)
            return None

    def _browser(self, url: str, timeout: float | None = None) -> StealthResult:
        """Real headless Chromium: handles JS challenges the way a person's browser does."""
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return StealthResult(status=0, url=url, used="none", blocked=True,
                                 note="playwright not installed: pip install 'spidy[render]' "
                                      "&& playwright install chromium")
        self._wait(urlparse(url).netloc.lower())   # a browser visit is still a request
        t0 = time.monotonic()
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(
                    headless=True,
                    args=["--disable-blink-features=AutomationControlled",
                          "--no-sandbox", "--disable-dev-shm-usage"],
                )
                ctx = browser.new_context(
                    user_agent=BROWSER_HEADERS[0]["User-Agent"],
                    locale="en-US",
                    timezone_id="Africa/Lagos",
                    viewport={"width": 1366, "height": 768},
                    extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
                )
                # hide the most obvious automation tell
                ctx.add_init_script(
                    "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
                    "Object.defineProperty(navigator,'languages',{get:()=>['en-US','en']});"
                    "Object.defineProperty(navigator,'plugins',{get:()=>[1,2,3,4,5]});"
                )
                page = ctx.new_page()
                resp = page.goto(url, timeout=int((timeout or self.cfg.request_timeout_s) * 1000),
                                 wait_until="domcontentloaded")
                # give an interstitial a moment to resolve itself
                try:
                    page.wait_for_load_state("networkidle", timeout=8000)
                except Exception:  # noqa: BLE001
                    pass
                if any(m in page.content()[:3000].lower() for m in CHALLENGE_MARKERS):
                    page.wait_for_timeout(5000)
                text = page.content()
                status = resp.status if resp else 0
                final = page.url
                browser.close()
            ms = int((time.monotonic() - t0) * 1000)
            return StealthResult(status=status or 200, text=text, url=final,
                                 headers={}, used="browser", elapsed_ms=ms,
                                 blocked=looks_blocked(status or 200, text))
        except Exception as e:  # noqa: BLE001
            return StealthResult(status=0, url=url, used="none", blocked=True,
                                 note=f"browser failed: {e}")

    # ---- public --------------------------------------------------------
    def fetch(self, url: str, referer: str | None = None, allow_browser: bool = True,
              force_browser: bool = False) -> StealthResult:
        if not self.allowed(url):
            return StealthResult(status=0, url=url, used="none", blocked=False,
                                 note="blocked by robots.txt")
        if force_browser:
            return self._browser(url)

        res: StealthResult | None = None
        if self._cffi is not None:
            res = self._curl_cffi(url, referer)
        if res is None:
            try:
                res = self._http(url, referer)
            except Exception as e:  # noqa: BLE001
                res = StealthResult(status=0, url=url, used="none", note=str(e))

        if res.status == 200 and not looks_blocked(res.status, res.text):
            return res

        # plain HTTP was turned away: try the real browser once
        if allow_browser:
            b = self._browser(url)
            if b.status and not b.blocked:
                return b
            if b.text and len(b.text or "") > len(res.text or ""):
                return b
            if not b.note:
                return b
        return res
