"""Memory, assets, observations, coverage — the agent's long-term state.

Four graphs/tables in the same SQLite file as the watcher:

  memory(key, kind, text, importance, ...)     what it learned, in words
  assets(id, url, host, kind, first_seen, ...)  discovered infrastructure
  observations(id, asset_id, intent_id, kind, body, created_at)
                                                findings tied to an asset
  coverage(asset_id, ...)                       what was looked at, when

No vector store: recall is keyword + recency + importance, which is enough
for an agent that mostly asks "what do I know about this host" and "what have
I not tried yet".
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Any

from datetime import datetime, timedelta, timezone

from ..state import utcnow

SCHEMA = """
CREATE TABLE IF NOT EXISTS memory (
    key TEXT PRIMARY KEY,
    kind TEXT NOT NULL,            -- fact | finding | note | preference | lesson
    text TEXT NOT NULL,
    importance INTEGER NOT NULL DEFAULT 2,
    source TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    hits INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS assets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT,                       -- path-level asset, nullable for a bare host
    host TEXT NOT NULL,
    kind TEXT NOT NULL,             -- host | page | feed | endpoint | link | api
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    status INTEGER,
    content_type TEXT,
    title TEXT,
    notes TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_assets_url ON assets(url);
CREATE TABLE IF NOT EXISTS observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    asset_id INTEGER,
    intent_id INTEGER,
    kind TEXT NOT NULL,
    body TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS coverage (
    asset_id INTEGER NOT NULL,
    probe TEXT NOT NULL,            -- fetch | headers | paths | links | feed
    last_at TEXT NOT NULL,
    last_status INTEGER,
    tries INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (asset_id, probe)
);
CREATE TABLE IF NOT EXISTS traffic (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    asset_id INTEGER,
    intent_id INTEGER,
    method TEXT NOT NULL,
    url TEXT NOT NULL,
    status INTEGER,
    request_headers TEXT,
    response_headers TEXT,
    body_hash TEXT,
    body_snippet TEXT,
    bytes INTEGER,
    elapsed_ms INTEGER,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS intents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    goal TEXT NOT NULL,
    target TEXT,
    kind TEXT NOT NULL,             -- fetch | crawl | headers | paths | feed | summarise
    priority INTEGER NOT NULL DEFAULT 2,
    status TEXT NOT NULL DEFAULT 'queued',   -- queued | running | done | failed | skipped
    depth INTEGER NOT NULL DEFAULT 0,
    parent INTEGER,
    attempts INTEGER NOT NULL DEFAULT 0,
    result TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_intents_status ON intents(status, priority);
"""


@dataclass
class Intent:
    id: int
    goal: str
    target: str | None
    kind: str
    priority: int
    status: str
    depth: int
    parent: int | None
    attempts: int
    result: str | None

    @classmethod
    def row(cls, r: sqlite3.Row) -> "Intent":
        return cls(r["id"], r["goal"], r["target"], r["kind"], r["priority"],
                   r["status"], r["depth"], r["parent"], r["attempts"], r["result"])


class Memory:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    # ---- memory: what it learned, in words -----------------------------
    def remember(self, key: str, kind: str, text: str, importance: int = 2,
                 source: str | None = None) -> None:
        now = utcnow()
        self.conn.execute(
            "INSERT INTO memory (key, kind, text, importance, source, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET kind=excluded.kind, "
            "text=excluded.text, importance=excluded.importance, updated_at=excluded.updated_at",
            (key, kind, text[:4000], int(importance), source, now, now),
        )
        self.conn.commit()

    def forget(self, key: str) -> None:
        self.conn.execute("DELETE FROM memory WHERE key=?", (key,))
        self.conn.commit()

    def recall(self, query: str | None = None, kind: str | None = None,
               limit: int = 10) -> list[sqlite3.Row]:
        """Keyword recall ranked by importance then recency."""
        sql = "SELECT * FROM memory WHERE 1=1"
        args: list[Any] = []
        if kind:
            sql += " AND kind=?"
            args.append(kind)
        if query:
            words = [w for w in query.lower().split() if len(w) > 2][:6]
            if words:
                sql += " AND (" + " OR ".join("lower(text) LIKE ? OR lower(key) LIKE ?" for _ in words) + ")"
                for w in words:
                    args += [f"%{w}%", f"%{w}%"]
        sql += " ORDER BY importance DESC, updated_at DESC LIMIT ?"
        args.append(limit)
        rows = self.conn.execute(sql, args).fetchall()
        for r in rows:
            self.conn.execute("UPDATE memory SET hits=hits+1 WHERE key=?", (r["key"],))
        self.conn.commit()
        return rows

    # ---- assets: discovered infrastructure -----------------------------
    def ensure_asset(self, url: str | None, host: str, kind: str,
                     status: int | None = None, content_type: str | None = None,
                     title: str | None = None, notes: str | None = None) -> int:
        now = utcnow()
        if url:
            row = self.conn.execute("SELECT id FROM assets WHERE url=?", (url,)).fetchone()
            if row:
                self.conn.execute(
                    "UPDATE assets SET last_seen=?, status=COALESCE(?, status), "
                    "content_type=COALESCE(?, content_type), title=COALESCE(?, title), "
                    "notes=COALESCE(?, notes) WHERE id=?",
                    (now, status, content_type, title, notes, row["id"]),
                )
                self.conn.commit()
                return int(row["id"])
        cur = self.conn.execute(
            "INSERT INTO assets (url, host, kind, first_seen, last_seen, status, content_type, title, notes) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (url, host, kind, now, now, status, content_type, title, notes),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def asset_count(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0])

    def list_assets(self, kind: str | None = None, limit: int = 100) -> list[sqlite3.Row]:
        if kind:
            return self.conn.execute(
                "SELECT * FROM assets WHERE kind=? ORDER BY id DESC LIMIT ?", (kind, limit)
            ).fetchall()
        return self.conn.execute(
            "SELECT * FROM assets ORDER BY id DESC LIMIT ?", (limit,)).fetchall()

    # ---- observations: findings ---------------------------------------
    def observe(self, asset_id: int | None, intent_id: int | None,
                kind: str, body: str | dict) -> None:
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        self.conn.execute(
            "INSERT INTO observations (asset_id, intent_id, kind, body, created_at) VALUES (?,?,?,?,?)",
            (asset_id, intent_id, kind, (body or "")[:8000], utcnow()),
        )
        self.conn.commit()

    def observations_for(self, asset_id: int, limit: int = 20) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM observations WHERE asset_id=? ORDER BY id DESC LIMIT ?",
            (asset_id, limit)).fetchall()

    # ---- coverage ------------------------------------------------------
    def mark_coverage(self, asset_id: int, probe: str, status: int | None) -> None:
        now = utcnow()
        self.conn.execute(
            "INSERT INTO coverage (asset_id, probe, last_at, last_status, tries) VALUES (?,?,?,?,1) "
            "ON CONFLICT(asset_id, probe) DO UPDATE SET last_at=excluded.last_at, "
            "last_status=excluded.last_status, tries=tries+1",
            (asset_id, probe, now, status),
        )
        self.conn.commit()

    def is_covered(self, asset_id: int, probe: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM coverage WHERE asset_id=? AND probe=?", (asset_id, probe)
        ).fetchone() is not None

    def coverage_gaps(self, probes: tuple[str, ...] = ("fetch", "headers", "links"),
                      limit: int = 20) -> list[dict]:
        """Assets with probes not yet tried. This is what the planner feeds on."""
        gaps = []
        for a in self.conn.execute("SELECT * FROM assets ORDER BY id LIMIT 500").fetchall():
            done = {r["probe"] for r in self.conn.execute(
                "SELECT probe FROM coverage WHERE asset_id=?", (a["id"],))}
            missing = [p for p in probes if p not in done]
            if missing:
                gaps.append({"asset": a, "missing": missing})
            if len(gaps) >= limit:
                break
        return gaps

    # ---- traffic -------------------------------------------------------
    def record_traffic(self, asset_id: int | None, intent_id: int | None, method: str,
                       url: str, status: int | None, request_headers: dict,
                       response_headers: dict, body: str | None,
                       elapsed_ms: int | None = None) -> None:
        import hashlib
        snippet = (body or "")[:2000]
        h = hashlib.sha256((body or "").encode("utf-8", "replace")).hexdigest()[:40]
        self.conn.execute(
            "INSERT INTO traffic (asset_id, intent_id, method, url, status, request_headers, "
            "response_headers, body_hash, body_snippet, bytes, elapsed_ms, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (asset_id, intent_id, method, url, status,
             json.dumps({k.lower(): v for k, v in (request_headers or {}).items()})[:4000],
             json.dumps({k.lower(): v for k, v in (response_headers or {}).items()})[:4000],
             h, snippet, len(body or ""), elapsed_ms, utcnow()),
        )
        self.conn.commit()

    def traffic_count(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM traffic").fetchone()[0])

    # ---- intents: the queue -------------------------------------------
    def add_intent(self, goal: str, target: str | None, kind: str, priority: int = 2,
                   depth: int = 0, parent: int | None = None) -> int:
        # the same goal on the same target is queued once
        row = self.conn.execute(
            "SELECT id FROM intents WHERE goal=? AND target=? AND status IN ('queued','running')",
            (goal, target)).fetchone()
        if row:
            return int(row["id"])
        cur = self.conn.execute(
            "INSERT INTO intents (goal, target, kind, priority, depth, parent, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (goal, target, kind, priority, depth, parent, utcnow()),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def reclaim_running(self, older_than_min: int = 10) -> int:
        cur = self.conn.execute(
            "UPDATE intents SET status='queued', started_at=NULL "
            "WHERE status='running' AND (started_at IS NULL OR started_at < ?)",
            ((datetime.now(timezone.utc) - timedelta(minutes=older_than_min))
             .isoformat(timespec="seconds"),))
        self.conn.commit()
        return cur.rowcount or 0

    def next_intent(self) -> Intent | None:
        row = self.conn.execute(
            "SELECT * FROM intents WHERE status='queued' ORDER BY priority DESC, id LIMIT 1"
        ).fetchone()
        if row:
            self.conn.execute("UPDATE intents SET status='running', started_at=?, "
                              "attempts=attempts+1 WHERE id=?", (utcnow(), row["id"]))
            self.conn.commit()
            row = self.conn.execute("SELECT * FROM intents WHERE id=?", (row["id"],)).fetchone()
        return Intent.row(row) if row else None

    def finish_intent(self, intent_id: int, status: str, result: str | None = None) -> None:
        self.conn.execute(
            "UPDATE intents SET status=?, result=?, finished_at=? WHERE id=?",
            (status, (result or "")[:500], utcnow(), intent_id),
        )
        self.conn.commit()

    def intent_counts(self) -> dict[str, int]:
        return {r["status"]: r["n"] for r in self.conn.execute(
            "SELECT status, COUNT(*) n FROM intents GROUP BY status")}
