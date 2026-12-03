# Beat Config Schema

Each beat is defined by a YAML file in this directory.

## Required fields
```yaml
name: string           # Short identifier, used in file paths and logs
title: string          # Human-readable title
description: string    # One-line description of the beat's focus
active: boolean        # Whether this beat runs in the daily generate.yml run
label: string          # Optional. How prompts written in code describe the beat,
                       # eg, "a {label} news briefing". Defaults to title
site_section: string   # Optional. Hugo section on vikingmedia-site the beat
                       # publishes to (site/content/<section>/). Defaults to name
exclude_domains: list  # Optional. Domains never used as a source, in feeds or in
                       # web searches. The SKALD_EXCLUDE_DOMAINS Actions secret
                       # (comma-separated) adds more without naming them in this
                       # public repo; it applies to every beat

sources:               # List of RSS/Atom feeds (and news pages, below)
  - url: string        # Feed URL
    name: string       # Short label
    tier: string       # primary | secondary | regulatory
    recency: string    # Optional. working_day: only items from the previous
                       # working day and the current one (eg, press releases);
                       # otherwise the usual 3-day window
  - type: page         # A news page with no feed (see ingester/pages.py)
    url: string        # The listing page
    link_pattern: regex # Matches the releases' absolute URLs
    max_links: int     # Optional, default 10: releases read per run
    name: string
    tier: string

output:
  format: string       # daily_briefing | weekly_roundup
  stories_per_run: int # Target number of stories per run
  min_stories: int     # Minimum to publish (skip run if below this)

schedule:
  cron: string         # Cron expression for GitHub Actions
```

## Notes
- Tier `regulatory` sources are always included regardless of story count
- `min_stories` prevents publishing thin or empty briefings
## Files per beat
Each beat `<name>` owns:
- `beats/<name>.yaml` and `beats/<name>_filters.yaml` (config and keyword filters)
- `prompts/<name>/` (system.yaml, story.yaml, and style_rules.yaml: the
  publication's house style, layered on the core rules every beat shares in
  `prompts/core_style_rules.yaml`)
- `output/<name>/` (daily drafts)
- `data/<name>/` (recently_covered.yaml, recently_rejected.yaml,
  proposed_style_rules.yaml, feedback/)

`generator/beats.py` is the single place these paths are defined. A new beat can
be created from the dashboard's Settings tab ("New beat"), which copies another
beat's files as a starting point and leaves the new one `active: false`.
