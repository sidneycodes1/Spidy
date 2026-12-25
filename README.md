# Spidy

Spidy watches sources you name — finance news feeds, company pages, regulator
filings, indexes — and **tells you on Telegram when something real changed**:
one headline, three lines of summary, one link to a plain white page with the
full report on it. Nothing else, no noise.

> Status: v0.1 — core pipeline, Gemini narrator, report pages, CLI and Telegram
> bot are built. The GitHub Actions timer lives in `.github/workflows/spidy.yml`.
> See `docs/ARCHITECTURE.md` for the design and `docs/PLAN.html` for the product.

## What it does

```
due -> fetch -> extract -> normalise -> diff -> decide -> summarise
    -> report -> notify -> store
```

- **Diff decides, Gemini narrates.** Whether something changed is decided by
  pure, unit-tested code. Gemini is only asked to write about a change we
  already know happened. If it is down or rate-limited, the alert still goes
  out with the raw diff.
- **No change, no LLM.** A run that finds nothing new makes zero Gemini calls,
  which is what keeps the free tier free.
- **Polite fetching.** robots.txt obeyed, one request per host every 5 s,
  conditional GET (ETag / Last-Modified) so unchanged pages cost nothing.
- **Quiet by default.** Boilerplate ("Updated 3 mins ago", visitor counters)
  and tiny edits are dropped by a noise guard. The same change never alerts
  twice, and the first look at a new source is a silent baseline.
- **Every alert is one message, one link.** The report page is plain white
  with black serif text: title, source, summary, what changed, old vs new.
  Report ids are random so pages are not enumerable, and they carry no watch
  list or filter prompt.

## Quick start

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env         # fill in TELEGRAM_BOT_TOKEN, GEMINI_API_KEY
```

Then, with real sources:

```bash
spidy check https://example.com/feed          # what would this page be?
spidy add https://example.com/feed            # detect kind and save
spidy add https://example.com/feed --kind feed --interval 60 --filter "rates, tariffs"
spidy run --dry                               # show diffs, no LLM, nothing stored
spidy run                                     # real run: summarise, report, alert
spidy list
spidy pause 1 / spidy resume 1 / spidy remove 1 / spidy report 1
```

Good first sources: SEC EDGAR's free company-filing feeds
(`https://data.sec.gov/rss?cik=0000320193&type=10-K`) and the RSS feeds of
major finance outlets. Feeds beat scraping on stability; scraping is for the
pages that have none. SEC requires a real contact in the User-Agent — set
`SPIDY_USER_AGENT` to your own email.

## Telegram bot

```bash
spidy bot        # --loop mode: needs a machine that stays on
```

On GitHub Actions nothing stays on: `python -m spidy.cron` runs once per tick
(15 min by default), answers any waiting Telegram messages for a few seconds,
runs the pipeline on what is due, and commits the SQLite state back to the
`state` branch.

The bot asks three questions — link, how often, what matters to you — and
repeats what it found before saving anything. Commands: `/start`, `/watch <url>`,
`/list`, `/pause <id>`, `/resume <id>`, `/remove <id>`, `/status`, `/cancel`,
`/help`.

## Where it runs

| Mode | Command | Needs | Notes |
|---|---|---|---|
| GitHub Actions (free) | `python -m spidy.cron` | three repo secrets | every 15 min; cron can run late |
| Always-on box | `spidy bot` | a small VPS, ~1–2¢/h | instant replies, minute scheduling |

Secrets (Repo → Settings → Secrets and variables → Actions):

- `TELEGRAM_BOT_TOKEN` — from @BotFather
- `OWNER_CHAT_ID` — your chat id; the bot only answers this chat
- `GEMINI_API_KEY` — from aistudio.google.com/apikey

`GEMINI_MODEL` can be set as an Actions **variable** (default `gemini-2.0-flash`).

## Recipes — adding a site without code

List and number pages need CSS selectors. They live as data in `recipes/*.yaml`
(~10 lines). See `recipes/example-list.yaml` and `recipes/example-number.yaml`.

## Tests

```bash
pytest
```

The diff tests are the important ones: the diff must never invent a change.
`test_runner.py` runs the whole pipeline with a fake fetcher — no network, no LLM.

## Layout

```
spidy/
  config.py     env-driven config
  state.py      SQLite schema and access
  fetch.py      polite HTTP, conditional GET, robots, optional render
  extract.py    feed / list / article / number -> clean model
  diff.py       pure diff, noise guard, debounce hashes
  summarize.py  Gemini narrator + raw-diff fallback
  report.py     plain HTML report pages
  runner.py     the pipeline every entry point shares
  notify.py     Telegram send / poll
  bot.py        setup conversation + commands
  cron.py       one tick, for Actions
  cli.py        manual control
recipes/        per-site selector data
tests/          diff, extract, runner, state
.github/workflows/spidy.yml
```
