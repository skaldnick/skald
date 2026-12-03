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
    return f"prompts/{beat}/style_rules.yaml"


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
