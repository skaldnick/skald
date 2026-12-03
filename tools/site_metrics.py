"""
Monthly workflow metrics for the "How Skald works" page on vikingmedia.org.

Usage:
    python tools/site_metrics.py > ../vikingmedia-site/site/data/skald_metrics.json
    python tools/site_metrics.py --beat <beat>   # default: payments, the page's case study
    python tools/site_metrics.py --until 2026-11 # stop at a month (the frozen payments snapshot)

Run tools/check_sync.sh first (see tools/edit_rate.py). Emits one JSON object
with three monthly series, one per stage of the workflow the page credits:

  edit_rate       tools/edit_rate.py's monthly rows (how much the editor changes
                  approved stories, and how many drafted stories are rejected)
  style_rules     style rules in force at each month end: the beat's house rules
                  (prompts/<beat>/style_rules.yaml) plus the core rules every beat
                  shares (prompts/core_style_rules.yaml, split out 2026-12-03;
                  before that the beat's file held them all), read from git
                  history (rules are revised in place, so the files' own dates
                  can't give this)
  auto_corrected  share of drafted stories that generator/revise.py rewrote or
                  replaced before the editor saw them, from output/<beat>/
"""

import calendar
import json
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from edit_rate import compute  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
BEAT = "payments"


def _rules_paths() -> list[str]:
    return [f"prompts/{BEAT}/style_rules.yaml", "prompts/core_style_rules.yaml"]


def _drafts_dir() -> Path:
    return ROOT / "output" / BEAT


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=True).stdout


def _rules_in_force(month: str) -> int:
    year, mon = map(int, month.split("-"))
    end = f"{month}-{calendar.monthrange(year, mon)[1]} 23:59"
    total = 0
    for path in _rules_paths():
        commit = _git("rev-list", "-1", f"--before={end}", "HEAD", "--", path).strip()
        if commit:
            total += len(yaml.safe_load(_git("show", f"{commit}:{path}")) or [])
    return total


def _auto_corrected() -> dict[str, dict]:
    counts: dict[str, Counter] = defaultdict(Counter)
    for path in sorted(_drafts_dir().glob("*.yaml")):
        try:
            briefing = yaml.safe_load(path.read_text()) or {}
        except yaml.YAMLError:
            continue
        month = path.stem[:7]
        for story in briefing.get("stories") or []:
            counts[month]["stories"] += 1
            revision = story.get("revision")
            if revision:
                counts[month]["replaced" if revision.get("replaced") else "rewritten"] += 1
    out = {}
    for month, c in counts.items():
        corrected = c["replaced"] + c["rewritten"]
        out[month] = {
            "stories": c["stories"],
            "rewritten": c["rewritten"],
            "replaced": c["replaced"],
            "pct": round(100 * corrected / c["stories"], 1) if c["stories"] else 0.0,
        }
    return out


def main() -> None:
    global BEAT
    import argparse

    parser = argparse.ArgumentParser(description="Monthly workflow metrics for the How Skald works page")
    parser.add_argument("--beat", default=BEAT)
    parser.add_argument("--until", help="Last month to include (YYYY-MM)")
    args = parser.parse_args()
    BEAT = args.beat
    rows, swaps = compute("month", BEAT, until=args.until)
    feedback = [p for p in (ROOT / "data" / BEAT / "feedback").glob("*.json")
                if not args.until or p.stem[:7] <= args.until]
    corrected = _auto_corrected()
    json.dump(
        {
            "generated": date.today().isoformat(),
            "slot_swaps_excluded": swaps,
            "feedback_days": len(feedback),
            "months": [
                {
                    **r,
                    "style_rules": _rules_in_force(r["period"]),
                    "auto_corrected": corrected.get(r["period"], {"stories": 0, "rewritten": 0, "replaced": 0, "pct": 0.0}),
                }
                for r in rows
            ],
        },
        sys.stdout,
        indent=2,
    )
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
