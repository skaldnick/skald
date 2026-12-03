"""Mechanical weekday check.

House style asks for a weekday with recent dates ("on Wednesday (December 2)"),
and the model gets weekdays wrong even with the week's dates and weekdays in its
prompt (date_context() in client.py). Worse, the fix pass once "corrected" a
date to fit a wrong weekday, changing "Tuesday (December 2)" to "Tuesday
(December 1)" against a source that said December 2 (2026-12-03). Weekdays are
arithmetic, so they're checked here rather than by a model.

The date is trusted and the weekday corrected: the date comes from the source,
while the weekday is the model's own calculation.
"""

import re
from datetime import date, datetime

WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
MONTHS = ["January", "February", "March", "April", "May", "June", "July",
          "August", "September", "October", "November", "December"]

# "Wednesday (December 2)", "Wednesday (December 2, 2026)", "Wednesday, December 2"
_PATTERN = re.compile(
    r"\b(?P<weekday>" + "|".join(WEEKDAYS) + r")"
    r"(?P<sep> \(|, )"
    r"(?P<month>" + "|".join(MONTHS) + r") (?P<day>\d{1,2})"
    r"(?:, (?P<year>\d{4}))?"
)

# Story and briefing fields the model writes as prose
STORY_FIELDS = ("headline", "standfirst", "body", "editorial_note")
BRIEFING_FIELDS = ("title", "social_post")


def _resolve(month: int, day: int, year: str | None, today: date) -> date | None:
    """The date meant. Without a year, take the one that puts it nearest today:
    on January 2, "Wednesday (December 31)" is last year's."""
    try:
        if year:
            return date(int(year), month, day)
        candidates = [date(today.year + y, month, day) for y in (-1, 0, 1)]
    except ValueError:  # February 30 and the like: leave the text alone
        return None
    return min(candidates, key=lambda d: abs((d - today).days))


def fix_weekdays(text: str, today: date) -> tuple[str, list[str]]:
    """Correct every weekday that doesn't match the date it's attached to.
    Returns the corrected text and a description of each change."""
    changes = []

    def repl(m: re.Match) -> str:
        resolved = _resolve(MONTHS.index(m["month"]) + 1, int(m["day"]), m["year"], today)
        if resolved is None:
            return m[0]
        actual = WEEKDAYS[resolved.weekday()]
        if actual == m["weekday"]:
            return m[0]
        fixed = actual + m[0][len(m["weekday"]):]
        changes.append(f'"{m["weekday"]}" changed to "{actual}": {m["month"]} {m["day"]}, '
                       f"{resolved.year} was a {actual}")
        return fixed

    return _PATTERN.sub(repl, text), changes


def fix_briefing_weekdays(briefing: dict, today: date | None = None) -> int:
    """Fix weekdays across a briefing in place. Each story's changes are added
    to story["date_fixes"] (shown in the dashboard); briefing-level ones are
    printed. Returns the number of changes."""
    today = today or datetime.now().date()
    total = 0
    for field in BRIEFING_FIELDS:
        if isinstance(briefing.get(field), str):
            briefing[field], changes = fix_weekdays(briefing[field], today)
            for c in changes:
                print(f"  Weekday fix in {field}: {c}")
            total += len(changes)
    for story in briefing.get("stories") or []:
        for field in STORY_FIELDS:
            if isinstance(story.get(field), str):
                story[field], changes = fix_weekdays(story[field], today)
                if changes:
                    story.setdefault("date_fixes", []).extend(changes)
                    for c in changes:
                        print(f"  Weekday fix in {field}: {c}")
                total += len(changes)
    return total
