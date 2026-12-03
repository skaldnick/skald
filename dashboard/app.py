import difflib
import json
import os
import re
from functools import partial
from datetime import datetime
from pathlib import Path

import anthropic
import gradio as gr
import yaml

from dashboard import github_api
from dashboard import x_api
from generator import beats
from generator import style_rules as rules_lib

MAX_STORIES = 5
X_CHAR_LIMIT = 280
DEMO_MODE = os.environ.get("DEMO_MODE", "false").lower() == "true"
# Published briefings live at <SITE_BASE_URL>/<beat's site_section>/<date>/
SITE_BASE_URL = os.environ.get("SITE_BASE_URL", "https://vikingmedia.org/skald").rstrip("/")
ROOT = Path(__file__).parent.parent


def proposed_rules_header(beat: str) -> str:
    return (
        "# Proposed style rules awaiting editorial review.\n"
        "# Populated automatically by tools/extract_learning.py (via GitHub Actions on push\n"
        f"# to {beats.feedback_dir(beat)}/). Review and promote/edit in the dashboard's 'Proposed style\n"
        f"# rules' section — accepted rules move to {beats.core_style_rules()} (scope: core)\n"
        f"# or {beats.style_rules(beat)} (scope: house).\n"
    )


# Settings-tab files: (label, path for a given beat)
SETTINGS_FILES = [
    ("System prompt", lambda b: f"{beats.prompts_dir(b)}/system.yaml"),
    ("Story prompt", lambda b: f"{beats.prompts_dir(b)}/story.yaml"),
    ("Core style rules (shared by every beat)", lambda b: beats.core_style_rules()),
    ("House style rules", beats.style_rules),
    ("Sources", beats.beat_config),
    ("Keyword filters", beats.filters_config),
]


def _default_beat() -> str:
    """DEFAULT_BEAT if set, else the first active beat, else the first beat."""
    names = beats.list_beats()
    wanted = os.environ.get("DEFAULT_BEAT")
    if wanted in names:
        return wanted
    active = beats.list_beats(active_only=True)
    return (active or names)[0]


def _beat_cfg(beat: str) -> dict:
    """A beat's config, read through the repo like every other dashboard file.
    Not generator.beats.load_beat: on the hosted Space a beat created from the
    Settings tab is in the GitHub repo minutes before it's on the Space's disk."""
    text = _read_repo_text(beats.beat_config(beat))
    cfg = yaml.safe_load(text) if text else None
    return cfg if isinstance(cfg, dict) else {}


def _beat_title(beat: str) -> str:
    return _beat_cfg(beat).get("title") or beat


def _beat_label(beat: str) -> str:
    cfg = _beat_cfg(beat)
    return cfg.get("label") or cfg.get("title") or beat


def _site_post(beat: str, date_str: str) -> str:
    """site/content/<section>/<date>.md; same rule as generator.beats.site_post."""
    return f"site/content/{_beat_cfg(beat).get('site_section') or beat}/{date_str}.md"


def briefing_url(beat: str) -> str:
    section = _beat_cfg(beat).get("site_section") or beat
    return f"{SITE_BASE_URL}/{section}/{datetime.now().strftime('%Y-%m-%d')}/"


def load_draft(beat: str) -> dict | None:
    """Load today's structured YAML draft. Returns parsed dict or None."""
    date_str = datetime.now().strftime("%Y-%m-%d")
    path = beats.draft(beat, date_str)
    if github_api.available():
        text, _ = github_api.read_file(path, repo=github_api.GITHUB_PIPELINE_REPO)
        if not text:
            return None
    else:
        local = beats.local(path)
        if not local.exists():
            return None
        text = local.read_text()
    data = yaml.safe_load(text)
    return data if isinstance(data, dict) and "stories" in data else None


def _assemble_web_story(headline: str, standfirst: str, body: str, sources: str) -> str:
    """Assemble the web-published markdown for one story."""
    parts = [f"**{headline.strip()}**", f"*{standfirst.strip()}*", body.strip()]
    if sources.strip():
        parts.append(f"*Sources: {sources.strip()}*")
    return "\n\n".join(parts)


def _fill_missing_sources(beat: str, sources_list: list[str]) -> list[str]:
    """Restore any story's sources that came back empty from the hidden
    per-story gr.State, using today's draft (matched by story index). Sources
    aren't editable in the UI, so the draft is always the right value, and the
    State can be silently lost on a long-open session while the visible
    textboxes keep their content client-side. That published the 2026-10-22 and
    2026-11-10 briefings with every story's source links missing, and the
    resulting feedback diffs then taught extract_learning.py a bogus "don't add
    source citations" rule."""
    if all((src or "").strip() for src in sources_list):
        return sources_list
    draft = load_draft(beat)
    draft_stories = draft.get("stories", []) if draft else []
    filled = []
    for i, src in enumerate(sources_list):
        if not (src or "").strip() and i < len(draft_stories):
            src = (draft_stories[i].get("sources") or "").strip()
        filled.append(src)
    return filled


def compute_diff(original: str, edited: str) -> str:
    orig_lines = original.splitlines(keepends=True)
    edit_lines = edited.splitlines(keepends=True)
    return "".join(difflib.unified_diff(orig_lines, edit_lines, fromfile="original", tofile="edited"))


