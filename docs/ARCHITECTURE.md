# Spidy — scraper architecture (plan v2)

25 Dec 2026. See PLAN.html for the product.

## 1. Shape

One repo, one shared library, thin entry points:

```
spidy/
  core/       fetch, extract, diff, state, report   <- pure library, no Telegram, no LLM
  summarize/  Gemini: headline, summary, filter
  bot/        Telegram conversation + commands
  run/        scheduler: --once (GitHub Actions) or --loop (box)
  cli/        manual: add, run --dry, show diff
```

Rules:
- core never imports bot; core never calls Gemini.
- Diff decides WHAT changed; Gemini only writes about it.
- Same pipeline runs three ways (CLI, Actions cron, box) with no rewrite.

## 2. Pipeline

1. DUE — scheduler asks state: which sources are past interval and not paused.
2. FETCH — httpx, HTTP/2, per-host token bucket (1 req/host/5s, concurrency <= 4); conditional GET with ETag/Last-Modified, 304 = no work; robots.txt cached per host and obeyed; User-Agent Spidy/0.1 (+repo url); retries 3 with exponential backoff on 429/5xx/timeouts; 404/410 -> source 'gone', user told; render:true per source -> headless Playwright fallback for JS pages, default off.
3. EXTRACT — bytes -> model: feed source RSS/Atom via feedparser -> items {id, title, date, summary}; list-page source CSS-selector recipe (YAML per site) -> same item shape; article/statement source main text only (trafilatura), boilerplate stripped by recipe patterns; price/number source selector -> number, for thresholds; generic fallback: feed autodetect from <head>, else readability + repeated-block item detection. At setup the bot says what it found. Recipes are data: recipes/<name>.yaml, ~10 lines per site, no deploy to add a site.
4. NORMALISE — NFKC, collapse whitespace, strip recipe noise (footer timestamps, 'Updated 3 min ago', visitor counters, ad slots), canonicalise URLs (strip utm_, fragments, session ids).
5. DIFF — pure functions, unit-tested: list sources new item ids = not seen, changed items = same id different title/summary hash; text sources per-block hashes, changed block -> sentence-level difflib; noise guard ignores symmetric difference below threshold (default < 40 chars changed or > 98% similarity), per-source configurable; debounce same diff hash already reported -> skip.
6. DECIDE — no real change: save snapshot, stop. Zero Gemini calls. Keeps the free tier free.
7. SUMMARISE — one Gemini call per real change with changed text + user's filter prompt. Structured JSON {relevant: bool, headline: str, summary: [3 lines], severity: 1-3}. relevant:false -> log, no ping (per-source option 'tell me everything'). Gemini down/rate-limited -> STILL alert with headline = first changed sentence, summary = raw diff. LLM failure never loses a change. Daily call budget counter in state (default 200/day).
8. REPORT — plain white page: black serif text, title, date, source link, full changed text, old vs new in plain text. Saved as reports/<random-id>.html on gh-pages branch -> https://sidneycodes1.github.io/Spidy/r/<random-id>.html. Random ids so not enumerable; no watch list or filter prompt on it.
9. NOTIFY — Telegram: headline, 3-line summary, one link.
10. STORE — snapshot, items, report id, last-reported hash, run time.

## 3. State — one SQLite file

```
sources(id, url, kind, recipe, interval_min, render, filter_prompt, threshold, paused, last_run, last_status, last_error, fail_count, etag, last_modified, last_diff_hash)
snapshots(source_id, fetched_at, content_hash, content_text, content_blob)   -- keep last 3
items(source_id, item_id, title_hash, title, link, first_seen, last_alerted)
alerts(id, source_id, created_at, headline, summary, matched, report_id, diff_hash, sent)
budget(day, gemini_calls)
chat(chat_id, step, draft_json, updated_at)
kv(key, value)                                   -- Telegram update offset, first /start
```

GitHub Actions: db lives at state/spidy.db on a state branch, committed only when changed
(`git archive` to restore, `git commit-tree` from a temp index to save — `main` untouched).
Box: ~/.spidy/. Same schema.

`sent` on alerts: 0 until Telegram accepts the message; undelivered alerts are re-sent on the
next tick. Off-topic alerts (Gemini relevant=false with a filter set) are stored with sent=1
and never ping. Delivered alerts older than 14 days are pruned.

## 4. Bot setup flow

```
/start -> ask name -> ask link -> test-fetch and report what it found
       -> ask frequency -> ask filter prompt -> confirm -> saved
```
Commands: /watch <link>, /list, /pause <id>, /resume <id>, /remove <id>, /status, /help. State machine in chat.step keyed by (step, input). Half-finished setup expires after 35 min (more than one Actions tick). /cancel -> idle.

## 5. Where it runs

- GitHub Actions: cron every 15 min + workflow_dispatch, spidy run --once --poll-telegram 25s, commits state back. Free; worst-case latency ~15 min.
- Box: spidy run --loop continuous polling, minute scheduling, ~1-2 cents/hour.
- Recommendation: Actions first, keep --loop working from day 1.

## 6. Secrets

.env (local, gitignored) / Actions secrets: TELEGRAM_BOT_TOKEN, GEMINI_API_KEY, OWNER_CHAT_ID. Never in code, never logged.

## 7. Invariants

- robots.txt respected; 1 req/host/5s; no login/paywall scraping.
- Gemini never decides whether something changed; it only narrates.
- A failed LLM call never drops an alert.
- Every alert is one message, one link. No raw DOM in Telegram.
- Source failing 3 runs in a row -> auto-paused, user told why once. 404/410 pauses at once.
- A delivered alert is only dropped from the retry queue when Telegram said ok.
- `--dry` stores nothing at all (not last_run, not etag).

## 8. Build order

1. core: fetch + extract + diff + state + CLI on 5-10 real sources, --dry shows diffs. No bot, no Gemini.
2. summarize: Gemini + raw-diff fallback, dry output.
3. report page + gh-pages.
4. bot.
5. Actions workflow; loop mode when wanted.

## 9. First sources

SEC EDGAR (free JSON/RSS API), big finance RSS feeds, company IR pages with recipes, price series via API not scraping.
