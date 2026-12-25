"""State: one SQLite file. See docs/ARCHITECTURE.md §3.

Every table is small and boring on purpose. The schema is created on first
open with CREATE TABLE IF NOT EXISTS, so there are no migrations yet.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,                 -- feed | list | article | number
    recipe TEXT,                        -- recipe name, or NULL
    interval_min INTEGER NOT NULL,
    render INTEGER NOT NULL DEFAULT 0,  -- 0/1: JS rendering fallback
    filter_prompt TEXT,
    threshold REAL,                     -- number sources: alert on crossing
    paused INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    last_run TEXT,
    last_status TEXT,
    last_error TEXT,
    fail_count INTEGER NOT NULL DEFAULT 0,
    etag TEXT,
    last_modified TEXT,
    last_diff_hash TEXT
);
CREATE TABLE IF NOT EXISTS snapshots (
    source_id INTEGER NOT NULL,
    fetched_at TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    content_text TEXT,
    content_blob TEXT
);
CREATE INDEX IF NOT EXISTS idx_snapshots_src ON snapshots(source_id, fetched_at);
CREATE TABLE IF NOT EXISTS items (
    source_id INTEGER NOT NULL,
    item_id TEXT NOT NULL,
    title_hash TEXT,
    title TEXT,
    link TEXT,
    first_seen TEXT NOT NULL,
    last_alerted TEXT,
    PRIMARY KEY (source_id, item_id)
);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    headline TEXT,
    summary TEXT,
    matched INTEGER,
    report_id TEXT,
    diff_hash TEXT,
    sent INTEGER NOT NULL DEFAULT 0,   -- 1 once Telegram accepted it
    notified INTEGER NOT NULL DEFAULT 0 -- 1 once the owner was told (or no push channel)
);
CREATE TABLE IF NOT EXISTS budget (
    day TEXT PRIMARY KEY,
    gemini_calls INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS chat (
    chat_id TEXT PRIMARY KEY,
    step TEXT,
    draft TEXT,
    updated_at TEXT
);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha(text: str | bytes) -> str:
    if isinstance(text, str):
        text = text.encode("utf-8", "replace")
    return hashlib.sha256(text).hexdigest()


@dataclass
class Source:
    id: int
    url: str
    kind: str
    recipe: str | None
    interval_min: int
    render: bool
    filter_prompt: str | None
    threshold: float | None
    paused: bool
    created_at: str
    last_run: str | None
    last_status: str | None
    last_error: str | None
    fail_count: int
    etag: str | None
    last_modified: str | None
    last_diff_hash: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Source":
        return cls(
            id=row["id"],
            url=row["url"],
            kind=row["kind"],
            recipe=row["recipe"],
            interval_min=row["interval_min"],
            render=bool(row["render"]),
            filter_prompt=row["filter_prompt"],
            threshold=row["threshold"],
            paused=bool(row["paused"]),
            created_at=row["created_at"],
            last_run=row["last_run"],
            last_status=row["last_status"],
            last_error=row["last_error"],
            fail_count=row["fail_count"],
            etag=row["etag"],
            last_modified=row["last_modified"],
            last_diff_hash=row["last_diff_hash"],
        )


class State:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.conn = sqlite3.connect(str(path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # ---- sources -------------------------------------------------------
    def add_source(
        self,
        url: str,
        kind: str,
        interval_min: int,
        recipe: str | None = None,
        render: bool = False,
        filter_prompt: str | None = None,
        threshold: float | None = None,
    ) -> int:
        cur = self.conn.execute(
            "INSERT INTO sources (url, kind, recipe, interval_min, render, "
            "filter_prompt, threshold, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (url, kind, recipe, interval_min, int(render), filter_prompt,
             threshold, utcnow()),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def get_source(self, source_id: int) -> Source | None:
        row = self.conn.execute("SELECT * FROM sources WHERE id=?", (source_id,)).fetchone()
        return Source.from_row(row) if row else None

    def get_source_by_url(self, url: str) -> Source | None:
        row = self.conn.execute("SELECT * FROM sources WHERE url=?", (url,)).fetchone()
        return Source.from_row(row) if row else None

    def list_sources(self, include_paused: bool = True) -> list[Source]:
        q = "SELECT * FROM sources"
        if not include_paused:
            q += " WHERE paused=0"
        q += " ORDER BY id"
        return [Source.from_row(r) for r in self.conn.execute(q)]

    def update_source(self, source_id: int, **fields: Any) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        vals = list(fields.values()) + [source_id]
        self.conn.execute(f"UPDATE sources SET {cols} WHERE id=?", vals)
        self.conn.commit()

    def set_paused(self, source_id: int, paused: bool) -> None:
        if paused:
            self.update_source(source_id, paused=1)
        else:
            # resuming gives the source a fresh three strikes
            self.update_source(source_id, paused=0, fail_count=0, last_error=None)

    def remove_source(self, source_id: int) -> None:
        self.conn.execute("DELETE FROM sources WHERE id=?", (source_id,))
        self.conn.execute("DELETE FROM items WHERE source_id=?", (source_id,))
        self.conn.execute("DELETE FROM snapshots WHERE source_id=?", (source_id,))
        self.conn.commit()

    # ---- snapshots -----------------------------------------------------
    def last_snapshot(self, source_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM snapshots WHERE source_id=? ORDER BY fetched_at DESC, rowid DESC LIMIT 1",
            (source_id,),
        ).fetchone()

    def add_snapshot(self, source_id: int, content_hash: str, content_text: str | None,
                     content_blob: dict[str, Any] | None = None, keep: int = 3) -> None:
        self.conn.execute(
            "INSERT INTO snapshots (source_id, fetched_at, content_hash, content_text, content_blob) "
            "VALUES (?,?,?,?,?)",
            (source_id, utcnow(), content_hash, content_text,
             json.dumps(content_blob, ensure_ascii=False) if content_blob is not None else None),
        )
        # keep the newest `keep`
        self.conn.execute(
            "DELETE FROM snapshots WHERE source_id=? AND rowid NOT IN ("
            " SELECT rowid FROM snapshots WHERE source_id=? ORDER BY rowid DESC LIMIT ?)",
            (source_id, source_id, keep),
        )
        self.conn.commit()

    # ---- items ---------------------------------------------------------
    def known_items(self, source_id: int) -> dict[str, str | None]:
        return {
            r["item_id"]: r["title_hash"]
            for r in self.conn.execute(
                "SELECT item_id, title_hash FROM items WHERE source_id=?", (source_id,)
            )
        }

    def upsert_items(self, source_id: int, items: Iterable[Any]) -> None:
        now = utcnow()
        for it in items:
            self.conn.execute(
                "INSERT INTO items (source_id, item_id, title_hash, title, link, first_seen) "
                "VALUES (?,?,?,?,?,?) ON CONFLICT(source_id, item_id) DO UPDATE SET "
                "title_hash=excluded.title_hash, title=excluded.title, link=excluded.link",
                (source_id, it.id, it.title_hash, it.title, it.link, now),
            )
        self.conn.commit()

    def mark_alerted(self, source_id: int, item_ids: Iterable[str]) -> None:
        now = utcnow()
        for iid in item_ids:
            self.conn.execute(
                "UPDATE items SET last_alerted=? WHERE source_id=? AND item_id=?",
                (now, source_id, iid),
            )
        self.conn.commit()

    # ---- alerts / budget / chat ----------------------------------------
    def add_alert(self, source_id: int, headline: str, summary: str,
                  matched: bool, report_id: str | None, diff_hash: str | None,
                  sent: int = 0) -> int:
        # sent=1 is for alerts that will never be pushed (off-topic, stored only)
        cur = self.conn.execute(
            "INSERT INTO alerts (source_id, created_at, headline, summary, matched, report_id, "
            "diff_hash, sent) VALUES (?,?,?,?,?,?,?,?)",
            (source_id, utcnow(), headline, summary, int(matched), report_id, diff_hash,
             int(sent)),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def unsent_alerts(self, limit: int = 10) -> list[sqlite3.Row]:
        """Alerts created but never delivered (Telegram was down or unset)."""
        return self.conn.execute(
            "SELECT a.*, s.url AS source_url FROM alerts a JOIN sources s ON s.id=a.source_id "
            "WHERE a.sent=0 ORDER BY a.id LIMIT ?", (limit,)).fetchall()

    def mark_alert_sent(self, alert_id: int) -> None:
        self.conn.execute("UPDATE alerts SET sent=1 WHERE id=?", (alert_id,))
        self.conn.commit()

    def prune_old_alerts(self, keep_days: int = 14) -> None:
        """delivered alerts older than keep_days go, so diff hashes can be reused."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=keep_days)).isoformat(timespec="seconds")
        self.conn.execute("DELETE FROM alerts WHERE sent=1 AND created_at < ?", (cutoff,))
        self.conn.commit()

    def recent_diff_seen(self, source_id: int, diff_hash: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM alerts WHERE source_id=? AND diff_hash=? LIMIT 1",
            (source_id, diff_hash),
        ).fetchone()
        return row is not None

    def gemini_calls_today(self, day: str) -> int:
        row = self.conn.execute("SELECT gemini_calls FROM budget WHERE day=?", (day,)).fetchone()
        return int(row["gemini_calls"]) if row else 0

    def bump_gemini(self, day: str) -> None:
        self.conn.execute(
            "INSERT INTO budget (day, gemini_calls) VALUES (?,1) ON CONFLICT(day) DO UPDATE SET "
            "gemini_calls = gemini_calls + 1",
            (day,),
        )
        self.conn.commit()

    def get_kv(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_kv(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO kv (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value))
        self.conn.commit()

    def get_chat(self, chat_id: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM chat WHERE chat_id=?", (str(chat_id),)).fetchone()

    def set_chat(self, chat_id: str, step: str | None, draft: dict[str, Any] | None) -> None:
        self.conn.execute(
            "INSERT INTO chat (chat_id, step, draft, updated_at) VALUES (?,?,?,?) "
            "ON CONFLICT(chat_id) DO UPDATE SET step=excluded.step, draft=excluded.draft, "
            "updated_at=excluded.updated_at",
            (str(chat_id), step, json.dumps(draft or {}), utcnow()),
        )
        self.conn.commit()