def on_trigger_generation(beat: str):
    if not github_api.available():
        return "*GITHUB_TOKEN not set — cannot trigger workflow.*"
    ok = github_api.dispatch_workflow("generate.yml", inputs={"beat": beat})
    if ok:
        return "*Workflow triggered — draft will be ready in ~3 minutes. Click **Load draft** when ready.*"
    return "*Failed to trigger workflow. Check that GITHUB_TOKEN has `actions:write` permission.*"


def on_load_draft(beat: str):
    data = load_draft(beat)
    date_str = datetime.now().strftime("%B %-d, %Y")

    if not data:
        header = f"*No draft found for {datetime.now().strftime('%Y-%m-%d')}.*"
        outputs = [header, "", ""]
        for _ in range(MAX_STORIES):
            outputs += ["", "", "", "", "", "", "Approve", ""]
        return outputs

    stories = data.get("stories", [])
    # `or ""` not a .get default: an empty `title:` key parses as None, and
    # None.strip() would crash the load handler.
    title = (data.get("title") or "").strip()
    social = (data.get("social_post") or "").strip().replace("{link}", briefing_url(beat)).rstrip(".")
    header = f"### {_beat_title(beat)} — {date_str}"
    if data.get("status") == "needs_review":
        reasons_md = "".join(f"\n- {r}" for r in data.get("status_reasons") or [])
        header += f"\n\n⚠️ **Needs review — not ready for unattended publish**{reasons_md}"
    outputs = [header, title, social]

    for i in range(MAX_STORIES):
        if i < len(stories):
            s = stories[i]
            revision = s.get("revision") or {}
            revision_summary = revision.get("summary") or []
            if revision_summary:
                # A resolved revision's summary lines are fixes (✓). An unresolved
                # one's are problems that remain (⚠️), never shown under a tick.
                # Drafts from before 2026-11-24 mixed unfixed replacement flags
                # into a "resolved" summary as "Note: the replacement was also
                # flagged — ..." lines; those are shown as ⚠️ too.
                resolved = revision.get("resolved", True)
                warning_md = ""
                for w in revision_summary:
                    if resolved and not w.startswith("Note: the replacement was also flagged"):
                        warning_md += f"\n\n✓ **Auto-corrected:** {w}"
                    else:
                        warning_md += f"\n\n⚠️ **Not resolved:** {w}"
                warning_md += "".join(f"\n\n⚠️ **Still flagged:** {w}" for w in revision.get("remaining") or [])
            else:
                v_warnings = (s.get("verification") or {}).get("warnings") or []
                sc_warnings = (s.get("style_check") or {}).get("warnings") or []
                warning_md = "".join(f"\n\n⚠️ **Verification flagged:** {w}" for w in v_warnings)
                warning_md += "".join(f"\n\n⚠️ **Style flagged:** {w}" for w in sc_warnings)
            # Weekdays corrected mechanically (generator/dates.py), whatever else happened
            warning_md += "".join(f"\n\n✓ **Weekday corrected:** {w}" for w in s.get("date_fixes") or [])
            sources = s.get("sources", "").strip()
            outputs += [
                f"*Editorial note: {s.get('editorial_note', '').strip()}*{warning_md}",
                s.get("headline", "").strip(),
                s.get("standfirst", "").strip(),
                s.get("body", "").strip(),
                sources,
                sources,
                "Approve",
                "",
            ]
        else:
            outputs += ["", "", "", "", "", "", "Approve", ""]
    return outputs


def _update_yaml_in_pipeline_repo(path: str, date_str: str, headlines: list[str], commit_msg: str) -> bool:
    """Append a dated list of headlines to a YAML file in the pipeline repo."""
    if github_api.available():
        text, _ = github_api.read_file(path, repo=github_api.GITHUB_PIPELINE_REPO)
        entries = yaml.safe_load(text or "") or []
    else:
        local_path = ROOT / path
        entries = yaml.safe_load(local_path.read_text()) if local_path.exists() else []

    entries = [e for e in (entries or []) if isinstance(e, dict)]
    existing = next((e for e in entries if e.get("date") == date_str), None)
    if existing is None:
        entries.append({"date": date_str, "stories": list(headlines)})
    else:
        # Merge, never replace: a same-day republish (eg, after approving one
        # more story) must add its headlines, but un-approving a story on
        # republish shouldn't remove a headline that was genuinely published
        # earlier in the day — once covered, always covered.
        current = existing.setdefault("stories", [])
        new = [h for h in headlines if h not in current]
        if not new:
            return True  # nothing to add — skip the no-op commit
        current.extend(new)
    entries.sort(key=lambda e: e.get("date", ""))
    payload = (
        "# Updated automatically by the editorial dashboard.\n"
        + yaml.dump(entries, allow_unicode=True, sort_keys=False)
    )

    if github_api.available():
        return github_api.write_file(path, payload, commit_msg, repo=github_api.GITHUB_PIPELINE_REPO)
    else:
        local_path = ROOT / path
        local_path.parent.mkdir(parents=True, exist_ok=True)
        local_path.write_text(payload)
        return True


