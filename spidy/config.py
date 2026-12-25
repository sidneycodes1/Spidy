"""Configuration, read from the environment.

No secrets in this file. Everything comes from env vars (or a .env loaded by
the shell / Actions), so the same code runs locally and in CI.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env_int(name: str, default: int) -> int:
    v = os.getenv(name)
    if not v:
        return default
    try:
        return int(v)
    except ValueError:
        return default


@dataclass
class Config:
    telegram_token: str = field(default_factory=lambda: os.getenv("TELEGRAM_BOT_TOKEN", ""))
    owner_chat_id: str = field(default_factory=lambda: os.getenv("OWNER_CHAT_ID", "").strip())
    gemini_key: str = field(default_factory=lambda: os.getenv("GEMINI_API_KEY", ""))
    gemini_model: str = field(default_factory=lambda: os.getenv("GEMINI_MODEL", "gemini-2.0-flash"))

    db_path: Path = field(
        default_factory=lambda: Path(
            os.getenv("SPIDY_DB", str(Path.home() / ".spidy" / "spidy.db"))
        ).expanduser()
    )
    reports_dir: Path = field(
        default_factory=lambda: Path(
            os.getenv("SPIDY_REPORTS", str(Path.home() / ".spidy" / "r"))
        ).expanduser()
    )
    report_base_url: str = field(
        default_factory=lambda: os.getenv(
            "SPIDY_REPORT_BASE_URL", "https://sidneycodes1.github.io/Spidy/r/"
        )
    )

    default_interval_min: int = field(default_factory=lambda: _env_int("SPIDY_DEFAULT_INTERVAL", 60))
    daily_gemini_budget: int = field(default_factory=lambda: _env_int("SPIDY_DAILY_GEMINI_BUDGET", 200))
    min_interval_min: int = 15
    max_interval_min: int = 24 * 60

    # politeness
    request_timeout_s: float = 20.0
    per_host_min_delay_s: float = 5.0
    max_concurrency: int = 4
    max_retries: int = 3
    # SEC EDGAR wants a real contact in the User-Agent; override with
    # SPIDY_USER_AGENT (set it to your own email in production).
    user_agent: str = field(default_factory=lambda: os.getenv(
        "SPIDY_USER_AGENT", "Spidy/0.1 (sidneycodes1 sidney@example.com)"))

    # noise guard defaults (per-source overridable)
    min_chars_changed: int = 40
    similarity_threshold: float = 0.98

    # agent / sandbox
    sandbox_mode: str = field(default_factory=lambda: os.getenv("SPIDY_SANDBOX_MODE", "subprocess"))
    sandbox_timeout: int = field(default_factory=lambda: _env_int("SPIDY_SANDBOX_TIMEOUT", 30))
    agent_max_intents: int = field(default_factory=lambda: _env_int("SPIDY_AGENT_MAX_INTENTS", 40))
    agent_seconds: int = field(default_factory=lambda: _env_int("SPIDY_AGENT_SECONDS", 90))

    def ensure_dirs(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.reports_dir.mkdir(parents=True, exist_ok=True)


def load_config() -> Config:
    return Config()
