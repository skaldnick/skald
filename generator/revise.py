"""Fix/replace pass: runs after style_check and verify, and acts on what they
flagged. Text issues (bad figures, unsupported claims, style breaches) get a
targeted rewrite; stories flagged stale or duplicate-coverage get dropped and
replaced with an unused candidate from the same day's feed, if one exists.
Each touched story gets a short 'revision' summary of what changed and why,
which the dashboard shows in place of the raw warning."""

import json
import os
import re
from datetime import datetime

import anthropic

from generator.client import (
    MAX_TOKENS,
    MODEL,
    OPUS_EFFORT,
    OPUS_FALLBACK,
    _build_source_links,
    _covered_section,
    _rejected_section,
    _source_texts,
    _source_urls,
    build_system_prompt,
    cached_block,
    date_context,
    format_entry,
    log_cache_usage,
    load_prompts,
    load_style_rules,
    response_text,
    web_search_tool,
)
from generator import beats
from generator.style_check import check_story
from generator.verify import verify_story

_NON_ACTIONABLE_MARKERS = ("failed to run", "could not be parsed", "could not independently verify")


def _actionable(warnings: list[str]) -> list[str]:
    """Drop warnings that aren't real fixable issues: pipeline failure markers
    (an earlier pass's own API hiccup) and verify.py's "could not independently
    verify" warnings, which mean the fact-checker's search was inconclusive
    (e.g. a same-day source not yet indexed) rather than finding an actual
    contradiction. Handing either to the rewrite model risks it "fixing" a
    correct story to match a guess — these need editor judgment, not an
    automatic rewrite."""
    return [w for w in warnings if not any(m in w.lower() for m in _NON_ACTIONABLE_MARKERS)]


def _inconclusive(warnings: list[str]) -> list[str]:
    """The "could not independently verify" warnings _actionable() drops. They're
    not safe to auto-fix, but the editor still needs to see them — and once a
    story has a `revision`, the dashboard shows that instead of the raw warnings,
    so they're carried into `revision.remaining` to keep them visible."""
    return [w for w in warnings if "could not independently verify" in w.lower()]


def _unparseable_json(text: str) -> dict | None:
    text = text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        text = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:])
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _with_house_style(house_style_system: str, task: str) -> list[dict]:
    """System prompt for a revise-pass call: the house-style block, byte-identical
    to (and cached by) the generation call in client.py, then the task-specific
    instructions as a separate uncached block after the breakpoint."""
    return [cached_block(house_style_system), {"type": "text", "text": task}]


def _fix_system_prompt(house_style_system: str) -> list[dict]:
    return _with_house_style(house_style_system, """## Task
You will be given a previously drafted story and a list of specific issues raised by
fact-checking and house-style review. Rewrite ONLY what's necessary to fix each listed
issue — preserve the wording, structure and every fact that isn't flagged. Only change
a specific fact (a date, quarter, figure, name) when the issue states clearly, with
evidence, what the correct value is — an issue that only expresses uncertainty ("may
not match", "could not confirm") is not evidence of what the right value is, and
substituting your own guess risks replacing a correct fact with a wrong one. Never
change a date to fit a weekday: the date comes from the source, and weekdays are
checked and corrected automatically after this step.

Respond with a JSON object: the story's "headline", "standfirst", "body" and
"editorial_note" (rewritten, or unchanged where nothing needed fixing), and every
listed issue accounted for in exactly one of three lists:
- "changes": an edit you actually made, and why (eg, "Corrected PSP count to 8 per
  official announcement"). Never list something you left as it was here.
- "unresolved": an issue that may be real but that you couldn't fix, eg, it needs
  information you don't have, or the right value can't be confirmed either way. The
  editor sees these as still open, so say what remains to be checked.
- "not_needed": an issue you left alone because the text is already right, eg, the
  rule doesn't apply, or the source gives only a month, so there is no more precise
  date to use. The editor doesn't see these.

Keep paragraph breaks in the body and a single-sentence standfirst, consistent with the
original.""")


