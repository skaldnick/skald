"""News pages as sources, for organisations that publish releases on a web page
with no RSS feed (added 2026-12-03, starting with Guy Carpenter).

A page source in beats/<beat>.yaml looks like:

    - type: page
      url: https://www.example.com/news/            # the listing page
      link_pattern: https://www\\.example\\.com/news/press-releases/.+
      name: Example
      max_links: 10                                 # optional, default 10

The listing is read for links matching `link_pattern` (a regex over the absolute
URL), in page order, so newest first on a normal news page. Each of the first
`max_links` is fetched like an article (ingester/article.py: honest User-Agent,
robots.txt respected) and its title, date and text are taken from the page's
own metadata. A release with no readable date is dropped, since the recency
filter can't judge it, and so is one dated January 1: that's the date the
extractor falls back to when it finds only a year (eg, a copyright line), seen
on Beazley's pages. Only HTML pages work: listings built by JavaScript, and
releases published only as PDFs, can't be read this way.
"""

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import urljoin

import requests
import trafilatura

from ingester.article import MAX_CHARS, TIMEOUT, USER_AGENT, _allowed

DEFAULT_MAX_LINKS = 10


HEADERS = {
    "User-Agent": USER_AGENT,
    # Multilingual sites (eg, AXA XL) otherwise serve some visitors another language
    "Accept-Language": "en",
}


def _get(url: str) -> str | None:
    if not _allowed(url):
        print(f"  (robots.txt disallows {url})")
        return None
    resp = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
    if resp.status_code != 200 or "html" not in resp.headers.get("Content-Type", ""):
        return None
    return resp.text


def _release(url: str, source_name: str) -> dict | None:
    try:
        html = _get(url)
        if not html:
            return None
        doc = trafilatura.bare_extraction(html, url=url, with_metadata=True)
    except Exception as e:
        print(f"  (page source: failed to read {url}: {e})")
        return None
    if doc is None:
        return None
    doc = doc if isinstance(doc, dict) else doc.as_dict()
    try:
        published_dt = datetime.strptime(str(doc.get("date")), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    if (published_dt.month, published_dt.day) == (1, 1):
        return None  # a year-only guess, not the release date
    text = (doc.get("text") or "").strip()
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS].rsplit(" ", 1)[0] + " [...]"
    entry = {
        "source": source_name,
        "title": (doc.get("title") or "").strip(),
        "url": url,
        "summary": (doc.get("description") or text[:300]).strip(),
        "published": published_dt.strftime("%Y-%m-%d"),
        "published_dt": published_dt,
    }
    if text:
        entry["text"] = text  # the release itself, so it needn't be fetched again
    return entry if entry["title"] else None


def fetch_page_source(source: dict) -> list[dict]:
    """Entries for the releases linked from one news page."""
    try:
        html = _get(source["url"])
    except requests.RequestException as e:
        print(f"Error fetching {source['name']}: {e}")
        return []
    if not html:
        return []
    pattern = re.compile(source["link_pattern"])
    links = []
    for href in re.findall(r'href="([^"#]+)"', html):
        url = urljoin(source["url"], href)
        if pattern.fullmatch(url) and url not in links:
            links.append(url)
    links = links[: source.get("max_links", DEFAULT_MAX_LINKS)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        entries = list(pool.map(lambda u: _release(u, source["name"]), links))
    return [e for e in entries if e]
