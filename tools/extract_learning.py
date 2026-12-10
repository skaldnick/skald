"""
Post-session learning tool. Runs automatically on push to data/<beat>/feedback/ via
.github/workflows/extract_learning.yml — can also be run manually after a session.

Usage:
    python tools/extract_learning.py --beat payments              # most recent feedback file
    python tools/extract_learning.py --beat payments --date 2026-04-14
    python tools/extract_learning.py --beat payments --all        # all feedback files

What it does:
  1. Calls Claude to propose style rules from editorial diffs and notes. Each
     proposal carries a `scope`: core (a principle of good writing, shared by every
     beat) or house (this publication's own convention); see
     generator/style_rules.py. A proposal that revises an existing rule (rather than
     adding a new one) carries a `supersedes: <id>` field naming the rule it replaces.
  2. Appends new proposals (deduped against accepted and already-pending rules)
     to data/<beat>/proposed_style_rules.yaml.

Proposals sit in that queue until reviewed in the dashboard's "Proposed style
rules" section, where they can be edited, re-scoped or dropped before being promoted
into prompts/core_style_rules.yaml or the beat's house file,
prompts/<beat>/style_rules.yaml. A promoted rule with `supersedes: <id>`
replaces that rule in place (same id, new date/text) rather than appending
alongside it.

Note: recently_covered.yaml and recently_rejected.yaml are updated
automatically by the dashboard on publish. This tool focuses on style rules.
"""

import argparse
import json
import os
import re
import sys
from pathlib import Path

import anthropic
import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

from generator import beats, style_rules  # noqa: E402
from generator.client import response_text  # noqa: E402


def _try_github_feedback(beat: str, date_str: str) -> dict | None:
    """Fetch a feedback file from the GitHub pipeline repo, if available."""
    load_dotenv(ROOT / ".env", override=True)
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        return None
    try:
        import base64
        import requests
        pipeline_repo = os.environ.get("GITHUB_PIPELINE_REPO", "skaldnick/skald")
        branch = os.environ.get("GITHUB_BRANCH", "main")
        url = f"https://api.github.com/repos/{pipeline_repo}/contents/{beats.feedback(beat, date_str)}"
        resp = requests.get(url, headers={"Authorization": f"token {token}"}, params={"ref": branch})
        if resp.status_code == 200:
            content = base64.b64decode(resp.json()["content"]).decode()
            return json.loads(content)
    except Exception as e:
        print(f"GitHub fetch failed: {e}", file=sys.stderr)
    return None


def load_feedback_file(beat: str, path: Path) -> dict | None:
    """Load a feedback JSON from local path, falling back to GitHub."""
    if path.exists():
        return json.loads(path.read_text())
    date_str = path.stem  # filename without extension
    print(f"Local file not found: {path} — trying GitHub…", file=sys.stderr)
    return _try_github_feedback(beat, date_str)


def load_style_rules(beat: str) -> list[dict]:
    """Core and house rules, each tagged with its layer."""
    return style_rules.load(beat)


def load_proposed_rules(beat: str) -> list[dict]:
    path = beats.local(beats.proposed_style_rules(beat))
    if not path.exists():
        return []
    raw = yaml.safe_load(path.read_text())
    return [r for r in (raw or []) if isinstance(r, dict)]


def _normalize(rule_text: str) -> str:
    return re.sub(r"\s+", " ", rule_text.strip().lower())


