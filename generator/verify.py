"""Secondary fact-check pass: re-checks a generated story against the live web
before it reaches the editor, catching stale sources and unsupported figures
that slipped past selection."""

import difflib
import json
import os
import re
import time
from datetime import datetime

import anthropic

from generator import beats
from generator.client import WEB_SEARCH_TYPE, _source_texts, cached_block, log_cache_usage, response_text, web_search_tool

MODEL = "claude-haiku-5-5"
# Haiku 5.5 thinks by default, and thinking counts against max_tokens
MAX_TOKENS = 8192
# Shared with trace.py. Medium is the model's default, set explicitly
EFFORT = "medium"
STALE_DAYS = 5
MAX_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 5
# The prompt asks for four distinct checks (currency, recency, unsupported claims,
# duplicate coverage) in one call, so several searches per story-check is normal —
# this caps runaway chains, not the compound check itself. Confirmed via the Console's
# cost report (2026-09-02): web search averaged ~4-5 searches per story-check with no
# cap at all, at $10/1,000 searches billed separately from token cost.
MAX_SEARCHES = 5
# How closely duplicate_of must match a "Previously covered" headline. The model
# is told to copy it exactly; this only forgives small slips (punctuation, case)
DUPLICATE_MATCH_RATIO = 0.85


def _system_prompt(today: str, has_covered_list: bool, beat_label: str) -> str:
    duplicate_check = """
4. Duplicate coverage — compare this story against the "Previously covered" list below.
   Flag it if it reports the same underlying event as an earlier entry: a different outlet,
   a reworded headline, or a follow-up with no materially new fact all count as the same
   story. A follow-up is only distinct if it reports a genuinely new fact — a changed figure,
   a new party involved, or a subsequent stage of the same process (e.g. law passed ->
   regulator approval -> go-live) that the earlier entry did not report. This is a check
   against the provided list, not a web search. Two different organisations' news of the
   same kind (eg, two firms each appointing a CEO) is not the same story. If you flag it,
   set "duplicate_of" to the earlier headline, copied exactly from the list.""" if has_covered_list else ""
    return f"""You are a fact-checker for a {beat_label} news briefing. Today's real-world
date is {today} — treat this as ground truth for any date arithmetic, even if it conflicts
with your own sense of the current date. You will be given a drafted story (headline, body,
cited sources), and usually the text of the cited articles themselves. Check each claim
against that source text first: a claim the source text supports is verified and needs
no search. Use web search for what the source text doesn't settle, and to check the
following:

1. Currency and figures — every number and currency symbol in the body must match what
   the primary source actually states. Flag any conversion or figure your search finds
   direct evidence contradicts.
2. Recency — identify the single core event this story reports (the news the headline
   and standfirst are about), and find its actual publication or announcement date (not
   an aggregator's republish date). Compute its age by comparing it to today's date,
   {today}, given above — not to whatever date you might otherwise assume. Flag only if
   that core event is more than {STALE_DAYS} days old. Other developments mentioned in
   the body purely as background or context (e.g. "this follows X's move last month")
   are not the story being reported and must not be flagged for age on their own,
   even if individually older than {STALE_DAYS} days. A search result describing an
   event as "scheduled" for a date that has already arrived (including today, {today})
   does not prove the event hasn't happened — the cited source reporting on it may
   itself be that day's coverage of it. If your search surfaces an earlier, related
   announcement about the same companies or product (e.g. a partnership or plan agreed
   months ago), check whether this story reports that same announcement again or a
   distinct, later stage of the same process (e.g. partnership agreed -> integration
   goes live; law passed -> regulator approval -> go-live) — the story's own wording
   (e.g. "is now live", "has launched", "granted approval") is the primary evidence of
   which. Only the earlier announcement being re-reported is stale; a later stage is a
   new core event dated to when *that stage* happened, not when the process began. Also
   distinguish an event's occurrence date from when it first received substantive press
   coverage: a regulatory or corporate action that happened more than {STALE_DAYS} days
   ago but is only now being reported in depth (the cited source is among the first
   substantive coverage, not a rehash of prior reporting) is still current news to this
   audience — do not flag it as stale solely because the underlying record predates the
   coverage.
3. Unsupported claims — anything stated as fact that the source text contradicts, or
   that your search finds direct, on-topic evidence contradicts. A claim the source
   text supports is not unsupported, even if your search finds no other coverage of
   it: never flag it for that alone. If no source text was given for a claim and you
   cannot locate or access the cited source (common for articles published very
   recently, including today), or the source text doesn't contain the claim and your
   search only turns up tangential results that don't directly address it, that is
   inconclusive, not a contradiction — do not assert an alternative version of events as fact just because it's what you could find. Report
   this kind of warning prefixed "Could not independently verify:" so it reads as an
   open question, not a confirmed correction.
{duplicate_check}
Do your research silently, then respond with ONLY a single JSON object as your final
message — no explanation, no preamble, no commentary, no code fences, before or after it:

{{"verified": true or false, "stale": true or false, "duplicate": true or false,
"duplicate_of": "the earlier headline this repeats, or null",
"warnings": ["short, specific warning — e.g. Source states $10bn, draft says £10bn"]}}

Set "stale" to true if and only if you flagged issue 2 (recency) above. Set "duplicate"
to true if and only if you flagged issue 4 (duplicate coverage) above, and only together
with "duplicate_of" — leave it false if no "Previously covered" list was given. If nothing
is wrong, return
{{"verified": true, "stale": false, "duplicate": false, "duplicate_of": null, "warnings": []}}."""


