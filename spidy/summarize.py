"""Gemini: writes about a change. Never decides whether something changed.

One call per real change. Returns {relevant, headline, summary, severity}.
If Gemini is unavailable / rate-limited / over budget, we return a raw-diff
fallback so a change is never lost. See docs/ARCHITECTURE.md §2.7.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass

import httpx

log = logging.getLogger("spidy.summarize")

ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


@dataclass
class Summary:
    headline: str
    summary: str            # 2-3 short lines, newline separated
    relevant: bool = True
    severity: int = 2
    used_llm: bool = False


def _fallback(diff) -> Summary:
    """No LLM needed: first changed line as the headline, raw diff as the summary."""
    first = ""
    lines = diff.summary_lines()
    if lines:
        first = lines[0].lstrip("+~ ").strip()
    elif diff.snippet:
        first = diff.snippet.splitlines()[0].lstrip("-+ ").strip()
    headline = (first or "Something changed")[:120]
    summary = "\n".join(l[:200] for l in lines[:3]) or (diff.snippet or "")[:300]
    return Summary(headline=headline, summary=summary, used_llm=False)


def _parse(resp_text: str) -> dict | None:
    """Gemini sometimes wraps JSON in prose or fences. Salvage it."""
    m = re.search(r"\{.*\}", resp_text, re.DOTALL)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return None


def summarize_change(diff, source_url: str, filter_prompt: str | None,
                     api_key: str, model: str,
                     timeout: float = 30.0) -> Summary:
    if not api_key:
        return _fallback(diff)

    changed = "\n".join(diff.summary_lines(limit=30)) or diff.snippet or ""
    chunk_old = (diff.old_text or "")[:2500]
    chunk_new = (diff.new_text or "")[:2500]
    prompt = (
        "You are writing a short alert for a finance watcher. A source changed. "
        "Return ONLY JSON: {\"relevant\": true|false, \"headline\": \"...\", "
        "\"summary\": \"line1\\nline2\\nline3\", \"severity\": 1|2|3}.\n"
        f"Source: {source_url}\n"
        f"User's interest filter: {filter_prompt or 'anything financial that matters'}\n"
        "Is this change relevant to the filter? Be strict: irrelevant -> relevant=false.\n"
        "Headline: max 90 chars, factual, plain. Summary: at most 3 short lines. "
        "severity: 1 minor, 2 notable, 3 major.\n"
        "--- CHANGED LINES ---\n" + changed +
        "\n--- OLD (excerpt) ---\n" + chunk_old +
        "\n--- NEW (excerpt) ---\n" + chunk_new
    )
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": 400,
                             "responseMimeType": "application/json"},
    }
    try:
        r = httpx.post(
            ENDPOINT.format(model=model),
            params={"key": api_key},
            json=body,
            timeout=timeout,
        )
        if r.status_code != 200:
            log.warning("gemini HTTP %s: %s", r.status_code, r.text[:300])
            return _fallback(diff)
        data = r.json()
        text = data["candidates"][0]["content"]["parts"][0]["text"]
        parsed = _parse(text)
        if not parsed:
            return _fallback(diff)
        return Summary(
            headline=str(parsed.get("headline", "Something changed"))[:160],
            summary=str(parsed.get("summary", ""))[:600],
            relevant=bool(parsed.get("relevant", True)),
            severity=int(parsed.get("severity", 2) or 2),
            used_llm=True,
        )
    except Exception as e:  # noqa: BLE001
        log.warning("gemini failed: %s", e)
        return _fallback(diff)
