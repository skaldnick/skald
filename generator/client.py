import json
import os
import re
import time
import yaml
from datetime import datetime, timedelta
from pathlib import Path

import anthropic
from dotenv import load_dotenv

from generator import beats
from ingester.fetcher import filter_already_covered

load_dotenv(Path(__file__).parent.parent / ".env", override=True)

ROOT = Path(__file__).parent.parent
MODEL = "claude-opus-5-5"
# Opus 5.5 always thinks (it can't be turned off), and thinking tokens count
# against max_tokens, so every Opus call gets the same generous cap. Effort is
# the only depth control (the model's default is medium). Every Opus call uses
# the same level, since they share the cached house-style system block.
MAX_TOKENS = 16000
OPUS_EFFORT = "high"
# Server-side fallback: if Opus 5.5 declines a request (stop_reason "refusal"),
# the API re-runs it on another model inside the same call. Passed as raw
# header/body so it works on any installed SDK version.
OPUS_FALLBACK = {
    "extra_headers": {"anthropic-beta": "server-side-fallback-2026-07-01"},
    "extra_body": {"fallbacks": "default"},
}
MAX_PARSE_ATTEMPTS = 3
# Candidates the model shortlists from headlines and summaries before their full
# text is fetched. Comfortably more than the 3-5 stories a briefing uses, so the
# drafting call can still drop one whose full text turns out weak, and the
# leftovers (with text) are the best candidates for revise.py's replacements.
SHORTLIST_SIZE = 8
RETRY_BACKOFF_SECONDS = 5


def load_prompts(beat_name: str) -> tuple[str, str]:
    """Load system and story prompts for a beat. Returns (system, story)."""
    prompts_dir = beats.local(beats.prompts_dir(beat_name))
    with open(prompts_dir / "system.yaml") as f:
        system = yaml.safe_load(f)
    with open(prompts_dir / "story.yaml") as f:
        story = yaml.safe_load(f)
    return system, story


def load_style_rules(beat_name: str) -> list[dict]:
    """Core style rules then the beat's house rules, each tagged with its layer
    (see generator/style_rules.py)."""
    from generator import style_rules

    return style_rules.load(beat_name)


def load_recently_covered(beat_name: str) -> list[dict]:
    """Load all previously covered stories. Aggregators resurface old stories with
    fresh publish dates, so a duplicate can be months old — there's no safe recency
    cutoff for this check, and the file is small enough to inject in full."""
    path = beats.local(beats.recently_covered(beat_name))
    if not path.exists():
        return []
    raw = yaml.safe_load(path.read_text())
    return [e for e in (raw or []) if isinstance(e, dict)]


def load_recently_rejected(beat_name: str, days: int = 28) -> list[dict]:
    """Load editorially rejected stories within the last N days.

    Deliberately asymmetric with load_recently_covered's no-cutoff: a covered
    story stays covered forever (aggregators resurface old stories under fresh
    dates), but a rejection is a time-bound judgment — "not newsworthy that
    day" — and the same subject can legitimately become newsworthy again, so
    rejections age out after N days."""
    path = beats.local(beats.recently_rejected(beat_name))
    if not path.exists():
        return []
    raw = yaml.safe_load(path.read_text())
    entries = [e for e in (raw or []) if isinstance(e, dict)]
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    return [e for e in entries if e["date"] >= cutoff]


# The dynamic-filtering web search version: the model filters results in code
# before they enter its context, which cuts the input tokens search results cost.
WEB_SEARCH_TYPE = "web_search_20260318"


def response_text(message) -> str:
    """The text of a response. 5.5 models think by default, so a response can
    open with a thinking block (and web search adds tool blocks): only text
    blocks are the answer. A declined request raises, so each caller's existing
    failure path handles it instead of parsing an empty string."""
    if message.stop_reason == "refusal":
        details = getattr(message, "stop_details", None)
        category = getattr(details, "category", None) if details else None
        raise RuntimeError(f"Model declined the request (refusal, category {category})")
    return "".join(b.text for b in message.content if getattr(b, "type", None) == "text")


