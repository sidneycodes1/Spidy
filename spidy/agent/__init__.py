"""Spidy's investigation agent: memory, planner, workers, graphs, sandbox.

The agent is what turns Spidy from "a list of sources that get polled" into
something that remembers what it found, decides what to look at next, and
keeps an inventory of what it has seen. See docs/AGENT.md.

Nothing here is destructive: it reads public pages, records evidence and
writes down what it learned. The "pentest" parts are non-destructive probes
(GET/HEAD, header inspection, common paths, optional nmap when installed).
"""
from .memory import Memory
from .orchestrator import Agent
from .stealth import StealthFetcher

__all__ = ["Agent", "Memory", "StealthFetcher"]
