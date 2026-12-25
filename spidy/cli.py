"""CLI: manual control. No Telegram needed.

    spidy add <url> [--kind feed|list|article|number] [--interval 60] [--filter "..."]
    spidy list
    spidy run [--dry] [--only <id>]
    spidy check <url>          # what would this page be?
    spidy pause <id> / resume <id> / remove <id>
    spidy report <id>          # show last alerts for a source
    spidy bot                  # --loop mode (needs a machine that stays on)
"""
from __future__ import annotations

import argparse
import logging
import sys

from .config import load_config
from .extract import detect_kind, extract
from .fetch import Fetcher
from .runner import Runner
from .state import State

log = logging.getLogger("spidy.cli")


def _print_alert(a, i: int) -> None:
    print(f"\n=== ALERT {i} · source {a.source.id} {a.source.url}")
    print(f"headline: {a.summary.headline}")
    print(f"summary:  {a.summary.summary}")
    print(f"relevant: {a.summary.relevant} · severity: {a.summary.severity} · llm: {a.summary.used_llm}")
    if a.report_url:
        print(f"report:   {a.report_url}")
    d = a.diff
    for ln in d.summary_lines(limit=15):
        print("   ", ln)
    if d.snippet and not d.summary_lines():
        print(d.snippet[:1500])


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="spidy", description="Finance change-watcher")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("add")
    a.add_argument("url")
    a.add_argument("--kind", default=None, choices=["feed", "list", "article", "number"])
    a.add_argument("--interval", type=int, default=None)
    a.add_argument("--filter", dest="filter_prompt", default=None)
    a.add_argument("--threshold", type=float, default=None)
    a.add_argument("--recipe", default=None, help="recipe name from recipes/ (list/number sources)")
    a.add_argument("--render", action="store_true")
    sub.add_parser("list")
    b = sub.add_parser("bot")
    b.add_argument("--once", action="store_true", help="one tick and exit (what Actions runs)")
    r = sub.add_parser("run")
    r.add_argument("--dry", action="store_true")
    r.add_argument("--only", type=int)
    c = sub.add_parser("check")
    c.add_argument("url")
    for name in ("pause", "resume", "remove", "report"):
        s = sub.add_parser(name)
        s.add_argument("id", type=int)

    args = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # URLs carry tokens/keys
    cfg = load_config()
    cfg.ensure_dirs()
    state = State(cfg.db_path)

    if args.cmd == "add":
        kind = args.kind
        if kind is None:
            f = Fetcher(cfg)
            res = f.get(args.url)
            if res.status != 200 or not res.text:
                print(f"could not fetch: {res.error or res.status}")
                return 1
            kind = detect_kind(res.text, args.url)
            print(f"detected kind: {kind}")
        interval = args.interval or cfg.default_interval_min
        if args.recipe:
            from .extract import load_recipe
            if not load_recipe(args.recipe):
                print(f"recipe not found: {args.recipe} — see recipes/")
                return 1
        sid = state.add_source(args.url, kind, interval, args.recipe, args.render,
                               args.filter_prompt, args.threshold)
        print(f"added source {sid}: {args.url} ({kind}, every {interval} min)")
        return 0

    if args.cmd == "list":
        rows = state.list_sources()
        if not rows:
            print("no sources yet — add one with: spidy add <url>")
        for s in rows:
            flag = "paused" if s.paused else (s.last_status or "new")
            print(f"{s.id:>3}  {s.kind:<8} every {s.interval_min:>5}m  [{flag}]  {s.url}")
        return 0

    if args.cmd == "run":
        runner = Runner(cfg, state)
        alerts = runner.run_once(dry=args.dry, only=args.only)
        if not alerts:
            print("nothing changed" + (" (dry)" if args.dry else ""))
        for i, al in enumerate(alerts, 1):
            _print_alert(al, i)
        print(f"\n{len(alerts)} alert(s)" + (" (dry — nothing stored)" if args.dry else ""))
        return 0

    if args.cmd == "check":
        f = Fetcher(cfg)
        res = f.get(args.url)
        if res.status != 200 or not res.text:
            print(f"fetch failed: {res.error or res.status}")
            return 1
        kind = detect_kind(res.text, args.url)
        ex = extract(kind, res.text, None, args.url)
        print(f"kind: {kind} · note: {ex.note} · items: {len(ex.items)} · text chars: {len(ex.text)}")
        for it in ex.items[:10]:
            print("   ", it.title[:90], " ", it.link or "")
        return 0

    if args.cmd in ("pause", "resume"):
        state.set_paused(args.id, args.cmd == "pause")
        print(f"{args.cmd}d {args.id}")
        return 0

    if args.cmd == "remove":
        state.remove_source(args.id)
        print(f"removed {args.id}")
        return 0

    if args.cmd == "report":
        rows = state.conn.execute(
            "SELECT * FROM alerts WHERE source_id=? ORDER BY id DESC LIMIT 5", (args.id,)).fetchall()
        if not rows:
            print("no alerts yet")
        for r in rows:
            print(f"{r['created_at']}  {r['headline']}  ·  {r['summary'][:200]}  ·  report {r['report_id']}")
        return 0

    if args.cmd == "bot":
        if args.once:
            from .cron import main as cron_main
            return cron_main()
        from .bot import run_bot
        run_bot(cfg, state)
        return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