def web_search_tool(beat_name: str, max_uses: int | None = None) -> dict:
    """The web_search server tool, with the beat's excluded domains blocked so a
    fact-check or replacement search can never surface them."""
    tool = {"type": WEB_SEARCH_TYPE, "name": "web_search"}
    if max_uses:
        tool["max_uses"] = max_uses
    blocked = beats.excluded_domains(beat_name)
    if blocked:
        tool["blocked_domains"] = blocked
    return tool


def cached_block(text: str) -> dict:
    """A system text block marked as a prompt-cache breakpoint. Caching is a
    prefix match, so whatever precedes this marker must be byte-identical
    across calls for a hit — keep per-call content (the story, the warnings)
    in the user message, after it. Prefixes below the model's minimum (512
    tokens on the 5.5 models) silently don't cache; no error, no write
    premium."""
    return {"type": "text", "text": text, "cache_control": {"type": "ephemeral"}}


def log_cache_usage(label: str, message) -> None:
    """Print a call's cache activity — the only ground truth that caching is
    actually working, so a later prompt-assembly change that silently breaks
    it shows up in the Actions log."""
    u = message.usage
    print(
        f"  [{label}] input={u.input_tokens} "
        f"cache_write={u.cache_creation_input_tokens or 0} "
        f"cache_read={u.cache_read_input_tokens or 0} "
        # Output includes thinking on the 5.5 models, so this is where a change
        # in effort level shows up in cost
        f"output={u.output_tokens}"
    )


def date_context(today: datetime | None = None) -> str:
    """Today's date and the past week's dates with their weekdays. Without it
    the fix pass "corrected" a 2025 date because it assumed the article was
    from 2024, and a house rule asking for weekdays ("on Friday (November 20)")
    produced invented ones (2026-12-03 test runs). Goes in user messages, never
    a cached system prompt, since it changes daily."""
    today = today or datetime.now()
    fmt = lambda d: d.strftime("%A, %B %-d, %Y")
    week = "; ".join(fmt(today - timedelta(days=n)) for n in range(1, 8))
    return f"Today is {fmt(today)}. The past week, for reference: {week}."


def build_system_prompt(system: dict, style_rules: list[dict]) -> str:
    from generator.style_rules import prompt_text

    # A system.yaml `style:` section (conventions like date format) predates the
    # house style rules file that replaced it on 2026-12-03; still read if present
    keys = ("role", "voice", "style", "structure", "editorial_stance")
    parts = [system[k] for k in keys if system.get(k)]
    if style_rules:
        parts.append(prompt_text(style_rules))
    return "\n\n".join(parts)


def _covered_section(recently_covered: list[dict] | None) -> str:
    if not recently_covered:
        return ""
    lines = [
        f"- {e['date']}: {headline}"
        for e in recently_covered
        for headline in e["stories"]
    ]
    return (
        "\n\n## Previously covered — avoid unless there is a genuinely new angle. "
        "An aggregator republishing an old story under a fresh date does not count "
        "as new, and neither does a different outlet reporting the same underlying "
        "fact — check the underlying event, not the feed's publish date or source. "
        "This list is internal context only: if you do select a follow-up story, "
        "cite only today's new source in `sources` and explain the new angle in "
        "`editorial_note` — never cite an entry from this list as a source.\n"
        + "\n".join(lines)
    )


def _rejected_section(recently_rejected: list[dict] | None) -> str:
    if not recently_rejected:
        return ""
    lines = [
        f"- {e['date']}: {headline}"
        for e in recently_rejected
        for headline in e["stories"]
    ]
    return (
        "\n\n## Editorially rejected — do not select these stories under any circumstances\n"
        + "\n".join(lines)
    )


