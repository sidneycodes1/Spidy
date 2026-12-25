"""Non-destructive probes.

All of these only read public pages. No POST, no fuzzing, no exploitation.
- headers: what the site says about itself (server, framework, cookies, HSTS)
- links:   same-host links found on a page (the crawl frontier)
- paths:   a small list of common public paths (robots.txt, sitemap.xml, feed)
- tech:    read the headers + HTML for fingerprints (WordPress, Next.js, Cloudflare)
"""
from __future__ import annotations

from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

COMMON_PATHS = ("/robots.txt", "/sitemap.xml", "/feed", "/rss.xml", "/security.txt",
                "/.well-known/security.txt", "/api", "/openapi.json")

TECH_SIGNS = {
    "cloudflare": ["cf-ray", "cloudflare"],
    "wordpress": ["wp-content", "wp-json"],
    "next.js": ["__next_data__", "_next/static"],
    "shopify": ["cdn.shopify.com", "shopify"],
    "drupal": ["drupal", "sites/default/files"],
    "nginx": ["nginx"],
    "apache": ["apache"],
    "vercel": ["vercel"],
    "framer": ["framer"],
    "react": ["react"],
    "cloudfront": ["cloudfront"],
}


def headers_of(res) -> dict:
    return {k.lower(): v for k, v in (res.headers or {}).items()}


def extract_links(html: str, base_url: str, same_host: bool = True,
                  limit: int = 60) -> list[str]:
    soup = BeautifulSoup(html or "", "html.parser")
    host = urlparse(base_url).netloc.lower()
    out: list[str] = []
    seen: set[str] = set()
    for a in soup.find_all("a", href=True):
        url = urljoin(base_url, a["href"]).split("#")[0]
        if not url.startswith(("http://", "https://")):
            continue
        if same_host and urlparse(url).netloc.lower() != host:
            continue
        if url in seen:
            continue
        seen.add(url)
        out.append(url)
    return out[:limit]


def detect_tech(status: int, headers: dict, html: str | None) -> list[str]:
    blob = " ".join(f"{k}: {v}" for k, v in headers.items()).lower() + " " + (html or "")[:20000].lower()
    return sorted({name for name, signs in TECH_SIGNS.items() if any(s in blob for s in signs)})


def summarise_headers(headers: dict) -> dict:
    keep = ("server", "x-powered-by", "content-type", "cf-ray", "cf-cache-status",
            "strict-transport-security", "content-security-policy", "set-cookie",
            "x-frame-options", "via", "x-vercel-id", "x-nextjs-cache", "x-generator")
    return {k: headers[k] for k in keep if k in headers}
