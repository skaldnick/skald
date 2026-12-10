"""House-style compliance pass: checks a drafted story's prose against the
core and house style rules (see generator/style_rules.py), independently
of generation — the rules are injected into the generation prompt too, but the
model doesn't always follow them, so this catches what slipped through."""

import json
import os

import anthropic

from generator.client import cached_block, log_cache_usage, response_text
from generator.style_rules import prompt_text

MODEL = "claude-haiku-5-5"
# Medium is the model's default, set explicitly
EFFORT = "medium"
# Warnings quote the offending text, so a story with several breaches can run
# long — 512 proved tight enough to risk truncation (see stop_reason check below).
# Haiku 5.5 thinks by default, and thinking counts against max_tokens
MAX_TOKENS = 8192


def _system_prompt(style_rules: list[dict]) -> str:
    # Numbered by each rule's stable id, so a warning's "rule [N]" points at the
    # right entry in style_rules.yaml. Before 2026-12-03 the list was unnumbered
    # and the model counted by position, which drifts from the ids once a rule
    # is deleted (eg, payments ids 63, 71, 72).
    rules_text = prompt_text(style_rules, numbered=True)
    return f"""You are a copy editor checking a drafted story against this publication's style
rules. You will be given a story's headline, standfirst and body. Check them against
EVERY rule below and flag any breach, quoting the offending text and naming the rule it
breaks by its number in square brackets, eg, "rule [12]". Only report a breach: never
write a warning that concludes the text complies or that a rule doesn't apply.

{rules_text}

Respond with ONLY a single JSON object as your final message — no explanation, no
preamble, no commentary, no code fences, before or after it:

{{"compliant": true or false, "warnings": ["short, specific warning quoting the offending text and the rule it breaks"]}}

If nothing is wrong, return {{"compliant": true, "warnings": []}}."""


# Structured output: the API guarantees the reply matches this schema. Before
# it (2026-12-10), warnings that quoted the offending text with an unescaped
# double quote broke the JSON, on 4 of the first 6 Asian Insurance drafts
OUTPUT_FORMAT = {
    "type": "json_schema",
    "schema": {
        "type": "object",
        "properties": {
            "compliant": {"type": "boolean"},
            "warnings": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["compliant", "warnings"],
        "additionalProperties": False,
    },
}


def _unparseable(text: str) -> dict:
    snippet = text.strip().replace("\n", " ")[:150]
    return {"compliant": False, "warnings": [f"style check response could not be parsed: {snippet!r}"]}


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
        "compliant": bool(data.get("compliant", False)),
        "warnings": [str(w) for w in (data.get("warnings") or [])],
    }


def check_story(story: dict, style_rules: list[dict], client: anthropic.Anthropic | None = None) -> dict:
    """Check a single story's prose against house style rules. Returns
    {compliant, warnings}. Never raises — an API failure fails open (compliant,
    no warnings) rather than closed, since an unactionable "check failed to run"
    warning would otherwise waste a rewrite call in the revise pass for nothing."""
    if not style_rules:
        return {"compliant": True, "warnings": []}
    client = client or anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
    user_prompt = (
        f"Headline: {story.get('headline', '')}\n\n"
        f"Standfirst: {story.get('standfirst', '')}\n\n"
        f"Body:\n{story.get('body', '')}"
        # No editorial note: it's an internal note to the editor, not copy, and
        # checking it produced "remove the editorial note" warnings that the
        # revise pass then acted on (2026-12-03 test run)
    )
    try:
        message = client.messages.create(
            model=MODEL,
            max_tokens=MAX_TOKENS,
            output_config={"effort": EFFORT, "format": OUTPUT_FORMAT},
            # Identical for every story in a run, so it caches (~3.7k tokens,
            # well over Haiku 5.5's 512-token minimum)
            system=[cached_block(_system_prompt(style_rules))],
            messages=[{"role": "user", "content": user_prompt}],
        )
        log_cache_usage("style_check", message)
        if message.stop_reason == "max_tokens":
            # Truncated JSON would surface as a bogus "could not be parsed"
            # warning — treat truncation like an API failure and fail open,
            # consistent with this check's philosophy (see docstring).
            print(f"Warning: style check response truncated for {story.get('headline', '')!r} — failing open")
            return {"compliant": True, "warnings": []}
        return _parse_response(response_text(message))
    except Exception as e:
        print(f"Warning: style check failed for {story.get('headline', '')!r}: {e}")
        return {"compliant": True, "warnings": []}


def check_briefing(briefing: dict, style_rules: list[dict]) -> dict:
    """Run the style check over every story in a generated briefing, attaching
    a 'style_check' field to each. Mutates and returns the briefing."""
    client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
    for story in briefing.get("stories", []):
        story["style_check"] = check_story(story, style_rules, client=client)
    return briefing