def format_entry(i: int, e: dict) -> str:
    """One numbered feed entry as the model sees it, with its full article text
    when ingester/article.py fetched it."""
    text = (
        f"ID: {i}\nSource: {e['source']}\nTitle: {e['title']}\nURL: {e['url']}"
        f"\nSummary: {e['summary']}\nPublished: {e['published']}"
    )
    if e.get("text"):
        text += f"\nArticle text:\n{e['text']}"
    else:
        text += "\nArticle text: unavailable — write only what the summary supports"
    # Where generator/trace.py found the publication this item reports
    original = e.get("original")
    if original:
        published = original.get("published") or "unknown"
        text += (
            f"\nOriginal source: {original['originator']} ({original['kind']}), "
            f"first published {published}"
        )
        if original.get("text"):
            text += f"\nOriginal text:\n{original['text']}"
    return text


def build_user_prompt(
    story: dict,
    entries: list[dict],
    recently_covered: list[dict],
    recently_rejected: list[dict] | None = None,
    ids: list[int] | None = None,
) -> str:
    """`ids`, if given, limits the stories shown to those 1-based IDs (the
    shortlist), keeping their original numbering so source_ids still resolve
    against the full entry list."""
    wanted = set(ids) if ids else None
    stories_text = "\n\n".join([
        format_entry(i, e)
        for i, e in enumerate(entries, start=1)
        if wanted is None or i in wanted
    ])
    date_str = datetime.now().strftime("%B %-d, %Y")

    return (
        date_context()
        + "\n\n"
        + story["task"]
        + "\n\n"
        + story["selection_criteria"]
        + _covered_section(recently_covered)
        + _rejected_section(recently_rejected)
        + "\n\n"
        + story["output_format"].replace("{date}", date_str)
        + "\n\n"
        + story["input"].replace("{stories}", stories_text)
    )


def _parse_yaml_response(text: str) -> dict:
    """Parse a YAML briefing response from Claude. Returns structured dict."""
    # Strip markdown code fences if present
    text = text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        text = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:])
    # Find the start of the YAML (skip any preamble). Anchored to start-of-line
    # and the `title: |` block-scalar the prompt always requires, rather than a
    # bare "title:" substring search — a model that rambles about story choices
    # before the real output can otherwise mention the word "title" first and
    # slice the response at the wrong point (confirmed 2026-08-04).
    match = re.search(r"^title:\s*\|", text, re.MULTILINE)
    if match and match.start() > 0:
        text = text[match.start():]
    data = yaml.safe_load(text)
    if not isinstance(data, dict) or "stories" not in data:
        raise ValueError(f"Unexpected YAML structure from Claude:\n{text[:500]}")
    return data


def _source_urls(sources_md: str) -> set[str]:
    """Extract cited URLs from a story's `sources` markdown string (the format
    _build_source_links produces), since source_ids no longer exist once a
    story's sources have been resolved."""
    return set(re.findall(r"\((https?://[^)]+)\)", sources_md or ""))


def _source_texts(story: dict, entries: list[dict] | None) -> str:
    """The fetched article text of the feed entries a story cites, so a fix (in
    revise.py) or a fact-check (in verify.py) works from what the source says
    instead of guessing or searching for it."""
    urls = _source_urls(story.get("sources", ""))
    texts = []
    for e in entries or []:
        if e["url"] not in urls:
            continue
        if e.get("text"):
            texts.append(f"[{e['source']}] {e['title']}\n{e['text']}")
        original = e.get("original") or {}
        if original.get("text"):
            texts.append(f"[Original: {original['originator']} {original['kind']}] "
                         f"{original.get('title', '')}\n{original['text']}")
    if not texts:
        return ""
    return "\n\nSource article text (the facts the story must stay within):\n\n" + "\n\n".join(texts)


def _build_source_links(ids: list[int], by_id: dict[int, dict], headline: str = "") -> tuple[str, set[str]]:
    """Resolve a list of numeric source_ids against the {id: entry} map into a
    `sources` markdown string, deduping a story's own repeated/duplicate-URL
    citations. Returns (sources_string, urls_used)."""
    if isinstance(ids, int):
        ids = [ids]
    links = []
    urls = set()
    for sid in ids:
        entry = by_id.get(sid)
        if entry is None:
            print(f"Warning: story {headline!r} cited unknown source_id {sid!r}")
            continue
        if entry["url"] in urls:
            print(f"Warning: story {headline!r} cited source_id {sid!r} more than once")
            continue
        links.append(f"[{entry['title']}]({entry['url']}) — {entry['source']}")
        urls.add(entry["url"])
        # The original publication the entry reports, from generator/trace.py
        original = entry.get("original") or {}
        if original.get("url") and original["url"] not in urls:
            title = original.get("title") or f"{original['originator']} {original['kind']}"
            links.append(f"[{title}]({original['url']}) — {original['originator']}")
            urls.add(original["url"])
    if not links:
        print(f"Warning: story {headline!r} has no resolvable sources")
    return " | ".join(links), urls