def _read_repo_yaml_list(path: str) -> list[dict]:
    """Read a YAML list of dicts from the pipeline repo (or local filesystem)."""
    if github_api.available():
        text, _ = github_api.read_file(path, repo=github_api.GITHUB_PIPELINE_REPO)
    else:
        local_path = ROOT / path
        text = local_path.read_text() if local_path.exists() else None
    entries = yaml.safe_load(text) if text else []
    return [e for e in (entries or []) if isinstance(e, dict)]


def _write_repo_yaml_list(path: str, entries: list[dict], header: str, commit_msg: str) -> bool:
    payload = header + yaml.dump(entries, allow_unicode=True, sort_keys=False)
    if github_api.available():
        return github_api.write_file(path, payload, commit_msg, repo=github_api.GITHUB_PIPELINE_REPO)
    local_path = ROOT / path
    local_path.parent.mkdir(parents=True, exist_ok=True)
    local_path.write_text(payload)
    return True


def _read_repo_text(path: str) -> str | None:
    """Read a file's raw text, with no YAML parsing. Settings-tab files rely on
    literal block scalars that yaml.safe_load/yaml.dump would reformat away on
    a round trip, so — unlike _read_repo_yaml_list — this returns exactly what's
    on disk/in the repo."""
    if github_api.available():
        text, _ = github_api.read_file(path, repo=github_api.GITHUB_PIPELINE_REPO)
        return text
    local_path = ROOT / path
    return local_path.read_text() if local_path.exists() else None


def _write_repo_text(path: str, content: str, commit_msg: str) -> bool:
    """Write raw text back verbatim — see _read_repo_text."""
    if github_api.available():
        return github_api.write_file(path, content, commit_msg, repo=github_api.GITHUB_PIPELINE_REPO)
    local_path = ROOT / path
    local_path.parent.mkdir(parents=True, exist_ok=True)
    local_path.write_text(content)
    return True


def _rule_snippet(rule_text: str, limit: int = 60) -> str:
    text = re.sub(r"\s+", " ", rule_text.strip())
    return text[:limit] + ("…" if len(text) > limit else "")


NO_PENDING_RULES_MSG = "No proposed rules pending review."


def on_load_proposed_rules(beat: str):
    """Returns (textbox text, status message). The empty-queue message goes to
    the status line, never the textbox: everything in the textbox is promoted
    as a rule on save, which is how this message got saved as rules 63, 71 and
    72 when Save was clicked on an empty queue."""
    proposed = _read_repo_yaml_list(beats.proposed_style_rules(beat))
    if not proposed:
        return "", NO_PENDING_RULES_MSG
    # Show what an existing rule currently says next to a proposal that would
    # replace it, so the editor doesn't have to cross-reference the rule files
    # by id — the snippet is just context and is discarded again on save.
    by_id = {r["id"]: r for r in rules_lib.load(beat, read=_read_repo_text) if isinstance(r.get("id"), int)}
    lines = []
    for r in proposed:
        if not r.get("rule"):
            continue
        # core = shared by every beat; house = this publication only. The editor
        # can change the word before saving. Older proposals have no scope.
        scope = r.get("scope") if r.get("scope") in rules_lib.LAYERS else "house"
        tag = f"[{scope} {r.get('date', '')}"
        supersedes = r.get("supersedes")
        if isinstance(supersedes, int):
            tag += f" supersedes #{supersedes}"
            if supersedes in by_id:
                tag += f': "{_rule_snippet(by_id[supersedes]["rule"])}"'
        # One rule per line: the textbox is split on newlines at save, so a
        # rule's own line breaks (extract_learning writes block scalars) must
        # be collapsed here. Before 2026-12-03 they weren't, and three-, four-
        # and five-line rules were saved as that many fragmentary "rules"
        # (payments rules 46-55 and 78-85).
        lines.append(f"{tag}] {' '.join(r['rule'].split())}")
    return "\n".join(lines), ""


