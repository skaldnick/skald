"""Source tracing: find the original publication behind a trade-press story.

Trade titles often report something an organisation published first: a broker's
pricing report, a rating agency's outlook, a regulator's notice, a company's
press release. Drafting from the trade story alone goes wrong in two ways,
both seen in the 2026-12-03 Asian Insurance draft:

- Attribution. The Business Insurance page was paywalled, so the story was
  written from a one-line snippet. A style rule asks for a finding's source to
  be named in the headline, and the only name available was the outlet's, so
  the draft announced a "Business Insurance survey". The figures were Aon's.
- Recency. The snippet was dated that day, but Aon had published the report on
  November 16. It was the same report the checker had just rejected as stale,
  back under another outlet's name.

So each shortlisted entry gets one search call (Haiku + web_search) that asks
whether it reports someone else's publication and, if so, finds it. The
original is stored on the entry as entry["original"] and fetched like any
article: the drafting prompt shows it, its link is added to the story's
sources (generator/client.py _build_source_links), and an original older than
verify.STALE_DAYS takes the entry out of the running. Nothing here blocks
generation: a failed or inconclusive trace leaves the entry as it was.
"""

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from urllib.parse import urlparse

import anthropic

from generator import beats
from generator.client import log_cache_usage, response_text, web_search_tool
from generator.verify import EFFORT, MAX_TOKENS, MODEL, STALE_DAYS
from ingester.article import fetch_article_text

MAX_SEARCHES = 3
MAX_ATTEMPTS = 2
RETRY_BACKOFF_SECONDS = 5
WORKERS = 4
# Of the trade story's own text, enough to see whose report or release it's about
EXCERPT_CHARS = 3000

SYSTEM_PROMPT = """You trace news stories back to their original source.

You will be given a news item from a trade publication. Decide whether the news it
reports was first published by someone else: a company's press release or results
statement, a broker's or rating agency's report, a regulator's notice or consultation,
a court or stock-exchange filing, a government announcement. If so, search for that
original publication.

Rules:
- The original must be the source of the specific news this item reports, not of
  background it mentions. If the item reports a new development (a go-live, an approval,
  a completed deal) that follows an earlier announcement, the original is the source of
  the new development.
- Only give a URL that your search actually surfaced, and only the specific page of
  the original (never a homepage, newsroom index or search page). Prefer the originating
  organisation's own site; a newswire carrying its press release (eg, PR Newswire,
  Business Wire, Media OutReach) is acceptable. Another news outlet's write-up is NOT an
  original, however early it was published.
- If the item is the publication's own reporting (an interview, an exclusive, its own
  data or survey, a journalist's analysis), answer with "is_secondary": false.
- If the item reports someone else's publication but you can't find it, still name the
  originator and kind, with "url": null.
- "published" is the date the original was first published, as YYYY-MM-DD, taken from
  the page or search result. Use null if you can't tell; never guess.

Respond with ONLY a single JSON object as your final message, no code fences:
{"is_secondary": true, "originator": "Aon", "kind": "report", "title": "...",
 "url": "https://...", "published": "2026-11-16", "confident": true}

"confident" is true only when you found the original (or a search result clearly
describing it) and are sure it is the source of this item's news, with matching
figures, names or quotes."""


def _user_prompt(entry: dict) -> str:
    text = (entry.get("text") or "")[:EXCERPT_CHARS]
    return (
        f"Today is {date.today():%B %-d, %Y}.\n\n"
        f"Publication: {entry['source']}\nTitle: {entry['title']}\nURL: {entry['url']}\n"
        f"Published: {entry.get('published', '')}\nSummary: {entry.get('summary', '')}"
        + (f"\n\nArticle text (excerpt):\n{text}" if text else "\n\nArticle text: unavailable")
    )


def _parse(text: str) -> dict | None:
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _published(value) -> date | None:
    try:
        return datetime.strptime(str(value), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def trace_entry(entry: dict, beat_name: str, client: anthropic.Anthropic) -> dict | None:
    """Find the original publication behind one entry. Returns the `original`
    dict (originator, kind, title, url, published, confident, text), or None
    when the entry is the publication's own reporting or the trace failed."""
    for attempt in range(MAX_ATTEMPTS):
        try:
            message = client.messages.create(
                model=MODEL,
                max_tokens=MAX_TOKENS,
                output_config={"effort": EFFORT},
                system=SYSTEM_PROMPT,
                tools=[web_search_tool(beat_name, MAX_SEARCHES)],
                messages=[{"role": "user", "content": _user_prompt(entry)}],
            )
            text = response_text(message)
            break
        except Exception as e:
            if attempt == MAX_ATTEMPTS - 1:
                print(f"  (trace failed for {entry['url']}: {e})")
                return None
            time.sleep(RETRY_BACKOFF_SECONDS)
    log_cache_usage("trace", message)
    data = _parse(text)
    if not data or not data.get("is_secondary") or not data.get("originator"):
        return None

    url = data.get("url") or None
    # A link back to the item itself, to an excluded site, or to a homepage
    # (the first live test returned https://www.aon.com/ for Aon's report) is
    # no original: keep the originator and date, drop the link
    if url and (url.rstrip("/") == entry["url"].rstrip("/")
                or urlparse(url).path.strip("/") == ""
                or beats.is_excluded(url, beats.excluded_domains(beat_name))):
        url = None
    original = {
        "originator": str(data["originator"]).strip(),
        "kind": str(data.get("kind") or "publication").strip(),
        "title": str(data.get("title") or "").strip(),
        "url": url,
        "published": data.get("published") if _published(data.get("published")) else None,
        # The model's own judgement that this is the item's source. Without a
        # link it's still used for staleness, never for a citation
        "confident": bool(data.get("confident")),
    }
    if url:
        text = fetch_article_text(url)
        if text:
            original["text"] = text
    return original


def is_stale(entry: dict, today: date | None = None) -> bool:
    """True when the entry confidently traces to an original published more than
    verify.STALE_DAYS ago: the trade story is a late write-up of old news."""
    original = entry.get("original") or {}
    published = _published(original.get("published"))
    if not (original.get("confident") and published):
        return False
    return ((today or date.today()) - published).days > STALE_DAYS


def describe(original: dict) -> str:
    """One line naming the original, for logs, prompts and fix instructions."""
    when = f", published {original['published']}" if original.get("published") else ""
    return f"{original['originator']} {original['kind']}{when}"


def trace_entries(entries: list[dict], beat_name: str, client: anthropic.Anthropic | None = None) -> int:
    """Trace each entry in parallel, storing what's found as entry["original"]
    and marking a confidently stale one with entry["original_stale"]. Mutates
    the entries; returns how many were traced to an original."""
    client = client or anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
    todo = [e for e in entries if "original" not in e]
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        results = list(pool.map(lambda e: trace_entry(e, beat_name, client), todo))
    found = 0
    for entry, original in zip(todo, results):
        entry["original"] = original  # None too, so an entry is never traced twice
        if not original:
            continue
        found += 1
        entry["original_stale"] = is_stale(entry)
        link = original["url"] or "no link found"
        flag = " — STALE, dropped" if entry["original_stale"] else ""
        print(f"  Traced {entry['title'][:60]!r} to {describe(original)} ({link}){flag}")
    return found
