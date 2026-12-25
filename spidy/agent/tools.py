"""Wire the sandbox into the agent: a 'scan' step.

Kept apart from workers.py so the agent still runs with zero external tools;
`nmap`/`whatweb` are used only when they are installed and the user asks for
a scan. Everything runs read-only and answers with text.
"""
from __future__ import annotations

from .sandbox import Sandbox


def scan_host(agent, host: str, tools: tuple[str, ...] = ("curl_headers", "whatweb", "nmap_top")) -> str:
    """Run the read-only tools against one host, store all output as observations."""
    box = Sandbox(mode=getattr(agent.cfg, "sandbox_mode", "subprocess"),
                  timeout=getattr(agent.cfg, "sandbox_timeout", 30))
    lines: list[str] = []
    for t in tools:
        if not box.available(t):
            lines.append(f"{t}: not installed, skipped")
            continue
        res = box.run(t, host)
        body = res.output.strip() or res.error.strip()
        agent.memory.observe(None, None, f"tool:{t}", body[:4000] or "no output")
        if res.ok and body:
            from urllib.parse import urlparse  # noqa: F401
            a_id = agent.memory.ensure_asset(f"https://{host}", host, "host")
            agent.memory.observe(a_id, None, f"tool:{t}", body[:4000])
            agent.memory.remember(f"scan:{host}:{t}", "finding",
                                  f"{t} on {host}: {body[:400]}", importance=2, source=host)
        lines.append(f"{t}: {'ok' if res.ok else 'failed'} ({res.seconds}s) {body[:200]}")
    return "\n".join(lines)
