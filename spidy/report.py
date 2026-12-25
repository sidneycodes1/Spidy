"""Report pages: plain white, black serif text, full detail, random id.

Saved as <reports_dir>/<random-id>.html. What is published is only the report
itself: no watch list, no filter prompt (docs/ARCHITECTURE.md §2.8).
"""
from __future__ import annotations

import html as html_mod
import secrets

from .diff import DiffResult

_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title>
<style>
  body{{background:#fff;color:#111;font:18px/1.7 Georgia,"Times New Roman",serif;max-width:720px;margin:0 auto;padding:48px 24px 96px}}
  h1{{font-size:28px;line-height:1.25;margin:0 0 8px;font-weight:700}}
  .meta{{color:#555;font-size:14px;margin:0 0 28px;font-family:ui-monospace,Menlo,Consolas,monospace}}
  h2{{font-size:18px;margin:36px 0 8px;font-weight:700;border-bottom:1px solid #111;padding-bottom:4px}}
  pre{{white-space:pre-wrap;word-wrap:break-word;font:15px/1.6 ui-monospace,Menlo,Consolas,monospace;background:#f7f7f7;padding:14px 16px;border-left:3px solid #111;margin:0 0 14px}}
  a{{color:#111}}
</style>
</head>
<body>
<h1>{title}</h1>
<p class="meta">{when} &nbsp;·&nbsp; <a href="{source}">{source_host}</a></p>
{summary_html}
<h2>What changed</h2>
<pre>{snippet}</pre>
<h2>Old</h2>
<pre>{old}</pre>
<h2>New</h2>
<pre>{new}</pre>
</body>
</html>
"""


def _esc(s: str) -> str:
    return html_mod.escape(s or "")


def build_report_html(source_url: str, headline: str, summary: str,
                      diff: DiffResult, when: str) -> str:
    from urllib.parse import urlparse
    host = urlparse(source_url).netloc
    summary_html = f"<p>{_esc(summary)}</p>" if summary else ""
    return _PAGE.format(
        title=_esc(headline or "Change report"),
        when=_esc(when),
        source=_esc(source_url),
        source_host=_esc(host),
        summary_html=summary_html,
        snippet=_esc(diff.snippet or "\n".join(diff.summary_lines())),
        old=_esc((diff.old_text or "")[:12000] or "—"),
        new=_esc((diff.new_text or "")[:12000] or "—"),
    )


def write_report(reports_dir, source_url: str, headline: str, summary: str,
                 diff: DiffResult, when: str) -> str:
    """Write the page, return its random id."""
    rid = secrets.token_urlsafe(8)
    reports_dir.mkdir(parents=True, exist_ok=True)
    page = build_report_html(source_url, headline, summary, diff, when)
    (reports_dir / f"{rid}.html").write_text(page, encoding="utf-8")
    return rid