# Structured output: the API guarantees the reply matches this schema (it works
# alongside web search). Before it (2026-12-10), a warning quoting text with an
# unescaped double quote, or narration between searches, broke the JSON
OUTPUT_FORMAT = {
    "type": "json_schema",
    "schema": {
        "type": "object",
        "properties": {
            "verified": {"type": "boolean"},
            "stale": {"type": "boolean"},
            "duplicate": {"type": "boolean"},
            "duplicate_of": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            "warnings": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["verified", "stale", "duplicate", "duplicate_of", "warnings"],
        "additionalProperties": False,
    },
}


def _unparseable(text: str) -> dict:
    snippet = text.strip().replace("\n", " ")[:150]
    return {
        "verified": False,
        "stale": False,
        "duplicate": False,
        "warnings": [f"verification response could not be parsed: {snippet!r}"],
    }


def _parse_response(text: str) -> dict:
    raw = text
    text = text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        text = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:])
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        return _unparseable(raw)
    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return _unparseable(raw)
    if not isinstance(data, dict):
        return _unparseable(raw)
    return {
        "verified": bool(data.get("verified", False)),
        "stale": bool(data.get("stale", False)),
        "duplicate": bool(data.get("duplicate", False)),
        "duplicate_of": str(data.get("duplicate_of") or "").strip() or None,
        "warnings": [str(w) for w in (data.get("warnings") or [])],
    }


def _covered_text(recently_covered: list[dict]) -> str:
    lines = [f"- {e['date']}: {h}" for e in recently_covered for h in e.get("stories", [])]
    return "\n".join(lines)


def _norm(headline: str) -> str:
    return re.sub(r"\s+", " ", headline).strip().strip('"').lower()


def _match_covered(named: str | None, recently_covered: list[dict]) -> tuple[str, str] | None:
    """The (date, headline) in the covered list that `named` refers to, or None."""
    if not named:
        return None
    want = _norm(named)
    best, best_ratio = None, 0.0
    for e in recently_covered:
        for h in e.get("stories", []):
            ratio = difflib.SequenceMatcher(None, want, _norm(h)).ratio()
            if ratio > best_ratio:
                best, best_ratio = (e["date"], h), ratio
    return best if best_ratio >= DUPLICATE_MATCH_RATIO else None


def _check_duplicate(result: dict, recently_covered: list[dict] | None) -> dict:
    """Only let a duplicate flag stand if it names a real earlier story. On
    2026-12-04 a Delta Insurance CEO story was replaced as a duplicate although
    nothing like it had been covered (the nearest entry was another insurer's CEO
    appointment) and the checker gave no reason. A duplicate flag replaces the
    story outright, so it needs evidence that can be checked: an unsupported one
    becomes an inconclusive warning for the editor instead, which revise.py
    shows but doesn't act on."""
    if not result.get("duplicate"):
        return result
    match = _match_covered(result.get("duplicate_of"), recently_covered or [])
    if match:
        date, headline = match
        result["duplicate_of"] = f"{date}: {headline}"
        result["warnings"] = result["warnings"] + [f"Duplicate of {date}: {headline}"]
        return result
    named = result.get("duplicate_of")
    result["duplicate"] = False
    result["duplicate_of"] = None
    result["warnings"] = result["warnings"] + [
        "Could not independently verify: flagged as a possible duplicate, but "
        + (f"the earlier story it named ({named!r}) isn't in the covered list" if named
           else "the checker didn't name an earlier story")
        + ". Kept rather than replaced."
    ]
    return result