def _parse_proposed_yaml(text: str) -> list[dict]:
    """Parse Claude's raw YAML response into a list of {date, rule, supersedes} dicts."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        cleaned = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:])
    try:
        raw = yaml.safe_load(cleaned)
    except yaml.YAMLError:
        return []
    return [r for r in (raw or []) if isinstance(r, dict) and r.get("rule")]


def append_proposed_rules(beat: str, new_rules: list[dict]) -> int:
    """Dedupe new_rules against accepted and already-pending rules, then append
    the remainder to the proposed-rules queue. Returns the number actually added."""
    existing = load_style_rules(beat)
    pending = load_proposed_rules(beat)
    seen = {_normalize(r["rule"]) for r in existing + pending if r.get("rule")}
    valid_ids = {r["id"] for r in existing if isinstance(r.get("id"), int)}

    added = []
    for r in new_rules:
        key = _normalize(r["rule"])
        if key in seen:
            continue
        seen.add(key)
        # A supersedes id must point at a rule that actually exists — a
        # hallucinated or already-superseded id would otherwise silently
        # replace the wrong rule (or nothing) when this is promoted.
        supersedes = r.get("supersedes")
        supersedes = supersedes if isinstance(supersedes, int) and supersedes in valid_ids else None
        # Block-scalar rule values parse with a trailing newline — strip so the
        # queue file and the dashboard's one-rule-per-line textbox stay clean.
        # Unknown or missing scope defaults to house, which only affects this beat
        scope = r.get("scope") if r.get("scope") in style_rules.LAYERS else "house"
        entry = {"date": str(r.get("date", "")), "scope": scope, "rule": str(r["rule"]).strip()}
        if supersedes is not None:
            entry["supersedes"] = supersedes
        added.append(entry)

    if added:
        pending.extend(added)
        payload = (
            "# Proposed style rules awaiting editorial review.\n"
            "# Populated automatically by tools/extract_learning.py (via GitHub Actions on push\n"
            f"# to {beats.feedback_dir(beat)}/). Review and promote/edit in the dashboard's 'Proposed style\n"
            f"# rules' section — accepted rules move to {beats.core_style_rules()} (scope: core)\n"
            f"# or {beats.style_rules(beat)} (scope: house).\n"
            + yaml.dump(pending, allow_unicode=True, sort_keys=False)
        )
        path = beats.local(beats.proposed_style_rules(beat))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(payload)

    return len(added)


def propose_style_rules(beat: str, feedback_list: list[dict]) -> str:
    """Call Claude to propose style rules from editorial diffs and notes. Returns raw YAML string."""
    diffs = []
    notes = []
    for feedback in feedback_list:
        for story in feedback["stories"]:
            approved = story.get("decision") == "Approve"
            # Diffs only from approved stories — edits to a story that was then
            # rejected anyway aren't a reliable statement of house style. Notes
            # count either way: a rejection note is often the editor's clearest
            # statement of a selection rule they want applied in future.
            if approved and story.get("diff"):
                diffs.append(f"[{feedback['date']}]\n{story['diff']}")
            if story.get("notes"):
                tag = "" if approved else " (note on a REJECTED story — likely a story-selection rule, not a style rule)"
                notes.append(f"[{feedback['date']}]{tag} {story['notes']}")

    if not diffs and not notes:
        return ""

    existing_rules = load_style_rules(beat)
    pending_rules = load_proposed_rules(beat)
    existing_text = style_rules.prompt_text(existing_rules, numbered=True) or "(none yet)"
    pending_text = (
        "\n".join(f"- {r['rule']}" for r in pending_rules)
        if pending_rules
        else "(none)"
    )

    diffs_text = "\n\n".join(diffs) if diffs else "(none)"
    notes_text = "\n".join(notes) if notes else "(none)"
    prompt = "\n".join([
        "You are analysing editorial diffs and editor notes to extract style rules for a content",
        "generation system.",
        "",
        f"The diffs below show how a human editor changed AI-generated content for a {beats.label(beat)}",
        "briefing. The notes are the editor's own written explanation of what they changed and",
        "why, taken from the same review session — treat a note as a direct, authoritative statement of",
        "a rule, not something to infer. Where a note and a diff describe the same edit, prefer the",
        "note's wording of the rule over inferring it from the diff alone.",
        "",
        "Focus on:",
        '- Vocabulary or phrasing substitutions (e.g. "X" -> "Y")',
        "- Structural patterns (e.g. how standfirsts lead)",
        "- Punctuation preferences",
        "- Voice or register choices",
        "- Story-selection judgments from rejection notes (eg, kinds of stories to skip",
        "  or deprioritise) — phrase these as selection rules",
        "",
        "Ignore:",
        "- One-off factual corrections",
        "- Changes that are just different, not demonstrably better",
        "- Rules already covered, unchanged, by the existing or pending lists below",
        "",
        "Scope: give every rule a `scope`. Use core for a principle of good writing that",
        "would hold for any publication (structure, clarity, directness, attribution,",
        "sentence construction). Use house for this publication's own convention: how it",
        "writes dates, numbers, currencies, spellings, names and terms, and anything",
        "specific to its subject or region. If unsure, use house.",
        "",
        "Revisions: each existing rule below is shown with its id in brackets, e.g. [12].",
        "If a diff or note shows the editor doing something a current rule would forbid or",
        "not cover — narrowing it, widening it, reversing it, or replacing vague wording with",
        "a precise version — propose the revised rule with a `supersedes: <id>` field naming",
        "the rule it replaces, rather than treating this as a fresh, unrelated rule or ignoring",
        "it as a duplicate. Only set supersedes when the new rule is meant to replace the old",
        "one's guidance outright; omit it entirely for a genuinely new rule. A house rule",
        "may supersede a core rule: it then overrides that core rule for this publication",
        "only.",
        "",
        f"Existing (accepted) rules:\n{existing_text}",
        "",
        f"Pending rules (already proposed, awaiting editor review — do not repropose these):\n{pending_text}",
        "",
        f"Editor notes to analyse:\n{notes_text}",
        "",
        f"Diffs to analyse:\n{diffs_text}",
        "",
        "Output a YAML list of proposed rules only, one per pattern observed. Write each",
        "rule as a literal block scalar (the | character), never a double-quoted string —",
        "rule text routinely contains quote marks or colons, which break quoted YAML",
        "scalars. Format:",
        '- date: "YYYY-MM-DD"',
        "  scope: core  # or house",
        "  rule: |",
        "    ...",
        "  supersedes: 12  # omit this line entirely unless this rule replaces existing rule [12]",
        "",
        "Use the date of the note or diff the rule comes from. Be specific and actionable.",
        "Output only the YAML, no explanation.",
    ])

    load_dotenv(ROOT / ".env", override=True)
    client = anthropic.Anthropic()
    message = client.messages.create(
        model="claude-sonnet-5-5",
        # Sonnet 5.5 thinks by default, and thinking counts against max_tokens
        max_tokens=16000,
        output_config={"effort": "high"},
        messages=[{"role": "user", "content": prompt}],
    )
    return response_text(message).strip()


def main():
    parser = argparse.ArgumentParser(description="Extract learning from editorial feedback")
    parser.add_argument("--beat", required=True, choices=beats.list_beats(), help="Beat whose feedback to process")
    parser.add_argument("--date", help="Process a specific date (YYYY-MM-DD)")
    parser.add_argument("--all", action="store_true", help="Process all feedback files")
    args = parser.parse_args()
    beat = args.beat
    feedback_dir = beats.local(beats.feedback_dir(beat))

    if args.all:
        feedback_files = sorted(feedback_dir.glob("*.json"))
    elif args.date:
        feedback_files = [feedback_dir / f"{args.date}.json"]
    else:
        # Default: most recent local file, or yesterday/today if none found
        local_files = sorted(feedback_dir.glob("*.json"))
        feedback_files = local_files[-1:] if local_files else []

    if not feedback_files:
        print("No local feedback files found. Specify --date YYYY-MM-DD to fetch from GitHub.", file=sys.stderr)
        sys.exit(1)

    feedback_list = []
    for path in feedback_files:
        feedback = load_feedback_file(beat, path)
        if feedback is None:
            print(f"Not found locally or on GitHub: {path.stem}", file=sys.stderr)
            continue
        feedback_list.append(feedback)
        print(f"Loaded feedback for {feedback['date']} ({len(feedback.get('stories', []))} stories)")

    if not feedback_list:
        print("No feedback loaded.", file=sys.stderr)
        sys.exit(1)

    print("\nNote: recently_covered.yaml and recently_rejected.yaml are updated automatically")
    print("by the dashboard on publish. Skipping that step here.\n")

    print("Proposing style rules from diffs and notes…\n")
    proposed_text = propose_style_rules(beat, feedback_list)

    if not proposed_text:
        print("No new rules proposed (no diffs or notes found).")
        return

    parsed = _parse_proposed_yaml(proposed_text)
    if not parsed:
        print("Claude's response could not be parsed as YAML — nothing queued. Raw response:\n")
        print(proposed_text)
        sys.exit(1)

    added_count = append_proposed_rules(beat, parsed)
    print(f"--- Claude proposed {len(parsed)} rule(s); {added_count} new (after dedup) queued to "
          f"{beats.proposed_style_rules(beat)} ---\n")
    print(proposed_text)
    print("\nReview in the dashboard's 'Proposed style rules' section.")


if __name__ == "__main__":
    main()
