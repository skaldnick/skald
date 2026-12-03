# Architectural Decisions

## Beat selection: European payments & open banking
Chosen over corporate treasury (thinner free source volume) and broad 
UK/EU regulation (too dry for portfolio demo). European payments has high 
daily source volume from free feeds (FCA, EBA, ECB, Finextra, PYMNTS), 
genuine specialisation that signals expertise, and maps to an obvious 
client type (banks, payment processors, fintech scale-ups).

## Output format: daily briefing
3-5 stories per day, each with a short analysis note. Tight enough to 
show editorial judgement, frequent enough to build a feedback dataset 
quickly and demonstrate consistent automation.

## Feedback loop: prompt refinement, not fine-tuning
Rather than fine-tuning a model (costly, complex, hard to demonstrate), 
the system logs diffs between AI draft and edited version plus quality 
scores. Patterns in edits surface as prompt suggestions that are reviewed
and committed as style rules. This is more practical and more demonstrable
to clients.

## Feedback learning: extracted rules over few-shot examples
Editorial diffs are analysed by `tools/extract_learning.py` to extract
style rules, rather than injecting approved examples as few-shot context.
Rules are more compact, auditable, and composable — a growing set of
concise rules is easier to review and keep consistent than an expanding
set of full-text examples. Rules are timestamped; more recent rules take
precedence on conflict, which handles the "training mode" naturally without
a config flag.

