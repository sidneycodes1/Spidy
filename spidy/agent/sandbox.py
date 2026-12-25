"""Sandbox runner: run the external security tools, isolated, when present.

Two modes:
- "subprocess": runs the tool with a timeout, a scratch working directory,
  a stripped environment and a size-limited output capture. Good enough on a
  CI box where there is no Docker.
- "docker": runs the same tool in a throwaway container, when Docker is
  available and allowed.

Only read-only tools are whitelisted. Missing tools are reported, not
installed silently.
"""
from __future__ import annotations

import logging
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass

log = logging.getLogger("spidy.sandbox")

# tool -> argv builder. Read-only by construction.
TOOLS = {
    "nmap_top": lambda t: ["nmap", "-T4", "--top-ports", "20", "-Pn", t],
    "whatweb": lambda t: ["whatweb", "--no-errors", "--color=never", t],
    "curl_headers": lambda t: ["curl", "-sSI", "--max-time", "15", t],
    # argv list, never a shell string: the target cannot inject a command.
    "openssl_cert": lambda t: ["openssl", "s_client", "-connect", f"{t}:443", "-servername", t],
}

# hostname, IPv4 or IPv6 literal only — no spaces, no shell metacharacters.
_HOST_RE = re.compile(r"^[A-Za-z0-9._:\-\[\]]{1,253}$")


def clean_target(target: str) -> str:
    t = (target or "").strip()
    if not _HOST_RE.match(t) or t.startswith("-"):
        raise ValueError(f"bad scan target: {target!r}")
    return t


@dataclass
class ToolResult:
    tool: str
    ok: bool
    output: str
    error: str = ""
    returncode: int = 0
    seconds: float = 0.0


class Sandbox:
    def __init__(self, mode: str = "subprocess", timeout: int = 30,
                 docker_image: str = "instrumentisto/nmap:latest"):
        self.mode = mode
        self.timeout = timeout
        self.docker_image = docker_image

    def available(self, tool_name: str) -> bool:
        argv = TOOLS.get(tool_name)
        if not argv:
            return False
        exe = argv(["x"])[0]
        if self.mode == "docker":
            return shutil.which("docker") is not None
        return shutil.which(exe) is not None

    def run(self, tool_name: str, target: str) -> ToolResult:
        argv_fn = TOOLS.get(tool_name)
        if not argv_fn:
            return ToolResult(tool_name, False, "", f"unknown tool {tool_name}")
        try:
            target = clean_target(target)
        except ValueError as e:
            return ToolResult(tool_name, False, "", str(e), 2, 0.0)
        argv = argv_fn(target)
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="spidy-sandbox-") as tmp:
            try:
                if self.mode == "docker" and shutil.which("docker"):
                    cmd = ["docker", "run", "--rm", "--network=bridge",
                           "--memory=256m", "--cpus=0.5", "--pids-limit", "128",
                           "--user", "65534:65534", "-v", f"{tmp}:/work:rw", "-w", "/work",
                           self.docker_image, *argv]
                else:
                    cmd = argv
                p = subprocess.run(
                    cmd, capture_output=True, text=True, timeout=self.timeout,
                    input="" if tool_name == "openssl_cert" else None,
                    cwd=tmp, env={"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                                  "HOME": tmp, "LC_ALL": "C"},
                    errors="replace",
                )
                out = (p.stdout or "")[:20000]
                err = (p.stderr or "")[:2000]
                return ToolResult(tool_name, p.returncode == 0, out, err, p.returncode,
                                  round(time.monotonic() - t0, 2))
            except FileNotFoundError:
                return ToolResult(tool_name, False, "",
                                  f"{argv[0]} not installed", 127, 0.0)
            except subprocess.TimeoutExpired:
                return ToolResult(tool_name, False, "",
                                  f"timed out after {self.timeout}s", -1,
                                  round(time.monotonic() - t0, 2))
            except Exception as e:  # noqa: BLE001
                return ToolResult(tool_name, False, "", str(e)[:300], -1,
                                  round(time.monotonic() - t0, 2))
