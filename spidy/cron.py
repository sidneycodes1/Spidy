"""GitHub Actions entry point: `python -m spidy.cron`

Runs once: answers any waiting Telegram messages for a few seconds, runs the
pipeline on what is due, sends alerts to the owner.
"""
from __future__ import annotations

import logging
import sys
import time

from .bot import Bot
from .config import load_config
from .notify import Telegram
from .runner import Runner
from .state import State


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    log = logging.getLogger("spidy.cron")
    cfg = load_config()
    cfg.ensure_dirs()
    state = State(cfg.db_path)
    tg = Telegram(cfg.telegram_token) if cfg.telegram_token else None
    bot = Bot(cfg, state, tg) if tg else None

    # long-poll briefly for setup messages so the bot feels alive
    if bot and cfg.owner_chat_id:
        end = time.monotonic() + 20
        while time.monotonic() < end:
            n = bot.poll_once(poll_timeout=3)
            if n == 0:
                break
    elif bot:
        # first run, no owner yet: say hello to whoever writes /start
        bot.poll_once(poll_timeout=0)

    runner = Runner(cfg, state, fetcher=bot.fetcher if bot else None)
    alerts = runner.run_once()
    if bot and alerts:
        bot.push_alerts(alerts)
    log.info("ran: %d alert(s)", len(alerts))
    return 0


if __name__ == "__main__":
    sys.exit(main())