The extraction is semi-automated: the tool proposes rules, the editor
reviews the wording (and can generalise them, as with "A2A" → "prefer
spelling out non-standard abbreviations"), then commits the keepers to
`prompts/payments/style_rules.yaml`. The generator injects the full
ruleset into the system prompt on every run.

## Duplicate avoidance: prompt-based recently_covered list
Approved and published stories are tracked in `data/recently_covered.yaml`
and injected into the user prompt as a "recently covered — avoid unless
there is a genuinely new angle" section. Prompt-based over pre-generation
filtering because it lets Claude make nuanced judgements: a story about
GoCardless the day after GoCardless was covered can still be selected if
there is a genuinely new angle, whereas a filter would drop it mechanically.

`recently_covered.yaml` is committed to the repo (unlike feedback data)
so the cloud pipeline (GitHub Actions) has access to it without any
additional infrastructure.

## Dashboard: Gradio on HuggingFace Spaces
Chosen over custom Flask app. Deploys without infrastructure configuration, 
provides a public URL usable as a portfolio artefact in its own right, 
and is fast to build. Accepts a public demo mode that strips edit 
functionality and shows quality score trends over time.

## Static site: Hugo on Cloudflare Pages
Hugo chosen for generation speed and simplicity. Cloudflare Pages for 
free hosting with GitHub Actions deploy integration. Stories carry 
"AI + edited by Nick" byline during training phase, transitioning to 
"Viking Media AI" when running fully automated.

## Prompt storage: versioned YAML files
Prompts are data, not code. Each beat has a system prompt and a 
story prompt in /prompts/{beat}/. Versioned in git so the history of 
prompt refinement is legible — this is part of the portfolio story.

## Repo structure: single public repo
Code, prompts and architecture docs are public (the portfolio). 
Raw feedback annotations (edit diffs, scores) live in /data/feedback/ 
which is gitignored. No private repo needed.

## Prompt design: principles over style guides
System prompts establish editorial principles, not exhaustive rules. A long style
guide in the prompt produces writing that ticks boxes rather than internalises a
voice. Sharp, concrete examples do more work than abstract guidance.

A core principle: jargon does not demonstrate expertise — clarity does. Where a
technical term is the right word, use it; where plain language serves better,
prefer it. This is worth stating explicitly in prompts because models tend to
pattern-match "expert writing" with jargon-heavy writing.

Prompts are versioned in git and expected to evolve. Specific "write like this,
not like this" examples are added incrementally as patterns emerge from editorial
feedback — not front-loaded into the initial prompt.

## Dashboard: two feedback channels — text editing and selection review
The editorial dashboard needs to capture two distinct types of feedback:

1. **Text editing** — inline edits to the draft, captured as diffs. These teach
   the system about voice, structure, and writing quality.

2. **Selection feedback** — judgements on whether a story should have been chosen
   at all. A story can be well-written but wrongly selected. This feedback teaches
   the system editorial news judgement: what counts as news, what is too stale,
   what is too thin, what duplicates recent coverage.

Selection feedback should be lightweight: a reject/flag action on each story with
an optional reason (e.g. "not news — original event is weeks old", "vendor
announcement", "too US-focused", "already covered"). Reasons become training
signal for the selection stage of the pipeline, distinct from the writing-quality
signal captured by text diffs.

Both channels feed into /data/feedback/ and are used separately — text diffs
inform prompt refinement for the generator; selection feedback informs the
"news nose" relevance scoring layer.

## Story selection: editorial "news nose" over keyword filtering
The goal is for Skald to develop genuine editorial judgement — selecting
stories based on significance, novelty, and relevance to the beat's
audience rather than mechanical keyword matching. Keyword filtering is
a useful first step to discard obvious noise, but the target is a model
that can weigh up the day's intake and decide what matters.

This capability will be built in stages:
1. Keyword filter — cheap noise reduction at ingestion time
2. Relevance scoring via Claude — rate each story against the beat focus
   before drafting; discard low-scorers
3. Novelty detection — deprioritise stories duplicating recent coverage
4. Editorial feedback loop — use dashboard edit history (kept/cut/rewritten)
   as signal for what this beat's audience considers important

The "news nose" likely lives in two places: the ingester (filter before
generation) and the generator (generate candidates, then select). The
feedback loop in /data/feedback/ is the key training signal — patterns
in human edits teach the model what "important" means for this beat.

## Tooling: Claude Code for implementation, Claude.ai for strategy
Claude Code handles all code generation and file operations.
Claude.ai (this project) handles architectural decisions, beat design,
prompt strategy, and briefing. DECISIONS.md is the bridge between them.

## Ingester: recency filter at 3 days
`filter_recent()` in ingester/fetcher.py drops entries older than 3 days
before passing to the generator. Entries with no parseable date are also
dropped (logged, not silently discarded). Three days rather than one gives
coverage over weekends without surfacing stale material. This window can be
tightened as the pipeline matures and source freshness is better understood.

## Dashboard feedback model: Approve / Reject only
Two states, no middle ground. Reject requires a reason (free text). The
reason field is the primary signal for training story selection — "not news",
"vendor announcement", "already covered", "original event is weeks old" etc.
Flag was considered and dropped: the distinction between "approve with edits"
and "approve without edits" is already captured by the text diff. A third
decision state added complexity without adding a new type of signal.

## Output format: sources per story, multiple sources encouraged
Sources are placed at the end of each story, not in a block at the end of the
briefing. Multiple sources per story are encouraged — the story prompt
instructs the model to treat multiple feed items covering the same underlying
event as a single story and draw on all of them. This produces richer sourcing
and surfaces the original source (regulator, industry body, company) rather
than just the aggregator that picked it up.

## Story prompt: news recognition checks
The story prompt explicitly instructs the model to check three things before
selecting a story: (1) is it actually new — check the publication date, flag
if the underlying event is weeks old; (2) what is the real source — identify
the primary source, not the aggregator; (3) for personnel appointments, is
the role new or a replacement — if the source does not say, do not characterise
it as an organisational investment or elevation. This addresses a first-run
pattern where the model selected and wrote up commentary on stale events, and
a later pattern where it invented company-specific strategic significance from
thin appointment stories.

## Editorial stance: company-specific claims require source support
The system prompt distinguishes between industry-level observations (which
Claude may make on its own) and company-specific claims (which require
explicit support in the source material). In particular, characterising a
hire as an "investment" in a function, or inferring strategic intent from an
appointment, is not permitted unless the source states it. Industry-level
analysis of sector trends may stand independently.

## Style: mechanical consistency rules live in system prompt style block
A dedicated `style` block in system.yaml is the home for rules with a clear
correct answer: headline case, date format, number formatting, acronym handling
etc. Kept separate from `voice` and `editorial_stance` which contain judgement
guidance. Rules added so far: sentence case headlines; American date format
(March 26, 2025 — not 26 March; omit year for current year).

## Keyword filter: global + per-source config in beats/{beat}_filters.yaml
Filter config lives alongside the beat config. Two levels: a global keyword list
applied to all non-passthrough sources, and per-source overrides that add extra
include keywords or exclude terms. Sources that are already topically scoped
(Google Alerts, HM Treasury, FCA) are marked `passthrough: true`.

Matching is substring, case-insensitive, across title + summary. A single keyword
match in either field passes the entry. Exclude terms override include matches.

The filter errs on the side of inclusion — Claude's story selection is the
precision filter. The keyword filter's job is noise reduction only.

Tools for iterating on filter configs without hitting the network:
- tools/fetch_raw.py — cache a live feed snapshot to data/raw/{beat}/{date}.json
- tools/test_filters.py — run any filter config against a cached snapshot

## EBA: dropped from payments beat
EBA RSS feed summaries contain only HTML boilerplate (date fields, anonymous
author markup) — no article content. Keyword filtering cannot work without
content, and scraping the alert body is out of scope. Dropped April 2026.

## Dashboard: generation is separate from loading
The dashboard has two buttons: "Trigger generation" dispatches the GitHub
Actions workflow via the API; "Load draft" reads the committed draft from
the repo. This keeps the Anthropic API key out of the HF Space entirely —
generation always runs in GitHub Actions, the dashboard only reads and
publishes. The auto-load on app startup reads the current draft without
triggering generation.

## Dashboard: AI-drafted briefing title, editor-confirmed
The story prompt instructs Claude to output a `title:` line at the top of
the draft — a four-to-eight word summary of the day's stories. The dashboard
parses this line, strips it from the display, and pre-fills the "Briefing
title" field. The editor reviews and edits the title before publishing; it
becomes the Hugo front matter `title:` and appears as the briefing's label
in the site's story list.

## HF Space: automated sync via GitHub Actions
`hf-space/` as a separate local repo was replaced by `.github/workflows/sync-hf-space.yml`,
which pushes the relevant source directories (`dashboard/`, `generator/`, `ingester/`,
`prompts/`, `beats/`, `requirements.txt`) to the HuggingFace Space on every push to main
that touches those paths. The workflow can also be triggered manually. The main repo is
the single source of truth; there is nothing to keep in sync manually.

## Dashboard: multi-tab layout for next phase
The dashboard will be extended to a tabbed interface using `gr.Tab` inside the
existing `gr.Blocks`. Three tabs:

- **Today** — the existing briefing workflow, unchanged.
- **Briefings** — lists published briefings (reads `site/content/briefings/`
  via the GitHub API) and shows them on click. Read-only initially; editing
  published briefings is deferred until the pattern is established.
- **Settings** — raw YAML editors for the key config files: system prompt,
  story prompt, style rules, sources (`beats/payments.yaml`), and keyword
  filters (`beats/payments_filters.yaml`). Each file is a labelled textarea
  with a Save button; the GitHub API handles the write.

A structured UI for sources/filters (add/remove rows) was considered and
deferred in favour of raw YAML editing. The audience is a single technical
editor, and YAML is readable enough; a bespoke form adds build cost without
adding much usability.

A separate landing page was considered and dropped — `gr.Tab` provides
sufficient navigation for three sections without a home-screen layer.

## Dashboard: X posting is separate from publishing
"Publish approved" commits the briefing to GitHub, which triggers a Cloudflare
Pages build (~1–2 min). The tweet went out before the page was live when X
posting was wired directly to the publish action. Fixed by giving X its own
"Post to X" button — the editor publishes, waits for the build, then posts.

The social post URL is embedded at load/regenerate time (not left as a `{link}`
placeholder), so the text in the box is always ready to post without further
substitution.

The `. Today's briefing → <url>` suffix is appended in `dashboard/app.py` after
stripping any trailing period from Claude's output, so the separator period is
always present and never doubled regardless of how Claude ends the teaser copy.

## Site: briefing title replaces date in the story list
The homepage briefing list shows a concise story-summary title (AI-drafted,
editor-confirmed) alongside the date, rather than the generic
"European Payments Briefing — date" string. Individual briefing pages show
only the date and content — no repeated title heading. Browser tab titles
are set per section: "Skald | Content Intelligence" for the homepage,
"Skald | European Payments Briefing" for individual briefings.

## Generation: secondary verification pass against live web search
A generated story cited a TrueLayer announcement that was actually over a
year old and had fabricated a £ figure for what the source stated in $. The
story prompt already asks Claude to self-check date staleness and primary
sourcing, but that's advisory and got skipped under generation pressure.

Added `generator/verify.py`: an independent fact-check pass that re-checks
each generated story against live web search (Anthropic's `web_search`
tool, Haiku model) for currency/figure accuracy, true source recency, and
unsupported claims, before the draft is saved. Non-blocking — flags surface
as warnings in the dashboard's editorial note for the editor to weigh, never
halt generation or publishing.

The verification call asks for a JSON response, not YAML — free-text
warnings routinely contain colons (e.g. "Source: $10bn, draft: £10bn"),
which break YAML's unquoted mapping syntax. JSON is colon-safe since
strings are always quote-delimited. The token budget also needs headroom
beyond the final answer — the `web_search` tool consumes part of it pulling
search results into context before the model writes its JSON, so a tight
`max_tokens` truncates the response mid-object.

## Generation: recently_covered dedup uses full history, not a day window
A story already published in an earlier briefing got selected again.
`load_recently_covered()` was windowing the injected history to the last 7
days, so anything older was invisible to Claude — not ignored, just never
shown. Aggregators routinely resurface old stories under a fresh publish
date, so there's no safe recency cutoff for duplicate detection. The file
is small and grows slowly, so it's injected in full instead of windowed.

## Style rules: core and house layers
Every beat had its own complete copy of the style rules, so a rule learned
while editing one beat never reached another, and the copies drifted (by
December 2026, 59 of Asian Insurance's 69 rules were still identical to
payments'). The rules are now split in two. Core rules
(`prompts/core_style_rules.yaml`) are principles of good writing plus very
common conventions, shared by every beat. House rules
(`prompts/<beat>/style_rules.yaml`) are one publication's own conventions:
how it writes dates, currencies and numbers, its spellings and terms. A house
rule wins where the two conflict, so a publisher can override a common
convention without touching other beats.

"House" deliberately means the publication, not the beat: if Skald were
adopted by a publisher, its house style is its style guide, and core is what
Skald brings. Each beat is aimed at one publication for now, so the house file
lives with the beat; a publisher with several beats would need the beat config
to name a shared house file. The split was agreed rule by rule with the editor,
who kept headline, standfirst and opening-sentence rules in core for now,
although a publication could reasonably own them.