# Structured output for the fix call. Before 2026-12-10 everything went in one
# "changes" list, so issues the fixer deliberately left alone ("Left 'December
# 2024' unchanged") showed in the dashboard as "✓ Auto-corrected" lines.
# Trade-off, measured 2026-12-10: the API adds the schema ahead of the system
# prompt, so the fix call no longer reads the drafting call's cached house-style
# block; the first fix of a run writes its own copy (about US$0.04), and the
# rest read it. Kept for the parse guarantee, as story bodies are full of quotes
FIX_OUTPUT_FORMAT = {
    "type": "json_schema",
    "schema": {
        "type": "object",
        "properties": {
            **{f: {"type": "string"} for f in ("headline", "standfirst", "body", "editorial_note")},
            **{f: {"type": "array", "items": {"type": "string"}} for f in ("changes", "unresolved", "not_needed")},
        },
        "required": ["headline", "standfirst", "body", "editorial_note", "changes", "unresolved", "not_needed"],
        "additionalProperties": False,
    },
}


def revise_story(
    story: dict,
    warnings: list[str],
    house_style_system: str,
    client: anthropic.Anthropic | None = None,
    entries: list[dict] | None = None,
) -> dict | None:
    """Rewrite a single story to address the given warnings. Returns
    {headline, standfirst, body, editorial_note, changes, unresolved, not_needed}
    or None on failure.
    `entries` supplies the cited sources' article text, where fetched."""
    client = client or anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
    user_prompt = (
        date_context() + "\n\n"
        f"Headline: {story.get('headline', '')}\n\n"
        f"Standfirst: {story.get('standfirst', '')}\n\n"
        f"Body:\n{story.get('body', '')}\n\n"
        f"Editorial note: {story.get('editorial_note', '')}\n\n"
        "Issues to fix:\n" + "\n".join(f"- {w}" for w in warnings)
        + _source_texts(story, entries)
    )
    try:
        message = client.messages.create(
            model=MODEL,
            max_tokens=MAX_TOKENS,
            output_config={"effort": OPUS_EFFORT, "format": FIX_OUTPUT_FORMAT},
            system=_fix_system_prompt(house_style_system),
            messages=[{"role": "user", "content": user_prompt}],
            **OPUS_FALLBACK,
        )
        log_cache_usage("revise_fix", message)
        data = _unparseable_json(response_text(message))
        if data is None:
            print(f"Warning: revision response could not be parsed for {story.get('headline', '')!r}")
            return None
        return {
            "headline": str(data.get("headline", story.get("headline", ""))),
            "standfirst": str(data.get("standfirst", story.get("standfirst", ""))),
            "body": str(data.get("body", story.get("body", ""))),
            "editorial_note": str(data.get("editorial_note", story.get("editorial_note", ""))),
            **{k: [str(c) for c in (data.get(k) or [])] for k in ("changes", "unresolved", "not_needed")},
        }
    except Exception as e:
        print(f"Warning: revision pass failed for {story.get('headline', '')!r}: {e}")
        return None


def _replacement_system_prompt(house_style_system: str) -> list[dict]:
    return _with_house_style(house_style_system, """## Task
A story originally selected for today's briefing has been dropped (reason given below).
Select ONE replacement from the candidate stories provided, following the same
selection criteria, or report that none of them qualify.

Respond with ONLY a single JSON object as your final message — no explanation, no
preamble, no commentary, no code fences, before or after it:

{"no_candidate": true} if nothing in the candidate list meets the selection criteria,
otherwise:
{"no_candidate": false, "headline": "...", "standfirst": "...", "body": "...",
 "editorial_note": "...", "source_ids": [3]}

source_ids must cite only IDs from the candidate list below — never invent one, and
never cite an entry from the "Previously covered" or "Editorially rejected" lists.""")


