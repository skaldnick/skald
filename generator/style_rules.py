"""Style rules in two layers (2026-12-03).

- Core (prompts/core_style_rules.yaml): Skald's principles of good writing, plus
  very common conventions. Shared by every beat, so a rule learned from editing
  one beat improves them all.
- House (prompts/<beat>/style_rules.yaml): the publication's own conventions
  (dates, numbers, currency, spelling, terms), layered on top. Where a house rule
  conflicts with a core rule, the house rule wins.

Each beat used to have one complete copy of every rule, which drifted as soon
as a rule learned on one beat never reached the other. Ids are unique across
core and every house file, so "rule [27]" in a style-check warning and
`supersedes: 27` in a proposal mean the same rule wherever they appear.

Loaders take an optional `read` (path -> text or None) so the dashboard can
read through the GitHub API instead of the local checkout.
"""

from typing import Callable

import yaml

from generator import beats

LAYERS = ("core", "house")
Reader = Callable[[str], "str | None"]

HEADERS = {
    "core": (
        "# Core style rules: Skald's principles of good writing, plus very common\n"
        "# conventions. They apply to every beat. Each beat's prompts/<beat>/style_rules.yaml\n"
        "# holds its publication's house style, which is layered on top of these and wins\n"
        "# where the two conflict.\n"
        "# Ids are unique across this file and every house file. A proposal that revises a\n"
        "# rule carries supersedes: <id> and replaces it in place (same id, new date/text);\n"
        "# see tools/extract_learning.py and the dashboard's 'Proposed style rules' section.\n"
    ),
    "house": (
        "# House style rules: this publication's own conventions (dates, numbers, currency,\n"
        "# spelling, terms), layered on top of prompts/core_style_rules.yaml. Where a house\n"
        "# rule conflicts with a core rule, the house rule wins.\n"
        "# Ids are unique across this file and the core file. A proposal that revises a\n"
        "# rule carries supersedes: <id> and replaces it in place (same id, new date/text);\n"
        "# see tools/extract_learning.py and the dashboard's 'Proposed style rules' section.\n"
    ),
}


def _local_read(path: str) -> str | None:
    p = beats.local(path)
    return p.read_text() if p.exists() else None


def path_for(layer: str, beat: str) -> str:
    return beats.core_style_rules() if layer == "core" else beats.style_rules(beat)


def parse(text: str | None) -> list[dict]:
    raw = yaml.safe_load(text) if text else None
    return [r for r in (raw or []) if isinstance(r, dict) and r.get("rule")]


def load_layer(layer: str, beat: str, read: Reader | None = None) -> list[dict]:
    return parse((read or _local_read)(path_for(layer, beat)))


def load(beat: str, read: Reader | None = None) -> list[dict]:
    """Core rules then the beat's house rules, each tagged with its "layer"."""
    rules = []
    for layer in LAYERS:
        rules += [dict(r, layer=layer) for r in load_layer(layer, beat, read)]
    return rules


def next_id(read: Reader | None = None) -> int:
    """The next unused id across core and every beat's house file, so a new rule
    in any layer can never collide with one in another."""
    ids = [r["id"] for r in load_layer("core", "", read) if isinstance(r.get("id"), int)]
    for beat in beats.list_beats():
        ids += [r["id"] for r in load_layer("house", beat, read) if isinstance(r.get("id"), int)]
    return max(ids, default=0) + 1


def prompt_text(rules: list[dict], numbered: bool = False) -> str:
    """The rules as prompt sections, core first. `numbered` prefixes each rule
    with its id, for the style check and rule learning to cite."""
    def fmt(r: dict) -> str:
        text = " ".join(r["rule"].split())
        return f"- [{r.get('id', '?')}] {text}" if numbered else f"- {text}"

    core = [fmt(r) for r in rules if r.get("layer", "house") == "core"]
    house = [fmt(r) for r in rules if r.get("layer", "house") == "house"]
    parts = []
    if core:
        parts.append("## Core style rules\n" + "\n".join(core))
    if house:
        parts.append(
            "## House style rules\nThe publication's own conventions. Where one conflicts "
            "with a core rule, follow the house rule.\n" + "\n".join(house)
        )
    return "\n\n".join(parts)