def verify_story(
    story: dict,
    client: anthropic.Anthropic | None = None,
    today: str | None = None,
    recently_covered: list[dict] | None = None,
    beat_name: str | None = None,
    entries: list[dict] | None = None,
) -> dict:
    """Fact-check a single story against its cited articles' fetched text
    (from `entries`, where available) and the live web, and — if recently_covered is
    given — flag it as a likely duplicate of an already-published story. Returns
    {verified, warnings}. Never raises — failures are reported as a warning so
    generation isn't blocked."""
    client = client or anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
    today = today or datetime.now().strftime("%B %-d, %Y")
    beat_label = beats.label(beat_name) if beat_name else "business"
    search_tool = (
        web_search_tool(beat_name, MAX_SEARCHES) if beat_name
        else {"type": WEB_SEARCH_TYPE, "name": "web_search", "max_uses": MAX_SEARCHES}
    )
    user_prompt = (
        f"Headline: {story.get('headline', '')}\n\n"
        f"Body:\n{story.get('body', '')}\n\n"
        f"Cited sources: {story.get('sources', '')}"
        # The articles the pipeline already fetched. Without them the checker
        # could only search, and on Haiku 5.5 every story drew "Could not
        # independently verify" flags for facts in its own cited article, often
        # because search couldn't find or open it (2026-12-10: 11 flags in one
        # run; 4 on one story that a re-check minutes later gave none)
        + _source_texts(story, entries)
    )
    # The covered list (~5-6k tokens and growing — it's the full history) is the
    # same for every story in a run, so it lives in the cached system prefix
    # rather than after the per-story text, where it could never be reused.
    # Marking a breakpoint also turns on caching inside each call's web-search
    # loop: the server re-reads the prompt plus accumulated search results on
    # every search iteration, and caches after each tool result once a request
    # uses caching at all.
    system_text = _system_prompt(today, has_covered_list=bool(recently_covered), beat_label=beat_label)
    if recently_covered:
        system_text += f"\n\nPreviously covered:\n{_covered_text(recently_covered)}"

    last_error = None
    for attempt in range(MAX_ATTEMPTS):
        try:
            message = client.messages.create(
                model=MODEL,
                max_tokens=MAX_TOKENS,
                output_config={"effort": EFFORT, "format": OUTPUT_FORMAT},
                system=[cached_block(system_text)],
                tools=[search_tool],
                messages=[{"role": "user", "content": user_prompt}],
            )
            log_cache_usage("verify", message)
            return _check_duplicate(_parse_response(response_text(message)), recently_covered)
        except Exception as e:
            last_error = e
            if attempt < MAX_ATTEMPTS - 1:
                time.sleep(RETRY_BACKOFF_SECONDS * (attempt + 1))
    return {
        "verified": False,
        "stale": False,
        "duplicate": False,
        "warnings": [f"verification check failed to run: {last_error}"],
    }


def verify_briefing(
    briefing: dict, beat_name: str, recently_covered: list[dict] | None = None,
    entries: list[dict] | None = None,
) -> dict:
    """Run the verification pass over every story in a generated briefing,
    attaching a 'verification' field to each. Preserves any warnings already
    present on a story (e.g. the shared-source check in _resolve_sources)
    rather than overwriting them. Mutates and returns the briefing."""
    client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
    today = datetime.now().strftime("%B %-d, %Y")
    for story in briefing.get("stories", []):
        result = verify_story(
            story, client=client, today=today, recently_covered=recently_covered, beat_name=beat_name,
            entries=entries,
        )
        pre_existing = (story.get("verification") or {}).get("warnings") or []
        story["verification"] = {
            "verified": result["verified"] and not pre_existing,
            "stale": result["stale"],
            "duplicate": result["duplicate"],
            "duplicate_of": result.get("duplicate_of"),
            "warnings": pre_existing + result["warnings"],
        }
    return briefing