def on_save_reviewed_rules(beat: str, text: str):
    """Promote whatever remains in the review textbox into style rules, then clear
    the pending queue — lines the editor deleted are treated as rejected.

    A line's tag says where it goes: "[core 2026-12-03] ..." to the core rules
    every beat shares, "[house 2026-12-03] ..." to this beat's house rules. A
    line with no scope (typed by hand, or from an older proposal) goes to house,
    which can only affect this beat. "supersedes #N" replaces rule N in place
    (same id, new date/text) when N is in the same layer; a house rule
    superseding a core rule is added to house as an override for this beat,
    leaving the core rule untouched for the others. Everything else is appended
    with a fresh id, unique across every rule file (generator/style_rules.py)."""
    line_re = re.compile(
        r"^\[\s*(core|house)?\s*(\d{4}-\d{2}-\d{2})?\s*"
        r"(?:supersedes\s+#(\d+)(?::[^\]]*)?)?\]\s*(.+)$"
    )
    today = datetime.now().strftime("%Y-%m-%d")
    parsed = []
    for line in text.splitlines():
        line = line.strip().lstrip("-").strip()
        # Also skip the message itself, in case a tab opened before this fix
        # still shows it in the textbox.
        if not line or line == NO_PENDING_RULES_MSG:
            continue
        m = line_re.match(line)
        if m and (m.group(1) or m.group(2) or m.group(3)):
            scope, date, supersedes, rule = m.group(1), m.group(2), m.group(3), m.group(4).strip()
            parsed.append({
                "layer": scope or "house", "date": date or today, "rule": rule,
                "supersedes": int(supersedes) if supersedes else None,
            })
        else:
            parsed.append({"layer": "house", "date": today, "rule": line, "supersedes": None})

    counts = {"core": [0, 0], "house": [0, 0]}  # [added, revised]
    if parsed:
        layers = {layer: _read_repo_yaml_list(rules_lib.path_for(layer, beat)) for layer in rules_lib.LAYERS}
        next_id = rules_lib.next_id(read=_read_repo_text)
        for p in parsed:
            rules = layers[p["layer"]]
            by_id = {r["id"]: i for i, r in enumerate(rules) if isinstance(r.get("id"), int)}
            if p["supersedes"] is not None and p["supersedes"] in by_id:
                rules[by_id[p["supersedes"]]] = {"id": p["supersedes"], "date": p["date"], "rule": p["rule"]}
                counts[p["layer"]][1] += 1
            else:
                rules.append({"id": next_id, "date": p["date"], "rule": p["rule"]})
                next_id += 1
                counts[p["layer"]][0] += 1

        for layer, (added, revised) in counts.items():
            if not (added or revised):
                continue
            what = ", ".join(x for x in (f"add {added}" if added else "", f"revise {revised}" if revised else "") if x)
            if not _write_repo_yaml_list(
                rules_lib.path_for(layer, beat), layers[layer], rules_lib.HEADERS[layer],
                f"Reviewed {layer} style rules ({beat}): {what}",
            ):
                return f"Error saving {layer} style rules."

    if not _write_repo_yaml_list(
        beats.proposed_style_rules(beat), [], proposed_rules_header(beat), "Clear reviewed style rule proposals",
    ):
        return f"Saved {len(parsed)} style rule(s), but failed to clear the pending queue — clear it manually."

    if parsed:
        parts = [
            f"{layer}: " + ", ".join(x for x in (f"added {a}" if a else "", f"revised {r}" if r else "") if x)
            for layer, (a, r) in counts.items() if a or r
        ]
        return f"Saved style rules ({'; '.join(parts)}). Pending queue cleared."
    return "No rules accepted — pending queue cleared."


def on_load_setting(path_for, beat: str) -> str:
    path = path_for(beat)
    text = _read_repo_text(path)
    return text if text is not None else f"# Could not load {path} — file not found or read failed."


def on_save_setting(path_for, beat: str, text: str) -> str:
    """Validate as YAML, then write back exactly as typed — never reformatted,
    per _read_repo_text/_write_repo_text above."""
    path = path_for(beat)
    try:
        yaml.safe_load(text)
    except yaml.YAMLError as e:
        return f"Not saved — invalid YAML: {e}"
    if not _write_repo_text(path, text, f"Update {path} via dashboard Settings"):
        return f"Error saving {path}."
    return f"Saved {path}."


BEAT_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,40}$")


def on_create_beat(name: str, title: str, copy_from: str):
    """Create a beat by copying another beat's config, filters, prompts and style
    rules. Text is copied verbatim (never YAML round-tripped, which would strip
    the prompts' block scalars), except for a few top-level config lines that
    are rewritten by pattern. Returns (status, beat dropdown, copy-from dropdown)."""
    name, title = (name or "").strip(), (title or "").strip()
    no_change = (gr.update(), gr.update())
    existing = beats.list_beats()
    if not BEAT_NAME_RE.match(name) or name.endswith("_filters"):
        return ("Name must be lower case letters, digits and hyphens (eg, asian-insurance).",) + no_change
    if name in existing or _read_repo_text(beats.beat_config(name)) is not None:
        return (f"A beat called {name} already exists.",) + no_change
    if not title:
        return ("Give the beat a title.",) + no_change
    if copy_from not in existing:
        return ("Choose a beat to copy from.",) + no_change

    config = _read_repo_text(beats.beat_config(copy_from)) or ""
    replacements = {
        "name": name,
        "title": title,
        "label": title,
        "active": "false",
        "site_section": name,
    }
    for key, value in replacements.items():
        line = f"{key}: {value}"
        config, n = re.subn(rf"^{key}:.*$", line, config, count=1, flags=re.MULTILINE)
        if not n:
            config = line + "\n" + config
    # The source description is the old beat's, so flag it rather than keep it
    config = re.sub(
        r"^description:.*(?:\n[ \t]+.*)*",
        "description: TODO — one-line description of this beat",
        config, count=1, flags=re.MULTILINE,
    )

    files = {beats.beat_config(name): config}
    for path_for in (
        beats.filters_config,
        lambda b: f"{beats.prompts_dir(b)}/system.yaml",
        lambda b: f"{beats.prompts_dir(b)}/story.yaml",
        beats.style_rules,
    ):
        text = _read_repo_text(path_for(copy_from))
        if text is not None:
            files[path_for(name)] = text

    written = []
    for rel, text in files.items():
        if not _write_repo_text(rel, text, f"Create beat {name} (copied from {copy_from})"):
            return (f"Error writing {rel}. Written so far: {', '.join(written) or 'nothing'}.",) + no_change
        written.append(rel)

    choices = sorted(set(existing) | {name})
    note = (
        " The hosted dashboard restarts to pick up the new files in a few minutes."
        if github_api.available() else ""
    )
    return (
        f"Created **{name}** from {copy_from}: {', '.join(f'`{w}`' for w in written)}.{note}",
        gr.update(choices=choices, value=name),
        gr.update(choices=choices),
    )


