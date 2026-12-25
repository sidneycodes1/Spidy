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

    # ---- one source ----------------------------------------------------
    def check_source(self, src: Source, dry: bool = False) -> Alert | None:
        recipe = load_recipe(src.recipe)
        res = self.fetcher.render(src.url) if src.render else \
            self.fetcher.get(src.url, src.etag, src.last_modified)

        if res.not_modified:
            self.state.update_source(src.id, last_run=utcnow(), last_status="304",
                                     fail_count=0, last_error=None)
            return None
        if res.status != 200 or res.text is None:
            fails = src.fail_count + 1
            fields = dict(last_run=utcnow(), last_status="error",
                          last_error=res.error or f"HTTP {res.status}", fail_count=fails)
            if fails >= 3:
                fields["paused"] = 1
                log.warning("source %s auto-paused after %s failures", src.id, fails)
            self.state.update_source(src.id, **fields)
            return None

        ext: Extracted = extract(src.kind, res.text, recipe, base_url=res.final_url or src.url)
        self.state.update_source(src.id, last_run=utcnow(), last_status="ok",
                                 fail_count=0, last_error=None,
                                 etag=res.etag, last_modified=res.last_modified)

        prev = self.state.last_snapshot(src.id)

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

        # debounce: the same change is never reported twice
        if diff.change_hash and self.state.recent_diff_seen(src.id, diff.change_hash):
            return None

        if dry:
            s = Summary(headline=(diff.summary_lines() or [diff.snippet or "changed"])[0],
                        summary="(dry run — no LLM)", used_llm=False)
            return Alert(source=src, summary=s, diff=diff, report_id=None, report_url=None)

        # summarise (budgeted)
        today = datetime.now(timezone.utc).date().isoformat()
        summ = None
        if self.cfg.gemini_key and self.state.gemini_calls_today(today) < self.cfg.daily_gemini_budget:
            summ = summarize_change(diff, src.url, src.filter_prompt,
                                    self.cfg.gemini_key, self.cfg.gemini_model)
            if summ.used_llm:
                self.state.bump_gemini(today)
        if summ is None:
            summ = _fallback(diff)

        # report page
        rid = write_report(self.cfg.reports_dir, src.url, summ.headline,
                           summ.summary, diff, utcnow())
        url = self.cfg.report_base_url.rstrip("/") + "/" + rid + ".html"
        self.state.add_alert(src.id, summ.headline, summ.summary,
                             summ.relevant, rid, diff.change_hash or None)
        self.state.add_snapshot(src.id, ext.content_hash, ext.text, ext.blob())
        if src.kind in ("feed", "list"):
            self.state.upsert_items(src.id, ext.items)
            self.state.mark_alerted(src.id, [i.id for i in ext.items])
        return Alert(source=src, summary=summ, diff=diff, report_id=rid, report_url=url)

    def _compute_diff(self, src: Source, ext: Extracted, prev) -> DiffResult:
        if src.kind in ("feed", "list"):
            old = self.state.known_items(src.id)
            d = diff_items(old, ext.items)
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