def generate_replacement(
    beat_name: str,
    unused: list[tuple[int, dict]],
    rejection_reason: str,
    recently_covered: list[dict] | None = None,
    recently_rejected: list[dict] | None = None,
    client: anthropic.Anthropic | None = None,
) -> dict | None:
    """Try to select and draft a replacement story from `unused` — the (id, entry)
    pairs not yet cited elsewhere in today's briefing, with ids keeping their
    1-based position in the filtered entry list the model's source_ids refer to.
    Returns a resolved story dict (with `sources` already built) or None if
    there's nothing usable to replace with."""
    if not unused:
        return None
    client = client or anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
    system, story_prompt = load_prompts(beat_name)
    style_rules = load_style_rules(beat_name)
    house_style_system = build_system_prompt(system, style_rules)

    # Shortlisted-but-unused entries carry their fetched article text
    candidates_text = "\n\n".join(format_entry(i, e) for i, e in unused)
    user_prompt = (
        date_context() + "\n\n"
        f"The following story was removed from today's briefing: {rejection_reason}\n\n"
        + story_prompt["selection_criteria"]
        + _covered_section(recently_covered)
        + _rejected_section(recently_rejected)
        + "\n\nCandidate stories not yet used elsewhere in today's briefing:\n"
        + candidates_text
    )
    try:
        message = client.messages.create(
            model=MODEL,
            max_tokens=MAX_TOKENS,
            output_config={"effort": OPUS_EFFORT},
            system=_replacement_system_prompt(house_style_system),
            messages=[{"role": "user", "content": user_prompt}],
            **OPUS_FALLBACK,
        )
        log_cache_usage("revise_replace", message)
        data = _unparseable_json(response_text(message))
        if data is None or data.get("no_candidate"):
            return None
        # Resolve only against the unused candidates, not the full entry list —
        # the model is *told* to cite candidate IDs only, but if it cites an ID
        # already used by another story anyway, resolution must fail (unknown-id
        # warning in _build_source_links, then None below) rather than recreate
        # the duplicate-source problem this pass exists to fix.
        by_id = dict(unused)
        headline = str(data.get("headline", ""))
        sources, _ = _build_source_links(data.get("source_ids") or [], by_id, headline)
        if not sources:
            return None
        return {
            "headline": headline,
            "standfirst": str(data.get("standfirst", "")),
            "body": str(data.get("body", "")),
            "editorial_note": str(data.get("editorial_note", "")),
            "sources": sources,
        }
    except Exception as e:
        print(f"Warning: replacement generation failed: {e}")
        return None


def _web_replacement_system_prompt(house_style_system: str, beat_label: str) -> list[dict]:
    return _with_house_style(house_style_system, f"""## Task
A story originally selected for today's briefing has been dropped (reason given below),
and today's RSS feeds have no other unused candidate that qualifies as a replacement.
Use web search to find ONE genuinely new, significant {beat_label}
story from today or the last day or two, following the same selection criteria, or report
that search turned up nothing that qualifies.

Respond with ONLY a single JSON object as your final message — no explanation, no
preamble, no commentary, no code fences, before or after it:

{{"no_candidate": true}} if search finds nothing that meets the selection criteria,
otherwise:
{{"no_candidate": false, "headline": "...", "standfirst": "...", "body": "...",
 "editorial_note": "...", "source_title": "...", "source_url": "...", "source_publisher": "..."}}

source_url must be a URL your search actually surfaced — never invent one. source_title
is that outlet's own headline for the piece (not your rewritten headline), and
source_publisher is the outlet's name (e.g. "Finextra", "Reuters"). Never cite a URL
listed below as already used elsewhere in today's briefing, and never select a story
matching the "Previously covered" or "Editorially rejected" lists.""")