def _resolve_sources(data: dict, entries: list[dict]) -> dict:
    """Replace each story's `source_ids` with a `sources` markdown string built
    from the actual feed entry — the model cites IDs, never URLs, so the link
    can't be mistyped or copied from the wrong story. This guarantees the ID
    resolves to a real entry, not that it's the *right* one — the model can
    still cite a valid ID that belongs to an unrelated story, so stories are
    also checked against each other for a shared cited URL, which usually
    means one of them got the wrong source_id."""
    by_id = {i: e for i, e in enumerate(entries, start=1)}
    stories = data.get("stories", [])
    story_urls = []
    for story in stories:
        ids = story.pop("source_ids", None) or []
        story["sources"], urls = _build_source_links(ids, by_id, story.get("headline", ""))
        story_urls.append(urls)

    for i, story in enumerate(stories):
        shared = set().union(*(u for j, u in enumerate(story_urls) if j != i)) & story_urls[i]
        if shared:
            headline = story.get("headline", "").strip()
            print(f"Warning: story {headline!r} shares a cited source with another story in this briefing")
            story["verification"] = {
                "verified": False,
                "stale": False,
                "duplicate": False,
                "warnings": ["Cited source is also cited by another story in this briefing — likely a wrong or duplicate source_id"],
            }
    return data


def _shortlist_prompt(story: dict, entries: list[dict], recently_covered, recently_rejected) -> str:
    listing = "\n\n".join(
        f"ID: {i}\nSource: {e['source']}\nTitle: {e['title']}\nSummary: {e['summary']}\nPublished: {e['published']}"
        for i, e in enumerate(entries, start=1)
    )
    return (
        f"Shortlist up to {SHORTLIST_SIZE} of today's feed items that are the strongest "
        "candidates for the briefing, judged on the selection criteria below. Their full "
        "article text will be fetched and the briefing written from that, so prefer items "
        "that report substantive news over items whose headline alone is all there is.\n\n"
        + story["selection_criteria"]
        + _covered_section(recently_covered)
        + _rejected_section(recently_rejected)
        + "\n\nRespond with ONLY a JSON object listing the chosen IDs, strongest first — no "
        'explanation, no code fences: {"ids": [3, 7, 12]}\n\n'
        + "Today's feed items:\n"
        + listing
    )


def shortlist_entries(
    client, system_prompt: str, story: dict, entries: list[dict], recently_covered, recently_rejected,
) -> list[int] | None:
    """Ask the model for the day's strongest candidate IDs from headlines and
    summaries alone. Returns 1-based IDs, or None on any failure (the caller
    then drafts from every entry's summary, as before full-text fetching)."""
    if len(entries) <= SHORTLIST_SIZE:
        return list(range(1, len(entries) + 1))
    try:
        message = client.messages.create(
            model=MODEL,
            max_tokens=MAX_TOKENS,
            output_config={"effort": OPUS_EFFORT},
            # Same cached house-style block as the drafting call that follows
            system=[cached_block(system_prompt)],
            messages=[{"role": "user", "content": _shortlist_prompt(story, entries, recently_covered, recently_rejected)}],
            **OPUS_FALLBACK,
        )
        log_cache_usage("shortlist", message)
        text = response_text(message)
        data = json.loads(text[text.find("{"):text.rfind("}") + 1])
        ids = [i for i in data.get("ids", []) if isinstance(i, int) and 1 <= i <= len(entries)]
        ids = list(dict.fromkeys(ids))[:SHORTLIST_SIZE]
        return ids or None
    except Exception as e:
        print(f"Warning: shortlist call failed ({e}); drafting from all summaries instead")
        return None