def _save_feedback(beat, headlines, standfirsts, bodies, sources_list, decisions, notes) -> str:
    """Write the day's edit diffs, decisions and notes to data/<beat>/feedback/. Called
    by the Save feedback button and automatically on publish, so the learning
    loop never misses a session because Save wasn't clicked."""
    original_data = load_draft(beat)
    original_stories = original_data.get("stories", []) if original_data else []

    date_str = datetime.now().strftime("%Y-%m-%d")
    records = []
    for i, (headline, standfirst, body, sources, decision, note) in enumerate(
        zip(headlines, standfirsts, bodies, sources_list, decisions, notes)
    ):
        if not headline.strip():
            continue
        # Sources are left out of both sides: the editor can't edit them, so any
        # difference there is never an editorial change, and a vanished source
        # line otherwise reads to extract_learning.py like the editor deleting
        # it from the article.
        edited = _assemble_web_story(headline, standfirst, body, "")
        original = ""
        if i < len(original_stories):
            s = original_stories[i]
            original = _assemble_web_story(
                s.get("headline", ""), s.get("standfirst", ""),
                s.get("body", "").strip(), "",
            )
        records.append({
            "original": original,
            "edited": edited,
            "diff": compute_diff(original, edited),
            "decision": decision,
            "notes": note or None,
        })
    payload = json.dumps({"date": date_str, "beat": beat, "stories": records}, indent=2)
    path = beats.feedback(beat, date_str)

    if github_api.available():
        ok = github_api.write_file(
            path,
            payload,
            f"Save {beat} feedback {date_str}",
            repo=github_api.GITHUB_PIPELINE_REPO,
        )
        if not ok:
            return "Error saving feedback to GitHub."
    else:
        beats.local(path).parent.mkdir(parents=True, exist_ok=True)
        beats.local(path).write_text(payload)

    return f"Feedback saved — {len(records)} stories recorded."


def on_save(beat, *args):
    # args: headlines, standfirsts, bodies, sources_txts, decisions, reasons
    headlines = list(args[0:MAX_STORIES])
    standfirsts = list(args[MAX_STORIES:MAX_STORIES * 2])
    bodies = list(args[MAX_STORIES * 2:MAX_STORIES * 3])
    sources_list = list(args[MAX_STORIES * 3:MAX_STORIES * 4])
    decisions = list(args[MAX_STORIES * 4:MAX_STORIES * 5])
    notes = list(args[MAX_STORIES * 5:])
    return _save_feedback(beat, headlines, standfirsts, bodies, sources_list, decisions, notes)


def on_publish(beat, *args):
    briefing_title = args[0]
    rest = args[1:]
    headlines = list(rest[0:MAX_STORIES])
    standfirsts = list(rest[MAX_STORIES:MAX_STORIES * 2])
    bodies = list(rest[MAX_STORIES * 2:MAX_STORIES * 3])
    sources_list = _fill_missing_sources(beat, list(rest[MAX_STORIES * 3:MAX_STORIES * 4]))
    decisions = list(rest[MAX_STORIES * 4:MAX_STORIES * 5])
    notes = list(rest[MAX_STORIES * 5:])

    date_str = datetime.now().strftime("%Y-%m-%d")
    approved, rejected = [], []
    for headline, standfirst, body, sources, decision in zip(
        headlines, standfirsts, bodies, sources_list, decisions
    ):
        if not headline.strip():
            continue
        if decision == "Approve":
            approved.append((headline, standfirst, body, sources))
        else:
            rejected.append(headline)

    if not approved:
        return "No approved stories to publish."

    title = briefing_title.strip() or date_str
    body_md = "\n\n---\n\n".join(
        _assemble_web_story(h, sf, b, src) for h, sf, b, src in approved
    )
    # Front matter is built with yaml.dump, not an f-string — the title is model-
    # or editor-written prose that can contain quote marks or colons, either of
    # which breaks hand-quoted YAML (same failure class as the block-scalar rule
    # in CLAUDE.md's prompt conventions).
    front_matter = yaml.dump(
        {"title": title, "date": date_str, "draft": False, "beat": beat},
        allow_unicode=True, sort_keys=False, default_flow_style=False,
    )
    content = f"---\n{front_matter}---\n\n{body_md}"
    path = _site_post(beat, date_str)

    if github_api.available():
        ok = github_api.write_file(path, content, f"Publish {beat} briefing {date_str}")
        if not ok:
            return "Error publishing to GitHub."
    else:
        beats.local(path).parent.mkdir(parents=True, exist_ok=True)
        beats.local(path).write_text(content)

    approved_headlines = [h for h, *_ in approved]
    _update_yaml_in_pipeline_repo(
        beats.recently_covered(beat), date_str, approved_headlines,
        f"Update {beat} recently_covered {date_str}",
    )
    if rejected:
        _update_yaml_in_pipeline_repo(
            beats.recently_rejected(beat), date_str, rejected,
            f"Update {beat} recently_rejected {date_str}",
        )

    feedback_msg = _save_feedback(beat, headlines, standfirsts, bodies, sources_list, decisions, notes)
    return (
        f"Published {len(approved)} {'story' if len(approved) == 1 else 'stories'} to {path}. "
        + feedback_msg
    )