def generate_web_replacement(
    beat_name: str,
    excluded_urls: set[str],
    rejection_reason: str,
    recently_covered: list[dict] | None = None,
    recently_rejected: list[dict] | None = None,
    client: anthropic.Anthropic | None = None,
) -> dict | None:
    """Second-tier fallback when generate_replacement() finds nothing in today's
    RSS feeds: use web search to look past the feeds for a genuine current story.
    Returns a resolved story dict (with `sources` already built) or None if
    search turns up nothing usable. The candidate is not otherwise verified here —
    the verify_story() call the caller runs on any replacement re-checks it against
    the live web regardless of where it came from, same as a feed-sourced one."""
    client = client or anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
    system, story_prompt = load_prompts(beat_name)
    style_rules = load_style_rules(beat_name)
    house_style_system = build_system_prompt(system, style_rules)

    excluded_text = (
        "\n\nURLs already used elsewhere in today's briefing — do not cite these:\n"
        + "\n".join(f"- {u}" for u in sorted(excluded_urls))
        if excluded_urls else ""
    )
    user_prompt = (
        date_context() + "\n\n"
        f"The following story was removed from today's briefing: {rejection_reason}\n\n"
        + story_prompt["selection_criteria"]
        + _covered_section(recently_covered)
        + _rejected_section(recently_rejected)
        + excluded_text
    )
    try:
        message = client.messages.create(
            model=MODEL,
            max_tokens=MAX_TOKENS,
            output_config={"effort": OPUS_EFFORT},
            system=_web_replacement_system_prompt(house_style_system, beats.label(beat_name)),
            tools=[web_search_tool(beat_name)],
            messages=[{"role": "user", "content": user_prompt}],
            **OPUS_FALLBACK,
        )
        log_cache_usage("revise_web_replace", message)
        data = _unparseable_json(response_text(message))
        if data is None or data.get("no_candidate"):
            return None
        source_url = str(data.get("source_url", ""))
        if (
            not source_url.startswith(("http://", "https://"))
            or source_url in excluded_urls
            or beats.is_excluded(source_url, beats.excluded_domains(beat_name))
        ):
            print(f"Warning: web replacement cited an invalid or already-used URL: {source_url!r}")
            return None
        source_title = str(data.get("source_title", ""))
        source_publisher = str(data.get("source_publisher", ""))
        return {
            "headline": str(data.get("headline", "")),
            "standfirst": str(data.get("standfirst", "")),
            "body": str(data.get("body", "")),
            "editorial_note": str(data.get("editorial_note", "")),
            "sources": f"[{source_title}]({source_url}) — {source_publisher}",
        }
    except Exception as e:
        print(f"Warning: web replacement generation failed: {e}")
        return None


def _used_source_urls(stories: list[dict]) -> set[str]:
    used_urls = set()
    for s in stories:
        used_urls |= _source_urls(s.get("sources", ""))
    return used_urls


def _apply_fix(
    story: dict, warnings: list[str], house_style_system: str, client: anthropic.Anthropic,
    entries: list[dict] | None = None,
) -> list[str] | None:
    """Run revise_story() and write the fixed text back onto `story`. Returns
    {changes, unresolved, not_needed}, or None if the fix call failed (story
    left untouched). Callers show `changes` as the revision summary, add
    `unresolved` to the editor's still-open flags, and keep `not_needed` in the
    draft without showing it."""
    fixed = revise_story(story, warnings, house_style_system, client=client, entries=entries)
    if not fixed:
        return None
    for field in ("headline", "standfirst", "body", "editorial_note"):
        story[field] = fixed[field]
    return {k: fixed[k] for k in ("changes", "unresolved", "not_needed")}


def _trace_candidate(
    candidate: dict, entries: list[dict], beat_name: str, client: anthropic.Anthropic,
) -> tuple[str | None, list[str]]:
    """Trace a feed replacement's cited entries to their original publications
    (generator/trace.py), which only the shortlist had been through. Returns
    (why it's stale, or None; fix instructions). A replacement was drafted
    before its original was known, so where it doesn't name the originator,
    the fix pass is told to credit it: the 2026-12-03 replacement credited Aon's
    figures to a "Business Insurance survey"."""
    from generator.trace import describe, trace_entries

    urls = _source_urls(candidate.get("sources", ""))
    cited = [e for e in entries if e["url"] in urls]
    trace_entries(cited, beat_name, client)
    warnings = []
    text = " ".join(str(candidate.get(f, "")) for f in ("headline", "standfirst", "body"))
    for e in cited:
        original = e.get("original")
        if not original:
            continue
        if e.get("original_stale"):
            return (f"it is a late write-up of old news (original: {describe(original)})", [])
        if original.get("url") and original["url"] not in candidate["sources"]:
            title = original.get("title") or f"{original['originator']} {original['kind']}"
            candidate["sources"] += f" | [{title}]({original['url']}) — {original['originator']}"
        if original["originator"].lower() not in text.lower():
            warnings.append(
                f"This story is based on an original source ({describe(original)}), not "
                f"{e['source']}'s own reporting. Attribute its findings to {original['originator']}, and "
                "describe the publication only as the original source text describes it."
            )
    return None, warnings