def generate_briefing(beat_name: str, entries: list[dict]) -> tuple[dict, list[dict]]:
    """Call the Claude API and return (briefing, filtered_entries). filtered_entries
    is the already-covered-filtered list actually shown to the model — its 1-based
    position is what the model's source_ids refer to, so callers doing further
    source_id-based work (e.g. the revise pass picking a replacement candidate)
    need this exact list, not whatever was originally passed in."""
    system, story = load_prompts(beat_name)
    style_rules = load_style_rules(beat_name)
    recently_covered = load_recently_covered(beat_name)
    recently_rejected = load_recently_rejected(beat_name)
    covered_headlines = [h for e in recently_covered for h in e.get("stories", [])]
    covered_headlines += [h for e in recently_rejected for h in e.get("stories", [])]
    entries = filter_already_covered(entries, covered_headlines)
    system_prompt = build_system_prompt(system, style_rules)
    client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])

    # Shortlist from summaries, then fetch the shortlisted articles' full text
    # and draft from that (see ingester/article.py for why).
    ids = shortlist_entries(client, system_prompt, story, entries, recently_covered, recently_rejected)
    if ids:
        from ingester.article import add_article_text

        got = add_article_text([entries[i - 1] for i in ids])
        print(f"Shortlisted {len(ids)} of {len(entries)} entries; full text for {got}")

        # Find the original publication behind each shortlisted item (see
        # generator/trace.py), and drop items that are late write-ups of old news
        from generator.trace import trace_entries

        traced = trace_entries([entries[i - 1] for i in ids], beat_name, client)
        fresh = [i for i in ids if not entries[i - 1].get("original_stale")]
        print(f"Traced {traced} of {len(ids)} to an original; {len(ids) - len(fresh)} dropped as stale")
        ids = fresh or ids
    user_prompt = build_user_prompt(story, entries, recently_covered, recently_rejected, ids=ids)

    last_error = None
    for attempt in range(MAX_PARSE_ATTEMPTS):
        message = client.messages.create(
            model=MODEL,
            max_tokens=MAX_TOKENS,
            output_config={"effort": OPUS_EFFORT},
            # Same house-style block revise.py opens its system prompt with, so
            # its fix/replacement calls read this entry instead of re-writing it
            # (when they start within the 5-minute TTL), as do parse retries.
            system=[cached_block(system_prompt)],
            messages=[{"role": "user", "content": user_prompt}],
            **OPUS_FALLBACK,
        )
        log_cache_usage("generate", message)
        if message.stop_reason == "max_tokens":
            # Fail loudly: YAML truncated mid-block-scalar usually still parses
            # cleanly, so a capped response would otherwise become a briefing with
            # stories or fields silently missing.
            raise RuntimeError(
                f"Briefing generation hit the {MAX_TOKENS}-token output cap and was "
                "truncated — raise MAX_TOKENS or trim the prompt rather than saving "
                "a partial draft."
            )
        try:
            data = _parse_yaml_response(response_text(message))
        except (yaml.YAMLError, ValueError) as e:
            # The model occasionally drops the required `|` block-scalar indicator
            # on a free-text field (confirmed 2026-08-25: a colon inside social_post
            # broke the parse with "mapping values are not allowed here"), which a
            # same-prompt retry reliably fixes since it's sampling noise, not a
            # prompt defect — a manual re-trigger of the failed run succeeded first try.
            last_error = e
            print(f"Warning: briefing YAML failed to parse (attempt {attempt + 1}/{MAX_PARSE_ATTEMPTS}): {e}")
            if attempt < MAX_PARSE_ATTEMPTS - 1:
                time.sleep(RETRY_BACKOFF_SECONDS * (attempt + 1))
            continue
        return _resolve_sources(data, entries), entries
    raise RuntimeError(
        f"Briefing generation produced unparseable YAML after {MAX_PARSE_ATTEMPTS} attempts: {last_error}"
    )


