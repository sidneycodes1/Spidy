# Spidy — the investigation agent

25 Dec 2026. Companion to `ARCHITECTURE.md` (the watcher) and `PLAN.html`.

## What it is

Spidy's scraper answers "did this source change?". The agent answers a second
question: **"what have I found out about all of this, and what should I look
at next?"** It has memory, a planner, workers, an asset graph, an exploration
graph, coverage tracking and traffic evidence. Nothing it does is destructive.

```
python -m spidy.agent investigate https://example.com
python -m spidy.agent memory          # what it knows, in words
python -m spidy.agent assets          # everything discovered
python -m spidy.agent coverage        # what has not been tried yet
python -m spidy.agent status
python -m spidy.agent scan <host>     # read-only nmap/whatweb/curl/openssl, if installed
python -m spidy.agent fetch <url> [--browser]
```

## Memory

Same SQLite file as the watcher, so a screenshot of the database is a complete
answer to "what does it know". Six tables:

| table | what it holds |
|---|---|
| `memory` | what it learned, in words: facts, findings, lessons, notes. `key` is upserted, `importance` 1-3, `hits` counts recalls |
| `assets` | discovered infrastructure: hosts, pages, endpoints, links; `url` unique |
| `observations` | every finding, tied to an asset and the intent that found it |
| `coverage` | per asset, which probes have run and when — the source of "gaps" |
| `traffic` | request + response headers, body hash, body snippet, elapsed ms — evidence |
| `intents` | the work queue: goal, target, kind, priority, status, depth, attempts |

Recall is keyword + importance + recency, not a vector store. It answers "what
do I know about this host" and survives restarts because it is a file.

**The watcher feeds it.** Every Telegram alert `Bot.push_alerts` sends is also
written as a `finding` memory with its source (`Agent.note_change`). So the
agent remembers what Spidy saw before — the "remembers the former" part.

## Planner — gaps, not vibes

The planner never invents a goal out of thin air. It reads coverage gaps and
turns them into intents:

- a host never fetched → `fetch`
- a page fetched but never inspected → `headers`
- a page with unvisited same-host links → crawl up to `fanout` of them, up to `max_depth`
- a host with no robots.txt / feed check → `paths` (robots, sitemap, feed, security.txt, api)
- a finding worth keeping → `remember` it in words

Gemini may choose among open intents when there are several
(`Planner.choose_with_llm`), but it can only pick from the list the planner
already wrote, and the deterministic order is the fallback.

## Workers

One worker per intent kind, each small and bounded. Every run produces an
observation, and a traffic record when it made a request:

`_fetch` · `_headers` · `_links` · `_paths` · `_feed` · `_summarise`

`_fetch` follows same-host links as children intents (depth-limited). If a
response looks like a wall, it tries once through a real browser, then
records the wall as a resilience lesson in memory (`wall:<host>`).

## The walls: what "stealth" actually does

Reading `innerworks.me` and its docs, their product is a **device and
behavioural intelligence layer** for the *site owner*: an SDK runs on the
owner's page, fingerprints the device, measures behavioural signals, detects
VPNs and proxies, and returns a request-id the owner's backend uses to score
the session. Practical read for us:

- what gets a script turned away is **TLS/HTTP fingerprint and behaviour**,
  not just a missing User-Agent: header order, `sec-ch-ua`, `sec-fetch-*`,
  `Accept-Language`, `Accept-Encoding`, missing cookies, marathon request rate;
- a real browser clears ordinary JS challenges and innerworks-style
  fingerprinting on its own;
- a CAPTCHA that wants a human is left to the human — we never solve one for
  the user.

So `agent/stealth.py` does, in order:

1. **`curl_cffi`** with `impersonate="chrome"` when installed — matches Chrome's TLS fingerprint (the thing most walls check first).
2. **httpx** with rotated realistic browser headers, per-host cookie jars, jittered per-host delays (0.7–1.4×).
3. **headless Chromium** (Playwright) when the response looks blocked (403/429/503, "Just a moment", cf-chl, captcha-delivery, empty JS page). It hides `navigator.webdriver`, sets a real locale/viewport, waits for the interstitial to resolve, and retries once after a pause.
4. Blocked anyway → recorded as a lesson, reported honestly.

And the classic cause of garbled content: `Accept-Encoding: br` needs the
`brotli` package (now a dependency) — without it binary garbage comes back.

## Sandbox runner

`agent/sandbox.py` runs read-only external tools when they exist, in a scratch
temp directory, stripped env, hard timeout, output capped:

- `curl_headers`, `openssl_cert` — always possible if curl/openssl exist (argv lists, no shell;
  targets validated to hostnames/IPs)
- `whatweb` — when installed; tech fingerprinting
- `nmap_top` — 20 common ports, `-Pn -T4`; read-only

Two modes: `subprocess` (default, works on CI) and `docker` (throwaway
container, `--memory=256m --cpus=0.5 --pids-limit 128 --user 65534`, no host
network). Missing tools are reported, not silently installed.

## What it will not do

- No POSTs, no form fills, no fuzzing, no exploitation, no password guessing.
- No CAPTCHA-solving, no logged-in scraping, no paywall stripping.
- No "try to break it by any means": the pentest layer is a read-only probe
  set. If you want more later — TLS cipher audit, DNS/subdomain enumeration,
  TLS cert chains — that is a new worker each, same pattern: intent → tool →
  observation → memory.
- Email the site owner if a scan is heavy; one host, a few requests, 5 s apart.

## Politeness, corrected

`StealthFetcher.allowed()` checks robots.txt (1-hour cache, `*` user agent) before every
request; a 401/403 on robots.txt is treated as "stay out". The per-host delay never goes
below `per_host_min_delay_s` (jitter is upward only), and the headless-browser fallback
waits its turn like any other request. A blocked fetch is retried in the browser at most once.

## Planner housekeeping

Intents left `running` by a crashed process are reclaimed at the start of the next
`investigate`. A failed probe marks coverage, so the gap planner does not re-queue the same
dead URL forever. Targets without a scheme get `https://`. Recipes must be `[A-Za-z0-9_-]+`.