def on_post_to_x(social_post: str):
    post_text = social_post.strip()
    if not post_text:
        return "No social post text — nothing to post."
    if not x_api.available():
        return "X credentials not configured."
    ok, result = x_api.post_tweet(post_text)
    return f"Posted to X: {result}" if ok else f"X post failed: {result}"


# Country name <-> demonym/adjective pairs, so e.g. a headline saying "Greek fintech"
# doesn't cause a social post saying "Greece" to be flagged as an invented term.
COUNTRY_DEMONYMS = {
    "Austria": "Austrian", "Belgium": "Belgian", "Bulgaria": "Bulgarian",
    "Croatia": "Croatian", "Cyprus": "Cypriot", "Czechia": "Czech",
    "Denmark": "Danish", "Estonia": "Estonian", "Finland": "Finnish",
    "France": "French", "Germany": "German", "Greece": "Greek",
    "Hungary": "Hungarian", "Iceland": "Icelandic", "Ireland": "Irish",
    "Italy": "Italian", "Latvia": "Latvian", "Lithuania": "Lithuanian",
    "Luxembourg": "Luxembourgish", "Malta": "Maltese", "Netherlands": "Dutch",
    "Norway": "Norwegian", "Poland": "Polish", "Portugal": "Portuguese",
    "Romania": "Romanian", "Slovakia": "Slovak", "Slovenia": "Slovenian",
    "Spain": "Spanish", "Sweden": "Swedish", "Switzerland": "Swiss",
    "Turkey": "Turkish", "Britain": "British", "England": "English",
    # Asia-Pacific
    "Australia": "Australian", "Bangladesh": "Bangladeshi", "Cambodia": "Cambodian",
    "China": "Chinese", "India": "Indian", "Indonesia": "Indonesian",
    "Japan": "Japanese", "Korea": "Korean", "Malaysia": "Malaysian",
    "Mongolia": "Mongolian", "Myanmar": "Burmese", "Nepal": "Nepali",
    "Pakistan": "Pakistani", "Philippines": "Filipino", "Singapore": "Singaporean",
    "Taiwan": "Taiwanese", "Thailand": "Thai", "Vietnam": "Vietnamese",
    "Zealand": "Zealander", "Lanka": "Lankan",
}
COUNTRY_DEMONYMS.update({v: k for k, v in COUNTRY_DEMONYMS.items()})


def _flag_unlisted_terms(social_text: str, source_text: str, beat_title: str = "") -> list[str]:
    """Heuristic guard: capitalized words in the social post that don't appear anywhere
    in the approved headlines/standfirsts are surfaced as a warning. The model has been
    observed inventing plausible-sounding but fabricated stories to pad out a thin day,
    despite being told not to — this doesn't stop that, it just flags it for the editor
    before they post."""
    # The beat's own title words (eg, "European", "Payments") are fair game in any post
    stoplist = {"Plus", "Today", "Read", "The"} | set(re.findall(r"[A-Z][a-zA-Z]{2,}", beat_title))
    allowed = set(re.findall(r"[A-Z][a-zA-Z]{2,}", source_text))
    found = sorted(
        w for w in set(re.findall(r"[A-Z][a-zA-Z]{2,}", social_text))
        if w not in allowed and w not in stoplist and COUNTRY_DEMONYMS.get(w) not in allowed
    )
    return found