def save_draft(beat_name: str, data: dict) -> Path:
    """Write the structured draft to /output/{beat_name}/{date}.yaml"""
    output_dir = beats.local(beats.output_dir(beat_name))
    output_dir.mkdir(parents=True, exist_ok=True)
    date_str = datetime.now().strftime("%Y-%m-%d")
    path = output_dir / f"{date_str}.yaml"
    path.write_text(yaml.dump(data, allow_unicode=True, sort_keys=False, default_flow_style=False))
    return path


TITLE_MODEL = "claude-haiku-5-5"
# Haiku 5.5 thinks by default and thinking counts against max_tokens, so the
# short title and post calls get room for it, at low effort since they're simple.
TITLE_MAX_TOKENS = 2048
TITLE_EFFORT = "low"
X_CHAR_LIMIT = 280
# The {link} placeholder in a draft's social_post becomes this many characters
# once the dashboard swaps in the briefing URL (story.yaml's output_format).
DRAFT_LINK_CHARS = 45


def write_briefing_title(client, headlines: list[str], beat_label: str) -> str:
    """A 4-8 word briefing title for these headlines. Shared by the dashboard's
    Re-generate button and refresh_title_and_social() below."""
    headlines_text = "\n".join(f"- {h}" for h in headlines)
    resp = client.messages.create(
        model=TITLE_MODEL,
        max_tokens=TITLE_MAX_TOKENS,
        output_config={"effort": TITLE_EFFORT},
        system=(
            f"You write concise briefing titles for a {beat_label} newsletter. "
            "Format: 4–8 words, semicolons separating topics. No quotes, no trailing punctuation. "
            "Example shape: 'Company results; regulator rule change; product delay', with the real names. "
            "Never editorialise about the feed itself (e.g. 'Thin feed', 'Quiet day') — describe the news, not the day."
        ),
        messages=[{"role": "user", "content": f"Generate a briefing title for these approved story headlines:\n\n{headlines_text}"}],
    )
    return response_text(resp).strip()


def write_social_post(client, headlines: list[str], beat_label: str, text_budget: int, link_note: str) -> str:
    """The text of an X post about these headlines, without the link and with no
    trailing full stop. link_note tells the model what the caller appends."""
    headlines_text = "\n".join(f"- {h}" for h in headlines)
    if len(headlines) == 1:
        # A single story is where the model has been seen padding the post with
        # invented "Plus:" items, so that option is taken out of the prompt entirely.
        system = (
            f"You write social posts for X (Twitter) for a {beat_label} newsletter. "
            f"Write no more than {text_budget} characters — {link_note} "
            "There is exactly ONE approved story today. Write the entire post about that single story only. "
            "Do not add a 'Plus:' section or any other clause. Do not mention, tease, or imply any other story, "
            "company, country, or regulation under any circumstance — even if it would make the post feel fuller. "
            "Never flag or apologise for there being only one story (e.g. 'thin' day) — a single strong story "
            "stands on its own. No hashtags. No trailing punctuation. Output only the post text, nothing else."
        )
    else:
        system = (
            f"You write social posts for X (Twitter) for a {beat_label} newsletter. "
            f"Write no more than {text_budget} characters — {link_note} "
            "Lead with the most interesting story. You MUST mention only stories from the approved headline list "
            "below — never invent, imply, or tease any topic, company, country, or regulation that is not one of "
            "the listed headlines, even to fill out a 'Plus:' clause. You may tease 2-3 of the listed headlines with "
            "'Plus:'. Never flag or apologise for the number of stories. No hashtags. No trailing punctuation. "
            "Output only the post text, nothing else."
        )
    resp = client.messages.create(
        model=TITLE_MODEL,
        max_tokens=TITLE_MAX_TOKENS,
        output_config={"effort": TITLE_EFFORT},
        system=system,
        messages=[{"role": "user", "content": f"Write an X social post for a briefing covering these stories:\n\n{headlines_text}"}],
    )
    return response_text(resp).strip().rstrip(".")