def _replace_story(
    story: dict,
    kind: str,
    reason: str,
    stories: list[dict],
    entries: list[dict],
    beat_name: str,
    style_rules: list,
    house_style_system: str,
    recently_covered: list[dict] | None,
    recently_rejected: list[dict] | None,
    client: anthropic.Anthropic,
) -> dict:
    """Find, check and fix a replacement for a story flagged stale/duplicate.
    Returns the story to put in its slot: the replacement, or the original with
    an unresolved `revision` note if no acceptable replacement was found.

    A replacement gets the same treatment as a first-pass story: style-checked,
    fact-checked, and then rewritten to fix whatever those checks flag. A
    candidate that is *itself* stale or duplicate is discarded and the next tier
    tried (feed, then web search), since fixing the text can't fix a bad pick.
    Before 2026-11-24 a replacement was checked but never fixed, and was marked
    resolved regardless — flagged errors shipped under a green "Auto-corrected"
    tick (eg, the 2026-11-16 Bank of England story, itself a duplicate)."""
    used_urls = _used_source_urls(stories)
    discarded: list[str] = []
    accepted = None
    # The briefing's other stories count as covered: without this a stale story
    # was replaced with a second write-up of a report another story in the same
    # briefing already covered (2026-12-03 test run, two Fitch stories)
    others = [s.get("headline", "").strip() for s in stories if s is not story and s.get("headline")]
    if others:
        recently_covered = (recently_covered or []) + [
            {"date": datetime.now().strftime("%Y-%m-%d") + " (today's briefing)", "stories": others}
        ]

    tiers = [
        ("today's feed", lambda excluded: generate_replacement(
            beat_name,
            [(i, e) for i, e in enumerate(entries, start=1)
             if e["url"] not in excluded and not e.get("original_stale")],
            reason, recently_covered, recently_rejected, client=client,
        )),
        ("a live web search (not in today's RSS feeds)", lambda excluded: generate_web_replacement(
            beat_name, excluded, reason, recently_covered, recently_rejected, client=client,
        )),
    ]
    excluded = set(used_urls)
    for origin, make in tiers:
        candidate = make(excluded)
        if not candidate:
            continue
        trace_warnings = []
        if origin == "today's feed":
            stale_note, trace_warnings = _trace_candidate(candidate, entries, beat_name, client)
            if stale_note:
                discarded.append(
                    f"A replacement from {origin} ({candidate.get('headline', '').strip()!r}) "
                    f"was discarded: {stale_note}."
                )
                excluded |= _source_urls(candidate.get("sources", ""))
                continue
        candidate["style_check"] = check_story(candidate, style_rules, client=client)
        candidate["verification"] = verify_story(
            candidate, client=client, recently_covered=recently_covered, beat_name=beat_name,
            entries=entries,
        )
        cv = candidate["verification"]
        if cv.get("stale") or cv.get("duplicate"):
            cand_kind = "stale" if cv.get("stale") else "duplicate coverage"
            discarded.append(
                f"A replacement from {origin} ({candidate.get('headline', '').strip()!r}) "
                f"was discarded: it was itself flagged as {cand_kind}."
            )
            excluded |= _source_urls(candidate.get("sources", ""))
            continue
        accepted = (origin, candidate, trace_warnings)
        break

    if not accepted:
        story["revision"] = {
            "replaced": False,
            "resolved": False,
            "summary": [f"Flagged as {kind}, but no acceptable replacement was found in the feed or by web search. Kept as-is."] + discarded,
            "remaining": _actionable((story.get("verification") or {}).get("warnings") or []),
        }
        return story

    origin, replacement, trace_warnings = accepted
    # Keep what was dropped and why. Without this a wrong flag can't be checked
    # afterwards: on 2026-12-04 a Delta Insurance CEO story was replaced as a
    # duplicate although nothing like it had been covered, and the verdict
    # survived only as "flagged as duplicate coverage", with no reason.
    dropped_warnings = (story.get("verification") or {}).get("warnings") or []
    replaced_story = {
        "headline": story.get("headline", "").strip(),
        "sources": story.get("sources", "").strip(),
        "flag": kind,
        "warnings": dropped_warnings,
    }
    print(f"  Replaced {replaced_story['headline']!r} as {kind}. Fact-check warnings:")
    for w in dropped_warnings or ["(none given)"]:
        print(f"    - {w}")
    summary = [f"Replaced: original story flagged as {kind} ({reason}); swapped in a candidate sourced from {origin}."] + discarded
    rv = replacement["verification"]
    warnings = trace_warnings + _actionable(rv.get("warnings") or []) + _actionable(replacement["style_check"].get("warnings") or [])
    remaining = _inconclusive(rv.get("warnings") or [])
    resolved = True
    not_needed = []
    if warnings:
        fix = _apply_fix(replacement, warnings, house_style_system, client, entries)
        if fix is None:
            resolved = False
            summary.append("Auto-fix of the replacement failed to run. Its flagged issues remain.")
            remaining = warnings + remaining
        else:
            summary += [f"Fixed in the replacement: {c}" for c in fix["changes"]]
            remaining = fix["unresolved"] + remaining
            not_needed = fix["not_needed"]
    replacement["revision"] = {
        "replaced": True, "resolved": resolved, "summary": summary, "remaining": remaining,
        "not_needed": not_needed, "replaced_story": replaced_story,
    }
    return replacement