def on_regenerate(beat, *args):
    headlines = list(args[:MAX_STORIES])
    standfirsts = list(args[MAX_STORIES:MAX_STORIES * 2])
    decisions = list(args[MAX_STORIES * 2:])
    approved = [h for h, d in zip(headlines, decisions) if h.strip() and d == "Approve"]
    if not approved:
        return gr.update(), gr.update(), "*No approved stories — approve at least one story first.*"
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        return gr.update(), gr.update(), "*ANTHROPIC_API_KEY not set — enter title and social post manually.*"
    client = anthropic.Anthropic(api_key=api_key)
    headlines_text = "\n".join(f"- {h}" for h in approved)
    # Headline + standfirst, used only to widen the hallucination-check's allowed-terms
    # pool (not fed to the model) — standfirsts carry entity/company/country names that
    # get trimmed out of the deliberately short headline, causing false-positive flags.
    approved_context = "\n".join(
        f"- {h}\n  {s}" for h, s, d in zip(headlines, standfirsts, decisions) if h.strip() and d == "Approve"
    )
    link_suffix = f". Today's briefing → {briefing_url(beat)}"
    beat_label = _beat_label(beat)
    text_budget = X_CHAR_LIMIT - len(link_suffix)
    title_resp = client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=60,
        system=(
            f"You write concise briefing titles for a {beat_label} newsletter. "
            "Format: 4–8 words, semicolons separating topics. No quotes, no trailing punctuation. "
            "Example shape: 'Company results; regulator rule change; product delay', with the real names. "
            "Never editorialise about the feed itself (e.g. 'Thin feed', 'Quiet day') — describe the news, not the day."
        ),
        messages=[{"role": "user", "content": f"Generate a briefing title for these approved story headlines:\n\n{headlines_text}"}],
    )
    if len(approved) == 1:
        # A single approved story is where the model has been observed padding the post
        # with invented "Plus:" items rather than writing about just the one story as
        # instructed. Removing the "Plus:" option from the prompt entirely for this case
        # is a stronger guardrail than just telling it not to use one.
        social_system = (
            f"You write social posts for X (Twitter) for a {beat_label} newsletter. "
            f"Write no more than {text_budget} characters — the caller will append a fixed "
            f"{len(link_suffix)}-character link suffix ('. Today's briefing → <url>') to reach the {X_CHAR_LIMIT} total. "
            "There is exactly ONE approved story today. Write the entire post about that single story only. "
            "Do not add a 'Plus:' section or any other clause. Do not mention, tease, or imply any other story, "
            "company, country, or regulation under any circumstance — even if it would make the post feel fuller. "
            "Never flag or apologise for there being only one story (e.g. 'thin' day) — a single strong story "
            "stands on its own. No hashtags. No trailing punctuation. Output only the post text, nothing else."
        )
    else:
        social_system = (
            f"You write social posts for X (Twitter) for a {beat_label} newsletter. "
            f"Write no more than {text_budget} characters — the caller will append a fixed "
            f"{len(link_suffix)}-character link suffix ('. Today's briefing → <url>') to reach the {X_CHAR_LIMIT} total. "
            "Lead with the most interesting story. You MUST mention only stories from the approved headline list "
            "below — never invent, imply, or tease any topic, company, country, or regulation that is not one of "
            "the listed headlines, even to fill out a 'Plus:' clause. You may tease 2-3 of the listed headlines with "
            "'Plus:'. Never flag or apologise for the number of stories. No hashtags. No trailing punctuation. "
            "Output only the post text, nothing else."
        )
    social_resp = client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=100,
        system=social_system,
        messages=[{"role": "user", "content": f"Write an X social post for a briefing covering these stories:\n\n{headlines_text}"}],
    )
    social_text = social_resp.content[0].text.strip().rstrip(".")
    social = social_text + link_suffix
    unlisted = _flag_unlisted_terms(social_text, approved_context, _beat_title(beat))
    status = ""
    if unlisted:
        status = (
            f"*⚠️ Social post mentions terms not found in the approved headlines — "
            f"check for invented content before posting: {', '.join(unlisted)}*"
        )
    return title_resp.content[0].text.strip(), social, status


# --- UI ---

