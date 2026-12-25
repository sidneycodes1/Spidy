"""The one pipeline every entry point shares (docs/ARCHITECTURE.md §2).

    due -> fetch -> extract -> normalise -> diff -> decide -> summarise
        -> report -> notify -> store

`run_once` processes what is due and returns a list of Alert objects.
CLI, cron and the Telegram bot all call this.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .config import Config
from .diff import DiffResult, diff_items, diff_number, diff_text
from .extract import Extracted, extract, load_recipe
from .fetch import Fetcher
from .report import write_report
from .state import Source, State, utcnow
from .summarize import Summary, _fallback, summarize_change

log = logging.getLogger("spidy.runner")


@dataclass
class Alert:
    source: Source
    summary: Summary
    diff: DiffResult
    report_id: str | None
    report_url: str | None
    delivered: bool = False
    alert_id: int | None = None


# After the owner edits a source (pause/resume/remove) code changes; keep one
# place for the "alert notes" doc: a source failing 3 runs auto-pauses and the
# owner is told (runner.notices -> bot.push_notices).
def _is_due(src: Source, now: datetime | None = None) -> bool:
    if src.paused or src.interval_min <= 0:
        return False
    if not src.last_run:
        return True
    try:
        last = datetime.fromisoformat(src.last_run)
    except ValueError:
        return True
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    return now - last >= timedelta(minutes=src.interval_min)


class Runner:
    def __init__(self, cfg: Config, state: State, fetcher: Fetcher | None = None):
        self.cfg = cfg
        self.state = state
        self.fetcher = fetcher or Fetcher(cfg)
        # things the owner must be told that are not a change alert:
        # a source auto-paused, a source gone (docs/ARCHITECTURE.md §7).
        self.notices: list[str] = []

    # ---- one source ----------------------------------------------------
    def check_source(self, src: Source, dry: bool = False) -> Alert | None:
        recipe = load_recipe(src.recipe)
        res = self.fetcher.render(src.url) if src.render else \
            self.fetcher.get(src.url, src.etag, src.last_modified)

        if res.not_modified:
            if not dry:
                self.state.update_source(src.id, last_run=utcnow(), last_status="304",
                                         fail_count=0, last_error=None)
            return None
        if res.status in (404, 410):
            # gone for good: pause at once and tell the owner, no point retrying
            if not dry:
                err = f"HTTP {res.status} (page gone)"
                self.state.update_source(src.id, last_run=utcnow(), last_status="gone",
                                         last_error=err, paused=1)
                self.notices.append(
                    f"Source {src.id} ({src.url}) is gone ({err}). Paused it; /remove {src.id} to drop it.")
            return None
        if res.status != 200 or res.text is None:
            fails = src.fail_count + 1
            fields = dict(last_run=utcnow(), last_status="error",
                          last_error=res.error or f"HTTP {res.status}", fail_count=fails)
            if fails >= 3:
                fields["paused"] = 1
                log.warning("source %s auto-paused after %s failures", src.id, fails)
                self.notices.append(
                    f"Paused source {src.id} ({src.url}) after {fails} failed runs in a row: "
                    f"{fields['last_error']}. /resume {src.id} when it is back.")
            if not dry:  # --dry stores nothing, not even last_run
                self.state.update_source(src.id, **fields)
            return None

        ext: Extracted = extract(src.kind, res.text, recipe, base_url=res.final_url or src.url)
        prev = self.state.last_snapshot(src.id)

        # number source whose selector broke: we did not read a number, so keep
        # the last good snapshot instead of storing None (which would look like a move)
        if src.kind == "number" and ext.number is None:
            if not dry:
                self.state.update_source(src.id, last_run=utcnow(), last_status="extract_error",
                                         last_error=ext.note or "no number found")
            return None

        if not dry:
            self.state.update_source(src.id, last_run=utcnow(), last_status="ok",
                                     fail_count=0, last_error=None,
                                     etag=res.etag, last_modified=res.last_modified)

        # first look at a source is a silent baseline: otherwise a new feed
        # would dump every one of its 40 entries into your chat at once.
        if prev is None:
            if not dry:
                self.state.add_snapshot(src.id, ext.content_hash, ext.text, ext.blob())
                if src.kind in ("feed", "list"):
                    self.state.upsert_items(src.id, ext.items)
            return None

        diff = self._compute_diff(src, ext, prev)
        if not diff.changed:
            if not dry:
                self.state.add_snapshot(src.id, ext.content_hash, ext.text, ext.blob())
                if src.kind in ("feed", "list"):
                    self.state.upsert_items(src.id, ext.items)
            return None

        if dry:
            s = Summary(headline=(diff.summary_lines() or [diff.snippet or "changed"])[0],
                        summary="(dry run — no LLM)", used_llm=False)
            return Alert(source=src, summary=s, diff=diff, report_id=None, report_url=None)

        # debounce: the same change is never reported twice — but still advance the
        # snapshot and items, or a repeated diff would hide the ones after it.
        if diff.change_hash and self.state.recent_diff_seen(src.id, diff.change_hash):
            self.state.add_snapshot(src.id, ext.content_hash, ext.text, ext.blob())
            if src.kind in ("feed", "list"):
                self.state.upsert_items(src.id, ext.items)
            return None

        # summarise (budgeted)
        today = datetime.now(timezone.utc).date().isoformat()
        summ = None
        if self.cfg.gemini_key and self.state.gemini_calls_today(today) < self.cfg.daily_gemini_budget:
            try:
                summ = summarize_change(diff, src.url, src.filter_prompt,
                                        self.cfg.gemini_key, self.cfg.gemini_model)
            except Exception as e:  # noqa: BLE001 — never lose a change to the LLM
                log.warning("summariser raised for source %s: %s", src.id, e)
                summ = None
            if summ is not None and summ.used_llm:
                self.state.bump_gemini(today)
        if summ is None:
            summ = _fallback(diff)

        # report page
        rid = write_report(self.cfg.reports_dir, src.url, summ.headline,
                           summ.summary, diff, utcnow())
        url = self.cfg.report_base_url.rstrip("/") + "/" + rid + ".html"
        off_topic = summ.used_llm and not summ.relevant and bool((src.filter_prompt or "").strip())
        aid = self.state.add_alert(src.id, summ.headline, summ.summary,
                                   summ.relevant, rid, diff.change_hash or None,
                                   sent=1 if off_topic else 0)
        self.state.add_snapshot(src.id, ext.content_hash, ext.text, ext.blob())
        if src.kind in ("feed", "list"):
            self.state.upsert_items(src.id, ext.items)
            self.state.mark_alerted(src.id, [i.id for i in ext.items])

        # Gemini judged it off-topic for this source's filter: keep the record
        # (snapshot, report, debounce hash are already stored) but do not ping.
        # "tell me everything" (no filter_prompt) and every fallback alert still go out.
        if off_topic:
            log.info("source %s change not relevant to the filter; stored, not sent", src.id)
            return None
        return Alert(source=src, summary=summ, diff=diff, report_id=rid, report_url=url,
                     alert_id=aid)

    def _compute_diff(self, src: Source, ext: Extracted, prev) -> DiffResult:
        if src.kind in ("feed", "list"):
            old = self.state.known_items(src.id)
            old_titles = {r["item_id"]: r["title"] for r in self.state.conn.execute(
                "SELECT item_id, title FROM items WHERE source_id=?", (src.id,))}
            d = diff_items(old, ext.items, old_titles=old_titles)
            if d.changed:
                d.new_text = "\n".join(i.title for i in ext.items)
                if prev is not None and prev["content_blob"]:
                    try:
                        blob = json.loads(prev["content_blob"])
                        d.old_text = "\n".join(i.get("title", "") for i in blob.get("items", []))
                    except Exception:  # noqa: BLE001
                        d.old_text = ""
            return d
        if src.kind == "number":
            old_val = None
            if prev is not None and prev["content_blob"]:
                try:
                    old_val = json.loads(prev["content_blob"]).get("number")
                except Exception:  # noqa: BLE001
                    old_val = None
            return diff_number(old_val, ext.number, src.threshold)
        # text kinds
        old_text = prev["content_text"] if prev is not None and prev["content_text"] else ""
        return diff_text(old_text, ext.text,
                         min_chars=self.cfg.min_chars_changed,
                         similarity_threshold=self.cfg.similarity_threshold)

    # ---- many ----------------------------------------------------------
    def run_once(self, dry: bool = False, only: int | None = None) -> list[Alert]:
        alerts: list[Alert] = []
        self.notices.clear()
        for src in self.state.list_sources():
            if only is not None and src.id != only:
                continue
            if not _is_due(src):
                continue
            try:
                a = self.check_source(src, dry=dry)
            except Exception as e:  # noqa: BLE001
                log.exception("source %s crashed", src.id)
                self.state.update_source(src.id, last_status="crash", last_error=str(e)[:300])
                continue
            if a is not None:
                alerts.append(a)
        return alerts
