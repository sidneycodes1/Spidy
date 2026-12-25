"""Entry point: `python -m spidy.agent <command>`."""
from __future__ import annotations

import argparse
import logging
import sys

from ..config import load_config
from ..state import State
from .memory import Memory
from .orchestrator import Agent
from .stealth import StealthFetcher
from .tools import scan_host


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="spidy.agent", description="Spidy investigation agent")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    inv = sub.add_parser("investigate")
    inv.add_argument("target")
    inv.add_argument("--goal", default=None)
    inv.add_argument("--depth", type=int, default=2)
    inv.add_argument("--max-intents", type=int, default=40)
    inv.add_argument("--seconds", type=float, default=90.0)
    inv.add_argument("--llm", action="store_true", help="let Gemini choose among open intents")

    sub.add_parser("memory")
    sub.add_parser("assets")
    sub.add_parser("coverage")
    sub.add_parser("status")

    sc = sub.add_parser("scan")
    sc.add_argument("host")
    sc.add_argument("--tools", default="curl_headers,whatweb,nmap_top")
    sc.add_argument("--mode", default="subprocess", choices=["subprocess", "docker"])

    fb = sub.add_parser("fetch")
    fb.add_argument("url")
    fb.add_argument("--browser", action="store_true")

    args = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # URLs carry tokens/keys
    cfg = load_config()
    cfg.ensure_dirs()
    state = State(cfg.db_path)
    mem = Memory(state.conn)

    if args.cmd == "investigate":
        agent = Agent(cfg, state.conn, max_depth=args.depth,
                      max_intents=args.max_intents, seconds=args.seconds)
        rep = agent.investigate(args.target, goal=args.goal, use_llm_choice=args.llm)
        print(f"target: {rep.target}")
        print(f"intents done: {rep.intents_done}, failed: {rep.intents_failed}")
        print(f"assets: {rep.assets}, observations: {rep.observations}")
        print(f"stopped: {rep.stopped}")
        for n in rep.notes:
            print("  -", n)
        print("\nwhat it remembers:")
        for r in mem.recall(limit=12):
            print(f"  [{r['kind']}] {r['text'][:160]}")
        print("\nassets:")
        for a in mem.list_assets(limit=20):
            print(f"  {a['kind']:<8} {a['status'] or ''}  {a['url'] or a['host']}")
        return 0

    if args.cmd == "memory":
        rows = mem.recall(limit=50)
        if not rows:
            print("nothing remembered yet")
        for r in rows:
            print(f"[{r['kind']:<10}] imp {r['importance']}  {r['text'][:200]}")
        return 0

    if args.cmd == "assets":
        for a in mem.list_assets(limit=100):
            print(f"{a['id']:>4}  {a['kind']:<9} {a['status'] or '':>4}  {a['url'] or a['host']}")
        return 0

    if args.cmd == "coverage":
        gaps = mem.coverage_gaps(limit=50)
        if not gaps:
            print("no coverage gaps (or nothing discovered yet)")
        for g in gaps:
            a = g["asset"]
            print(f"{a['url'] or a['host']}  missing: {', '.join(g['missing'])}")
        return 0

    if args.cmd == "status":
        print("intents:", mem.intent_counts())
        print("assets:", mem.asset_count())
        print("traffic records:", mem.traffic_count())
        print("memories:", mem.conn.execute("SELECT COUNT(*) FROM memory").fetchone()[0])
        print("observations:", mem.conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0])
        return 0

    if args.cmd == "scan":
        agent = Agent(cfg, state.conn)
        cfg.sandbox_mode = args.mode
        print(scan_host(agent, args.host, tuple(args.tools.split(","))))
        return 0

    if args.cmd == "fetch":
        f = StealthFetcher(cfg)
        res = f.fetch(args.url, force_browser=args.browser)
        print(f"status: {res.status}  used: {res.used}  blocked: {res.blocked}  {res.elapsed_ms}ms")
        print(f"final: {res.url}")
        print((res.text or res.note or "")[:1500])
        return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
