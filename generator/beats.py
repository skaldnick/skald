"""Beat registry and per-beat paths: the single place that knows where a
beat's config, prompts, drafts and editorial data live.

Paths are returned as repo-relative strings because the dashboard reads and
writes them through the GitHub Contents API as well as the local filesystem;
use `local(path)` for a filesystem Path. Kept free of heavy imports (no
anthropic) so the dashboard and tools can use it cheaply."""

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
BEATS_DIR = ROOT / "beats"


def local(rel_path: str) -> Path:
    return ROOT / rel_path


def load_beat(beat: str) -> dict:
    with open(BEATS_DIR / f"{beat}.yaml") as f:
        return yaml.safe_load(f)


def list_beats(active_only: bool = False) -> list[str]:
    """Beat names from beats/*.yaml, skipping the *_filters.yaml companions."""
    names = []
    for path in sorted(BEATS_DIR.glob("*.yaml")):
        if path.stem.endswith("_filters"):
            continue
        if active_only and not (yaml.safe_load(path.read_text()) or {}).get("active"):
            continue
        names.append(path.stem)
    return names


def label(beat: str) -> str:
    """How prompts written in code describe the beat, eg, "a {label} briefing".
    Falls back to the title so a beat config without `label` still works."""
    cfg = load_beat(beat)
    return cfg.get("label") or cfg["title"]


# --- config and prompts ---
def beat_config(beat: str) -> str:
    return f"beats/{beat}.yaml"


def filters_config(beat: str) -> str:
    return f"beats/{beat}_filters.yaml"


def prompts_dir(beat: str) -> str:
    return f"prompts/{beat}"


def style_rules(beat: str) -> str:
    """The beat's house style rules (see generator/style_rules.py)."""
    return f"prompts/{beat}/style_rules.yaml"


def core_style_rules() -> str:
    """Core style rules, shared by every beat (see generator/style_rules.py)."""
    return "prompts/core_style_rules.yaml"


# --- pipeline output and editorial data ---
def output_dir(beat: str) -> str:
    return f"output/{beat}"


def draft(beat: str, date_str: str) -> str:
    return f"output/{beat}/{date_str}.yaml"


def data_dir(beat: str) -> str:
    return f"data/{beat}"


def recently_covered(beat: str) -> str:
    return f"data/{beat}/recently_covered.yaml"


def recently_rejected(beat: str) -> str:
    return f"data/{beat}/recently_rejected.yaml"


def proposed_style_rules(beat: str) -> str:
    return f"data/{beat}/proposed_style_rules.yaml"


def feedback_dir(beat: str) -> str:
    return f"data/{beat}/feedback"


def feedback(beat: str, date_str: str) -> str:
    return f"data/{beat}/feedback/{date_str}.json"


def raw_dir(beat: str) -> str:
    return f"data/raw/{beat}"


# --- vikingmedia-site ---
def site_section(beat: str) -> str:
    """The Hugo content section a beat publishes to (site/content/<section>/).
    Defaults to the beat name; payments keeps "briefings" so its existing
    URLs don't move."""
    return load_beat(beat).get("site_section") or beat


def site_post(beat: str, date_str: str) -> str:
    return f"site/content/{site_section(beat)}/{date_str}.md"


# --- source exclusion ---
def excluded_domains(beat: str) -> list[str]:
    """Domains a beat must never use as a source: the config's `exclude_domains`
    plus any in the SKALD_EXCLUDE_DOMAINS environment variable (comma-separated,
    set as a GitHub Actions secret). The secret is for exclusions that shouldn't
    appear in this public repo. Applied to feed entries after Google redirects
    are unwrapped, and passed to every web_search call as blocked_domains."""
    import os

    domains = list(load_beat(beat).get("exclude_domains") or [])
    domains += os.environ.get("SKALD_EXCLUDE_DOMAINS", "").split(",")
    cleaned = []
    for d in domains:
        d = d.strip().lower().removeprefix("www.")
        if d and d not in cleaned:
            cleaned.append(d)
    return cleaned


def is_excluded(url: str, domains: list[str]) -> bool:
    """True if url's host is one of domains or a subdomain of one."""
    from urllib.parse import urlparse

    host = (urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in domains)
