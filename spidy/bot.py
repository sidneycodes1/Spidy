"""The Telegram bot: setup conversation + commands + alerts.

Flow (docs/ARCHITECTURE.md §4):
    /start -> ask link -> test-fetch and tell the user what it found
    -> ask frequency -> ask filter prompt -> confirm -> saved.

State lives in the chat table as (step, draft_json), so a half-finished setup
survives between runs on GitHub Actions' 15-minute ticks and expires after
35 minutes of silence (more than one tick, so a slow tick cannot break it).

Commands: /watch <url>  /list  /pause <id>  /resume <id>  /remove <id>
          /status  /help  /cancel  /agent <url>
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

from .config import Config
from .extract import detect_kind, extract
from .fetch import Fetcher
from .notify import Telegram
from .runner import Runner
from .state import State

log = logging.getLogger("spidy.bot")

STEP_TTL = timedelta(minutes=35)

HELP = (
    "/start — set up the bot\n"
    "/watch <link> — add another source\n"
    "/agent <link> — investigate a site (memory, assets, findings)\n"
    "/memory [words] — what the agent remembers\n"
    "/assets — discovered hosts and pages\n"
    "/list — your sources\n"
    "/pause <id> · /resume <id> · /remove <id>\n"
    "/status — what ran, what is due\n"
    "/cancel — stop the current setup"
)


class Bot:
    def __init__(self, cfg: Config, state: State, tg: Telegram | None = None):
        self.cfg = cfg
        self.state = state
        self.tg = tg or Telegram(cfg.telegram_token)
        self.fetcher = Fetcher(cfg)

    # ---- routing -------------------------------------------------------
    def handle(self, chat_id: str, text: str) -> None:
        text = (text or "").strip()
        row = self.state.get_chat(chat_id)
        step = row["step"] if row else None
        draft = json.loads(row["draft"]) if row and row["draft"] else {}

        # a stale setup is dropped
        if row and step:
            try:
                updated = datetime.fromisoformat(row["updated_at"])
                if updated.tzinfo is None:
                    updated = updated.replace(tzinfo=timezone.utc)
                if datetime.now(timezone.utc) - updated > STEP_TTL:
                    step, draft = None, {}
                    self.state.set_chat(chat_id, None, {})
            except Exception:  # noqa: BLE001
                pass

        if text.startswith("/"):
            self._command(chat_id, text)
            return

        if step == "link":
            self._got_link(chat_id, text, draft)
            return
        if step == "interval":
            self._got_interval(chat_id, text, draft)
            return
        if step == "filter":
            self._got_filter(chat_id, text, draft)
            return
        if step == "confirm":
            self._got_confirm(chat_id, text, draft)
            return
        if step == "recipe":
            draft["recipe"] = text.strip() or None
            self.state.set_chat(chat_id, "confirm", draft)
            self.tg.send(chat_id, f"Confirm?\n{self._describe(draft)}\nSend 'yes' to save, anything else to cancel.")
            return
        self.tg.send(chat_id, "Send /start to set up, or /watch <link> to add a source.")

    # ---- commands ------------------------------------------------------
    def _command(self, chat_id: str, text: str) -> None:
        cmd, _, arg = text.partition(" ")
        cmd = cmd.lower().split("@")[0]

        if cmd == "/start":
            self.state.set_chat(chat_id, "link", {"new": True})
            extra = ""
            if not self.cfg.owner_chat_id:
                # first /start claims the bot; put this number in OWNER_CHAT_ID
                first = self.state.get_kv("claim_chat")
                if first in (None, chat_id):
                    self.state.set_kv("claim_chat", chat_id)
                    extra = (f"\n\nYour chat id is {chat_id}. Set it as OWNER_CHAT_ID so only you "
                             "can use me; until then I answer whoever finds me.")
            self.tg.send(chat_id, "Spidy here. I watch sources and tell you when something changes.\n\n"
                                  "First: paste the link you want me to watch." + extra)
            return

        if cmd == "/help":
            self.tg.send(chat_id, HELP)
            return

        if cmd == "/cancel":
            self.state.set_chat(chat_id, None, {})
            self.tg.send(chat_id, "Stopped. Nothing changed.")
            return

        if cmd == "/agent":
            self._agent_cmd(chat_id, arg.strip())
            return

        if cmd == "/memory":
            from .agent.memory import Memory
            mem = Memory(self.state.conn)
            rows = mem.recall(query=arg.strip() or None, limit=10)
            if not rows:
                self.tg.send(chat_id, "Nothing remembered yet. /agent <link>")
            else:
                self.tg.send(chat_id, "\n".join(f"· {r['text'][:180]}" for r in rows))
            return

        if cmd == "/assets":
            from .agent.memory import Memory
            mem = Memory(self.state.conn)
            rows = mem.list_assets(limit=25)
            if not rows:
                self.tg.send(chat_id, "No assets discovered yet. /agent <link>")
            else:
                self.tg.send(chat_id, "\n".join(
                    f"{a['kind']} · {a['status'] or '-'} · {a['url'] or a['host']}" for a in rows))
            return

        if cmd == "/watch":
            if arg.strip():
                self._got_link(chat_id, arg.strip(), {"new": True})
            else:
                self.state.set_chat(chat_id, "link", {"new": True})
                self.tg.send(chat_id, "Paste the link you want me to watch.")
            return

        if cmd == "/list":
            rows = self.state.list_sources()
            if not rows:
                self.tg.send(chat_id, "Nothing yet. /watch <link>")
                return
            lines = [f"{s.id}. {s.url}  ·  every {s.interval_min}m  ·  "
                     f"{'paused' if s.paused else (s.last_status or 'new')}" for s in rows]
            self.tg.send(chat_id, "\n".join(lines))
            return

        if cmd == "/status":
            self.tg.send(chat_id, self._status_text())
            return

        if cmd in ("/pause", "/resume", "/remove"):
            try:
                sid = int(arg.strip())
            except ValueError:
                self.tg.send(chat_id, f"Usage: {cmd} <id>. /list shows the ids")
                return
            if cmd == "/pause":
                self.state.set_paused(sid, True)
                self.tg.send(chat_id, f"Paused {sid}.")
            elif cmd == "/resume":
                self.state.set_paused(sid, False)
                self.tg.send(chat_id, f"Resumed {sid}.")
            else:
                self.state.remove_source(sid)
                self.tg.send(chat_id, f"Removed {sid}.")
            return

        self.tg.send(chat_id, "Unknown command.\n" + HELP)

    def _agent_cmd(self, chat_id: str, url: str) -> None:
        if not url.startswith(("http://", "https://")):
            self.tg.send(chat_id, "Usage: /agent <link> — I investigate it and remember what I find.")
            return
        self.tg.send(chat_id, f"Looking into {url} — I will report what I find.")
        from .agent.orchestrator import Agent
        agent = Agent(self.cfg, self.state.conn,
                      max_intents=self.cfg.agent_max_intents,
                      seconds=self.cfg.agent_seconds)
        rep = agent.investigate(url)
        lines = [f"Done: {rep.intents_done} tasks, {rep.assets} assets, {rep.observations} findings."]
        for r in agent.memory.recall(query=url.split("//")[-1].split("/")[0], limit=6):
            lines.append(f"· {r['text'][:180]}")
        for n in rep.notes:
            lines.append(f"! {n[:200]}")
        self.tg.send(chat_id, "\n".join(lines))

    def _status_text(self) -> str:
        rows = self.state.list_sources()
        if not rows:
            return "No sources."
        lines = [f"{len(rows)} source(s):"]
        for s in rows:
            lines.append(f"{s.id} · {s.url} · last: {s.last_run or 'never'} "
                         f"({s.last_status or '-'}){(' · ' + s.last_error) if s.last_error else ''}")
        return "\n".join(lines)

    # ---- setup conversation -------------------------------------------
    def _got_link(self, chat_id: str, url: str, draft: dict) -> None:
        if not url.lower().startswith(("http://", "https://")):
            self.tg.send(chat_id, "That does not look like a link. It should start with http")
            return
        res = self.fetcher.get(url)
        if res.status != 200 or not res.text:
            self.tg.send(chat_id, f"I could not read that: {res.error or res.status}. Try another link.")
            return
        kind = detect_kind(res.text, url)
        ex = extract(kind, res.text, None, url)
        kind_txt = {
            "feed": f"a feed with {len(ex.items)} entries — the most stable kind of source",
            "list": f"a list page with about {len(ex.items)} items",
            "article": "a single page of text",
        }.get(kind, kind)
        draft.update({"new": True, "url": url, "kind": kind})
        if kind == "list" and not ex.note.startswith("auto") and not ex.items:
            # a list page nobody has a recipe for: ask for one rather than save a dead source
            self.state.set_chat(chat_id, "recipe", draft)
            self.tg.send(chat_id, "I read it as a list page but could not pick out the items — "
                                  "it needs a recipe (recipes/<name>.yaml). Send the recipe name, "
                                  "or 'none' to save it anyway.")
            return
        self.state.set_chat(chat_id, "interval", draft)
        self.tg.send(chat_id, f"Read it: {kind_txt}.\n\nHow often should I check? Send minutes, e.g. 60, "
                              f"or 'default' for {self.cfg.default_interval_min}.")

    def _got_interval(self, chat_id: str, text: str, draft: dict) -> None:
        t = text.strip().lower()
        if t in ("default", ""):
            n = self.cfg.default_interval_min
        else:
            import re
            m = re.match(r"^(\d+(?:\.\d+)?)", t)
            if not m:
                self.tg.send(chat_id, "Send minutes, e.g. 60, or 'default'.")
                return
            n = int(float(m.group(1)))
        n = max(self.cfg.min_interval_min, min(self.cfg.max_interval_min, n))
        draft["interval_min"] = n
        self.state.set_chat(chat_id, "filter", draft)
        self.tg.send(chat_id, f"Every {n} minutes. Now: what should count as worth telling you? "
                              "Send a short description, or 'all' for everything.")

    def _got_filter(self, chat_id: str, text: str, draft: dict) -> None:
        v = text.strip()
        draft["filter_prompt"] = None if v.lower() in ("all", "everything") else v
        self.state.set_chat(chat_id, "confirm", draft)
        self.tg.send(chat_id, f"Confirm?\n{self._describe(draft)}\nSend 'yes' to save, anything else to cancel.")

    def _describe(self, d: dict) -> str:
        return (f"· source: {d.get('url')}\n"
                f"· kind: {d.get('kind')}\n"
                f"· every {d.get('interval_min')} min\n"
                f"· filter: {d.get('filter_prompt') or 'everything'}" +
                (f"\n· recipe: {d['recipe']}" if d.get("recipe") else ""))

    def _got_confirm(self, chat_id: str, text: str, draft: dict) -> None:
        if text.strip().lower() not in ("yes", "y", "ok", "confirm", "save"):
            self.state.set_chat(chat_id, None, {})
            self.tg.send(chat_id, "Cancelled.")
            return
        url = draft.get("url")
        if url and not self.state.get_source_by_url(url):
            recipe = draft.get("recipe")
            if recipe and recipe.lower() == "none":
                recipe = None
            if recipe:
                from .extract import load_recipe
                if not load_recipe(recipe):
                    self.tg.send(chat_id, f"No recipe called {recipe} in recipes/. Send /watch again.")
                    self.state.set_chat(chat_id, None, {})
                    return
            sid = self.state.add_source(
                url, draft.get("kind", "article"), int(draft.get("interval_min", 60)),
                recipe=recipe, render=False, filter_prompt=draft.get("filter_prompt"))
            self.state.set_chat(chat_id, None, {})
            self.tg.send(chat_id, f"Saved as source {sid}. I'll check it every {draft.get('interval_min')} min "
                                  "and message you when something changes.")
        else:
            self.state.set_chat(chat_id, None, {})
            self.tg.send(chat_id, "That link is already on your list.")

    def push_pending(self) -> int:
        """Retry alerts Telegram did not accept on an earlier tick (down, or token not set yet)."""
        owner = self.cfg.owner_chat_id
        if not owner:
            return 0
        sent = 0
        for row in self.state.unsent_alerts(limit=10):
            url = None
            if row["report_id"]:
                url = self.cfg.report_base_url.rstrip("/") + "/" + row["report_id"] + ".html"
            res = self.tg.send_alert(owner, row["headline"] or "", row["summary"] or "", url)
            if res.get("ok"):
                self.state.mark_alert_sent(row["id"])
                sent += 1
            else:
                break  # Telegram still unhappy; leave the rest for next tick
        return sent

    def push_notices(self, notices) -> list[str]:
        """Tell the owner about things that are not a change: paused source, etc."""
        owner = self.cfg.owner_chat_id
        sent: list[str] = []
        for n in notices or []:
            if not owner:
                log.warning("OWNER_CHAT_ID not set — cannot send notice: %s", n)
                continue
            if self.tg.send(owner, n).get("ok"):
                sent.append(n)
        return sent

    # ---- alerts --------------------------------------------------------
    def push_alerts(self, alerts) -> list:
        """Send each alert to the owner and remember it. Returns what was sent."""
        owner = self.cfg.owner_chat_id
        if not owner:
            log.warning("OWNER_CHAT_ID not set — cannot send")
            return []
        sent = []
        try:
            from .agent.orchestrator import Agent
            agent = Agent(self.cfg, self.state.conn)
            agent.fetcher = self.fetcher  # reuse the polite fetcher, no extra client
        except Exception:  # noqa: BLE001
            agent = None
        for a in alerts:
            res = self.tg.send_alert(owner, a.summary.headline, a.summary.summary, a.report_url)
            if res.get("ok"):
                a.delivered = True
                sent.append(a)
                if a.alert_id is not None:
                    self.state.mark_alert_sent(a.alert_id)
                if agent is not None:
                    try:  # every alert becomes a memory the agent can recall later
                        agent.note_change(a.source.url, a.summary.headline,
                                          a.summary.summary, a.summary.relevant)
                    except Exception:  # noqa: BLE001
                        log.exception("note_change failed")
        return sent

    # ---- polling -------------------------------------------------------
    def poll_once(self, poll_timeout: int = 25) -> int:
        """Read and answer pending updates. Returns how many were handled."""
        n = 0
        # the Telegram offset lives in the DB, not in memory: on Actions each tick
        # is a fresh process, and without it old commands replay every 15 minutes.
        saved = self.state.get_kv("tg_offset")
        if saved:
            try:
                self.tg._offset = max(self.tg._offset, int(saved))
            except ValueError:
                pass
        for u in self.tg.updates(poll_timeout=poll_timeout):
            msg = u.get("message") or {}
            chat_id = str((msg.get("chat") or {}).get("id", ""))
            text = msg.get("text", "")
            if not chat_id or not text:
                continue
            if self.cfg.owner_chat_id and chat_id != self.cfg.owner_chat_id:
                continue
            try:
                self.handle(chat_id, text)
            except Exception:  # noqa: BLE001
                log.exception("handle crashed")
                self.tg.send(chat_id, "Something went wrong handling that.")
            n += 1
        if self.tg._offset:
            self.state.set_kv("tg_offset", str(self.tg._offset))
        return n


def run_bot(cfg: Config, state: State) -> None:
    """--loop mode: keep polling until killed. Needs a box that stays on."""
    import time
    bot = Bot(cfg, state)
    runner = Runner(cfg, state, fetcher=bot.fetcher)
    log.info("spidy bot loop started")
    if cfg.owner_chat_id:
        bot.push_pending()
    while True:
        try:
            bot.poll_once(poll_timeout=25)
            alerts = runner.run_once()
            if alerts:
                bot.push_alerts(alerts)
            if runner.notices:
                bot.push_notices(runner.notices)
        except Exception:  # noqa: BLE001
            log.exception("loop error")
            time.sleep(5)
