# Spidy — go live checklist

25 Dec 2026. What is still left before Spidy actually runs for the owner, in
the order to do it. The code side of each step is done; what is left is the
owner's own accounts (secrets, Pages, @BotFather).

## 1. Repo secrets (owner, in GitHub)

Repo → Settings → Secrets and variables → Actions → **Secrets**:

| secret | where from |
|---|---|
| `TELEGRAM_BOT_TOKEN` | open @BotFather in Telegram → `/newbot` → copy the token it gives you |
| `OWNER_CHAT_ID` | after the bot is saved, send `/start` to it; the bot replies with your chat id — set it here |
| `GEMINI_API_KEY` | aistudio.google.com/apikey (free tier is fine) |

Actions **Variables** (optional):
- `GEMINI_MODEL` — default `gemini-2.0-flash`
- `SPIDY_USER_AGENT` — needs a real email in it for SEC EDGAR, e.g. `Spidy/0.3 (sidneycodes1 ngbedeworks@gmail.com)`

Never paste any of these into code or chat. The workflow reads them as `${{ secrets.X }}`.

## 2. GitHub Pages (owner)

Repo → Settings → Pages → Source: **Deploy from a branch** → branch `gh-pages`, folder `/ (root)`.
The workflow creates the `gh-pages` branch on the first alert. Until Pages is switched on,
`https://sidneycodes1.github.io/Spidy/r/<id>.html` returns 404 while the Telegram message still goes out.

## 3. First sources (owner, in Telegram or CLI)

The owner has not named any sources yet. A demo set that was checked from the Actions network
(all feed with items, robots-clean):

- `https://feeds.bbci.co.uk/news/business/rss.xml`
- `https://www.cnbc.com/id/100003114/device/rss/rss.html`
- `https://feeds.a.dj.com/rss/RSSMarketsMain.xml`
- `https://feeds.content.dowjones.io/public/rss/mw_topstories`
- `https://seekingalpha.com/market_currents.xml`
- `https://www.ft.com/rss/home`
- `https://www.ecb.europa.eu/rss/press.html`
- `https://data.sec.gov/rss?cik=0000320193&type=10-K` (SEC; set `SPIDY_USER_AGENT` with an email first)

In Telegram: `/watch <url>` → answer interval → answer filter (`all` for everything) → reply `yes`.
Remember: the first look is a silent baseline, so nothing is sent until something actually changes.
If Telegram is not set up yet, the same thing from a laptop:
`spidy check <url>` then `spidy add <url> --interval 60 --filter "..."`.

## 4. Live bot test (owner, in Telegram)

`/start` → paste link → interval → filter → `yes`, then `/list`, `/pause 1`, `/resume 1`,
`/agent <a public link>`, `/memory`. The Actions tick answers Telegram messages within ~15 minutes
(cron can run late); a box (`spidy bot`) answers at once.

## 5. Always-on box (optional, owner pays)

GitHub Actions ticks every 15 min and cron can be late. A small box at ~1–2¢/h runs
`spidy bot` for instant replies — same code, one env var (`TELEGRAM_BOT_TOKEN` etc. in `.env`).
Ask the owner before renting.

## 6. What was fixed in this pass (so the next person knows the ground)

- Actions workflow: state branch restore and commit were broken (ignored-file `git add`;
  checkout into the tree; `git stash` on a shallow checkout). Now `git archive` to restore and
  `git commit-tree` from a temporary index to save — `main` is never touched.
  Reports publish from a detached worktree, with a plain `index.html` on `gh-pages`.
- A failed Gemini call never drops an alert (exceptions caught in `runner`), and zero
  Gemini calls happen when nothing changed.
- Gemini's `relevant=false` is now honoured (recorded, report stored, no ping) unless the
  source is set to "tell me everything".
- A source is auto-paused after 3 failures in a row and the owner is told once; 404/410
  pauses at once; `/resume` clears the strike count.
- Undelivered alerts (Telegram down / token not set) are stored `sent=0` and re-sent next tick.
- Telegram getUpdates offset is persisted in the DB so commands are not replayed every tick.
- Article extraction keeps line breaks and the noise guard no longer swallows small edits in
  short pages; feed description changes count as changes; a changed item's second distinct
  change is no longer debounced by the first.
- The `openssl_cert` sandbox command no longer passes the target through `bash -c`
  (command injection); scan targets are validated; `curl`/`nmap` cannot be fed flags.
- robots.txt is respected by the agent fetcher too, with a 1-hour cache in the watcher;
  stealth delays never go below 5s; the browser fallback waits its turn and is not retried twice.
- httpx request logging is quiet (the Telegram token and Gemini key are in URLs).
- Telegram Markdown is escaped; interval parsing accepts "30 minutes"; `/start` prints the chat id;
  the first `/start` claims the bot until `OWNER_CHAT_ID` is set; setup TTL is 35 min (two ticks).
- Agent: `running` intents from a crashed run are reclaimed; failed probes mark coverage so the
  planner stops re-queueing dead URLs; bare hosts get `https://`; recipe names are validated.
- Tests: 45 (was 21), covering the invariants above; all offline.

## 7. Open items (not blocking go-live)

- More probe workers hinted at by the owner: TLS cipher audit, subdomain enumeration, TLS cert
  chain (same intent → tool → observation → memory pattern).
- A dashboard over the SQLite tables.
- More aggressive crawl depth (`--depth`), currently default 2.