def refresh_title_and_social(briefing: dict, beat_name: str) -> None:
    """Rewrite the title and social post from the final headlines when revise.py
    replaced a story. Both come from the drafting call, so they otherwise still
    name the dropped story: the 2026-12-04 Asian Insurance briefing was published
    with "Delta CEO confirmed" in its title after that story had been replaced as
    a duplicate. A failed call keeps the old text and says so in status_reasons."""
    stories = briefing.get("stories") or []
    if not any((s.get("revision") or {}).get("replaced") for s in stories):
        return
    headlines = [(s.get("headline") or "").strip() for s in stories]
    headlines = [h for h in headlines if h]
    if not headlines:
        return
    client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
    label = beats.label(beat_name)
    try:
        briefing["title"] = write_briefing_title(client, headlines, label)
        text = write_social_post(
            client, headlines, label, X_CHAR_LIMIT - DRAFT_LINK_CHARS - 2,
            "a link to the briefing is appended after it.",
        )
        briefing["social_post"] = f"{text}. {{link}}"
        print(f"Title rewritten after a replacement: {briefing['title']}")
    except Exception as e:
        print(f"Warning: could not rewrite the title after a replacement: {e}")
        briefing["status"] = "needs_review"
        briefing.setdefault("status_reasons", []).append(
            "A story was replaced, but the title and social post could not be rewritten: "
            "they may still mention the dropped story. Click Re-generate before publishing."
        )


def run_beat(beat_name: str) -> Path:
    """The full daily pipeline for one beat: fetch, filter, generate, style-check,
    verify, revise, save. Returns the saved draft's path."""
    from ingester.fetcher import fetch_beat, filter_excluded, filter_recent, filter_keywords, resolve_display_sources
    from generator.style_check import check_briefing
    from generator.verify import verify_briefing
    from generator.revise import revise_briefing
    from generator.dates import fix_briefing_weekdays

    print(f"=== {beat_name} ===")
    print("Fetching feeds...")
    entries = fetch_beat(beat_name)
    print(f"{len(entries)} entries fetched")
    entries = filter_recent(entries)
    print(f"{len(entries)} entries after recency filter")
    entries = filter_keywords(entries, beat_name)
    print(f"{len(entries)} entries after keyword filter")
    entries = resolve_display_sources(entries)
    entries = filter_excluded(entries, beats.excluded_domains(beat_name))

    print("Generating briefing...")
    briefing, filtered_entries = generate_briefing(beat_name, entries)
    fix_briefing_weekdays(briefing)

    print("Checking house style...")
    briefing = check_briefing(briefing, load_style_rules(beat_name))

    print("Verifying stories...")
    recently_covered = load_recently_covered(beat_name)
    briefing = verify_briefing(briefing, beat_name, recently_covered=recently_covered, entries=filtered_entries)

    print("Applying fixes and replacements...")
    briefing = revise_briefing(
        briefing, filtered_entries, beat_name,
        recently_covered=recently_covered, recently_rejected=load_recently_rejected(beat_name),
    )

    # Again after revise: fixes and replacements can reintroduce a wrong weekday
    fix_briefing_weekdays(briefing)
    refresh_title_and_social(briefing, beat_name)

    path = save_draft(beat_name, briefing)
    print(f"Draft saved to {path}")
    print(f"Status: {briefing.get('status')}")
    for reason in briefing.get("status_reasons") or []:
        print(f"  - {reason}")
    print("\n" + "=" * 60 + "\n")
    print(yaml.dump(briefing, allow_unicode=True, sort_keys=False, default_flow_style=False))
    return path


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Generate today's briefing")
    parser.add_argument(
        "--beat", action="append",
        help="Beat to generate (repeatable). Default: every beat with active: true.",
    )
    args = parser.parse_args()
    # One beat failing (eg, a parse failure after every retry) mustn't stop the
    # others from generating; the run still exits non-zero so the Actions job
    # shows red, but only after every beat has had its turn.
    failed = []
    for beat_name in args.beat or beats.list_beats(active_only=True):
        try:
            run_beat(beat_name)
        except Exception as e:
            print(f"ERROR: {beat_name} failed: {e}")
            failed.append(beat_name)
    if failed:
        raise SystemExit(f"Generation failed for: {', '.join(failed)}")