with gr.Blocks(title="Skald — Editorial Dashboard") as app:
    with gr.Row():
        gr.Markdown("# Skald — Editorial Dashboard")
        beat_dd = gr.Dropdown(
            choices=beats.list_beats(), value=_default_beat(), label="Beat",
            scale=0, min_width=220,
        )
    with gr.Tabs():
        with gr.Tab("Today"):
            with gr.Row():
                trigger_btn = gr.Button("Trigger generation", variant="secondary", scale=0)
                load_btn = gr.Button("Load draft", variant="primary", scale=0)

            header_md = gr.Markdown("*Checking for today's draft...*")

            groups = []
            editorial_note_mds = []
            headlines, standfirsts, bodies, sources_txts, sources_mds = [], [], [], [], []
            decisions, reasons = [], []

            for i in range(MAX_STORIES):
                with gr.Group() as grp:
                    with gr.Row():
                        gr.Markdown(f"#### Story {i + 1}")
                        dec = gr.Radio(["Approve", "Reject"], value="Approve", label="Decision", scale=0)
                    ed_note = gr.Markdown("")
                    headline = gr.Textbox(lines=1, label="Headline")
                    standfirst = gr.Textbox(lines=2, label="Standfirst")
                    body = gr.Textbox(lines=12, label="Body", show_label=True)
                    src_md = gr.Markdown(label="Sources")
                    src = gr.State("")
                    rsn = gr.Textbox(
                        placeholder="Notes — story selection, style, or rejection reason (optional)",
                        label="Notes",
                        lines=2,
                    )
                groups.append(grp)
                editorial_note_mds.append(ed_note)
                headlines.append(headline)
                standfirsts.append(standfirst)
                bodies.append(body)
                sources_txts.append(src)
                sources_mds.append(src_md)
                decisions.append(dec)
                reasons.append(rsn)

            with gr.Row():
                briefing_title_input = gr.Textbox(
                    placeholder="Briefing title — AI-drafted, edit before publishing",
                    label="Briefing title",
                    scale=1,
                    visible=not DEMO_MODE,
                )
                if not DEMO_MODE:
                    regen_btn = gr.Button("Re-generate", variant="secondary", scale=0)

            with gr.Row(visible=not DEMO_MODE):
                social_post_input = gr.Textbox(
                    placeholder="Social post for X — AI-drafted, edit before publishing",
                    label="Social post (X)",
                    lines=3,
                    scale=1,
                )
                post_x_btn = gr.Button("Post to X", variant="secondary", scale=0)
            if not DEMO_MODE:
                social_char_count = gr.Markdown(f"0 / {X_CHAR_LIMIT}")

            with gr.Row():
                status_md = gr.Markdown("")
                if not DEMO_MODE:
                    save_btn = gr.Button("Save feedback", variant="secondary", scale=0)
                    publish_btn = gr.Button("Publish approved", variant="primary", scale=0)

            if not DEMO_MODE:
                with gr.Group():
                    with gr.Row():
                        gr.Markdown("#### Proposed style rules")
                        load_rules_btn = gr.Button("Load proposed rules", variant="secondary", scale=0)
                        save_rules_btn = gr.Button("Save reviewed rules", variant="primary", scale=0)
                    proposed_rules_box = gr.Textbox(
                        label=(
                            "One rule per line — edit wording freely, delete a line to reject it. "
                            "[core] rules apply to every beat; [house] rules to this publication only. "
                            "Change the word to move a rule."
                        ),
                        placeholder="Click **Load proposed rules** to check for new rules extracted from recent feedback.",
                        lines=6,
                    )
                    rules_status_md = gr.Markdown("")

        if not DEMO_MODE:
            with gr.Tab("Settings"):
                gr.Markdown(
                    "Raw YAML for the generation pipeline, for the beat selected at the top of the "
                    "page. **Load** fetches the current file; **Save** validates it parses as YAML, "
                    "then writes your text back exactly as typed — never reformatted — so the literal "
                    "block scalars (`|`) the prompts and style rules depend on survive the round trip."
                )
                setting_boxes = []
                for label, path_for in SETTINGS_FILES:
                    with gr.Group():
                        with gr.Row():
                            gr.Markdown(f"#### {label} (`{path_for('<beat>')}`)")
                            load_setting_btn = gr.Button("Load", variant="secondary", scale=0)
                            save_setting_btn = gr.Button("Save", variant="primary", scale=0)
                        setting_box = gr.Textbox(
                            placeholder="Click Load to fetch this file for the selected beat",
                            lines=16,
                            show_label=False,
                        )
                        setting_status_md = gr.Markdown("")
                    setting_boxes.append(setting_box)
                    load_setting_btn.click(partial(on_load_setting, path_for), inputs=beat_dd, outputs=setting_box)
                    save_setting_btn.click(
                        partial(on_save_setting, path_for), inputs=[beat_dd, setting_box], outputs=setting_status_md,
                    )

                with gr.Group():
                    gr.Markdown(
                        "#### New beat\n"
                        "Creates the beat's config, keyword filters and prompts by copying them from an "
                        "existing beat, then switches to it. The new beat starts inactive "
                        "(`active: false`) with the copied sources: edit **Sources**, **Keyword filters** "
                        "and the prompts above, then set `active: true` to add it to the daily run."
                    )
                    with gr.Row():
                        new_beat_name = gr.Textbox(label="Name (used in file paths, eg, asian-insurance)", scale=1)
                        new_beat_title = gr.Textbox(label="Title (eg, Asian Insurance)", scale=1)
                        new_beat_from = gr.Dropdown(
                            choices=beats.list_beats(), value=_default_beat(),
                            label="Copy prompts and style rules from", scale=1,
                        )
                    create_beat_btn = gr.Button("Create beat", variant="primary")
                    new_beat_status_md = gr.Markdown("")

    # Per-story load outputs: editorial_note, headline, standfirst, body, sources_md, sources_state, decision, reason
    load_outputs = [header_md, briefing_title_input, social_post_input]
    for i in range(MAX_STORIES):
        load_outputs += [
            editorial_note_mds[i],
            headlines[i], standfirsts[i], bodies[i], sources_mds[i], sources_txts[i],
            decisions[i], reasons[i],
        ]

    app.load(on_load_draft, inputs=beat_dd, outputs=load_outputs)
    trigger_btn.click(on_trigger_generation, inputs=beat_dd, outputs=header_md)
    load_btn.click(on_load_draft, inputs=beat_dd, outputs=load_outputs)
    # Switching beat reloads Today and empties the Settings editors, so a file
    # loaded for the previous beat can't be saved over the new beat's copy.
    beat_dd.change(on_load_draft, inputs=beat_dd, outputs=load_outputs)

    if not DEMO_MODE:
        beat_dd.change(
            lambda: [""] * (len(setting_boxes) + 2),
            outputs=setting_boxes + [proposed_rules_box, rules_status_md],
        )
        feedback_inputs = [beat_dd] + headlines + standfirsts + bodies + sources_txts + decisions + reasons
        save_btn.click(on_save, inputs=feedback_inputs, outputs=status_md)
        publish_btn.click(
            on_publish,
            inputs=[beat_dd, briefing_title_input] + headlines + standfirsts + bodies + sources_txts + decisions + reasons,
            outputs=status_md,
        )
        post_x_btn.click(on_post_to_x, inputs=social_post_input, outputs=status_md)
        social_post_input.change(
            fn=lambda text: f"{len(text)} / {X_CHAR_LIMIT}",
            inputs=social_post_input,
            outputs=social_char_count,
        )
        regen_btn.click(
            on_regenerate,
            inputs=[beat_dd] + headlines + standfirsts + decisions,
            outputs=[briefing_title_input, social_post_input, status_md],
        )

        load_rules_btn.click(on_load_proposed_rules, inputs=beat_dd, outputs=[proposed_rules_box, rules_status_md])
        save_rules_btn.click(on_save_reviewed_rules, inputs=[beat_dd, proposed_rules_box], outputs=rules_status_md)
        create_beat_btn.click(
            on_create_beat,
            inputs=[new_beat_name, new_beat_title, new_beat_from],
            outputs=[new_beat_status_md, beat_dd, new_beat_from],
        )


if __name__ == "__main__":
    app.launch(theme=gr.themes.Base(), server_name="0.0.0.0", ssr_mode=False)