def revise_briefing(
    briefing: dict,
    entries: list[dict],
    beat_name: str,
    recently_covered: list[dict] | None = None,
    recently_rejected: list[dict] | None = None,
) -> dict:
    """Apply the fix/replace pass to every flagged story in a briefing. Mutates
    and returns the briefing."""
    system, _ = load_prompts(beat_name)
    style_rules = load_style_rules(beat_name)
    house_style_system = build_system_prompt(system, style_rules)
    client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])

    stories = briefing.get("stories", [])
    for idx, story in enumerate(stories):
        v = story.get("verification") or {}
        sc = story.get("style_check") or {}
        v_warnings = _actionable(v.get("warnings") or [])
        sc_warnings = _actionable(sc.get("warnings") or [])

        if v.get("stale") or v.get("duplicate"):
            kind = "stale" if v.get("stale") else "duplicate coverage"
            reason = "; ".join(v_warnings) or kind
            stories[idx] = _replace_story(
                story, kind, reason, stories, entries, beat_name, style_rules,
                house_style_system, recently_covered, recently_rejected, client,
            )
            continue

        all_warnings = v_warnings + sc_warnings
        if all_warnings:
            fix = _apply_fix(story, all_warnings, house_style_system, client, entries)
            if fix is not None:
                story["revision"] = {
                    "replaced": False,
                    "resolved": True,
                    "summary": fix["changes"],
                    "remaining": fix["unresolved"] + _inconclusive(v.get("warnings") or []),
                    "not_needed": fix["not_needed"],
                }
            else:
                story["revision"] = {
                    "replaced": False,
                    "resolved": False,
                    "summary": ["Auto-fix failed to run. The original flagged issues remain."],
                    "remaining": all_warnings,
                }

    briefing["stories"] = stories
    unresolved = [
        s.get("headline", "").strip()
        for s in stories
        if (s.get("revision") or {}).get("resolved") is False
    ]
    briefing["status"] = "needs_review" if unresolved else "ready"
    if unresolved:
        briefing["status_reasons"] = [f"Could not resolve: {h}" for h in unresolved]
    return briefing
