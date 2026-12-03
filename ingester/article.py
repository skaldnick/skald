"""Full article text for shortlisted feed entries.

Feed items carry a headline and a one- or two-sentence summary, and drafting
three paragraphs from that made the model pad with its own unsourced context
(confirmed in the 2026-12-03 asian-insurance test runs). So once the model has
shortlisted the day's candidates from their summaries, generator/client.py
fetches each shortlisted article's text here and drafts from that instead.

Polite by design: an honest User-Agent, each site's robots.txt respected, one
request per article, short timeouts. Anything that fails (blocked, paywalled,
too short to be the article, not HTML) returns None and the story is written
from its summary alone, as before."""

import urllib.robotparser
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import requests
import trafilatura

USER_AGENT = "SkaldBot/1.0 (daily news briefing; reads article text for summarisation)"
TIMEOUT = 15
# Below this, the extract is a paywall teaser, cookie notice or navigation, not
# an article; above the cap, extra text is mostly boilerplate and costs tokens.
MIN_CHARS = 500
MAX_CHARS = 8000

_robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}


def _allowed(url: str) -> bool:
    """robots.txt check, cached per host. A robots.txt that can't be read is
    treated as permissive, matching how crawlers conventionally behave."""
    parsed = urlparse(url)
    host = f"{parsed.scheme}://{parsed.netloc}"
    if host not in _robots:
        rp = urllib.robotparser.RobotFileParser()
        try:
            resp = requests.get(f"{host}/robots.txt", headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT)
            if resp.status_code == 200:
                rp.parse(resp.text.splitlines())
            else:
                rp = None  # no robots.txt (404 etc.): nothing disallowed
        except requests.RequestException:
            rp = None
        _robots[host] = rp
    rp = _robots[host]
    return rp is None or rp.can_fetch(USER_AGENT, url)


def fetch_article_text(url: str) -> str | None:
    """The article's main text, or None if it can't be fetched or isn't usable."""
    try:
        if not _allowed(url):
            print(f"  (robots.txt disallows {url})")
            return None
        resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT)
        if resp.status_code != 200 or "html" not in resp.headers.get("Content-Type", ""):
            return None
        text = trafilatura.extract(resp.text, include_comments=False, include_tables=False, url=url)
    except Exception as e:  # network errors, extraction errors: fall back to the summary
        print(f"  (article fetch failed for {url}: {e})")
        return None
    if not text or len(text) < MIN_CHARS:
        return None
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS].rsplit(" ", 1)[0] + " [...]"
    return text


def add_article_text(entries: list[dict]) -> int:
    """Fetch text for each entry in parallel, storing it as entry["text"] when
    usable. Mutates the entries; returns how many got text."""
    # Page sources (ingester/pages.py) already carry the release's text
    with ThreadPoolExecutor(max_workers=6) as pool:
        texts = list(pool.map(lambda e: e.get("text") or fetch_article_text(e["url"]), entries))
    for entry, text in zip(entries, texts):
        if text:
            entry["text"] = text
    return sum(1 for t in texts if t)
