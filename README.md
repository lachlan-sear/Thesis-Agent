# Thesis Agent

A weekly engine for keeping a map of companies current. One YAML file
describes what you're interested in; each scheduled run checks the companies
you follow, looks for new ones, and publishes a dated edition that
[the Observatory](https://observatory.lachlansear.com) draws as a map.
Built for fun, and usable by anyone with their own set of interests, a fund's
thesis included.

The rule that runs through it: **the model proposes, the source decides.**
A new round, an exit or a shutdown is written to the tracker only if the page
it cites names the company and states the amount or the acquirer. Anything
else is held for a person, with the reason.

---

## How a week runs

```
config/thesis.yaml  ──►  refresh ──► source check ──► data/companies.json ──┐
 (your orbits,           (each          (page must                          │
  rubric, signals,        company:        name the company                   ├─► publish ──► data/observatory.json ──► Observatory
  portfolio to hide)      round? exit?    and the figure)                    │               data/editions/<date>.json
                          shutdown?)          │                              │
                                              └──► data/review.json (held)   │
                     scout ─► score on your rubric ─► data/candidates.json ──┘  (an inbox: never auto-added)
                     radar, ops, events ─► outputs/weekly/*.md
```

| Stage | What it does |
|---|---|
| **Refresh** | For every tracked company (unchecked first, then stalest), Claude searches for events since its last check and cites a page for each. `shared/verify.py` fetches that page and applies the change only if it names the company and states the amount (or the acquirer, or a shutdown). |
| **Scout** | Pulls candidates from thesis-shaped web searches and free sources (Hacker News, RSS, Companies House, GitHub, Product Hunt, Reddit, patents, podcasts, Adzuna, X), de-duplicates against the tracker and past runs, and scores each on *your* rubric with *your* lenses. Track and watch picks go to `data/candidates.json` for a person to review. |
| **Radar** | Rounds, exits and rule changes across your sectors, plus a weekly synthesis. |
| **Ops** | Tracker freshness and cross-references with Radar. |
| **Events** | Conferences, hearings and launches that give a reason to call this week. |
| **Publish** | Writes `data/observatory.json` (minus anything in `exclude_from_views`) and a dated edition. |

The workflow is `.github/workflows/weekly.yml`: Mondays 06:17 UTC, or by hand
from the Actions tab (with a "refresh only" option). It runs once a model key is
added as a repository secret. The refresh runs first and its edition is
committed straight away, so the history of every change is in git, after every
recorded figure is re-checked against its source (`scripts/audit_sources.py`,
result in `data/source_audit.json`). Scout and the market scan run after that and
are committed separately, so stopping them never loses the edition. `ci.yml` runs the tests, the thesis
check and a dry run on every push.

## Make it yours

1. Fork or "Use this template".
2. Add one model key under Settings → Secrets and variables → Actions:
   `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` or `OPENROUTER_API_KEY`. The engine uses
   whichever is set (or set the repository variable `THESIS_PROVIDER`). Optional keys
   widen the free sources: `COMPANIES_HOUSE_API_KEY`,
   `ADZUNA_APP_ID`/`ADZUNA_APP_KEY`, `PRODUCTHUNT_TOKEN`.
3. Rewrite `config/thesis.yaml`: your belief, your **sectors** (they become the
   orbits and the search lanes), signals, rubric and weights, the lenses the
   scorer applies, and `exclude_from_views` (your own portfolio, so the tool
   never scores or comments on it).
4. Empty `data/companies.json` to `[]`, or seed it with the companies you
   already follow (`python main.py check` tells you what's missing).
5. Run the workflow once by hand. Point a copy of the Observatory at your
   fork's `data/observatory.json` (its README says how).

`examples/theses/sports-tech.yaml` is a deliberately different thesis; swap it
in and the searches, the scoring dimensions and the map all change with it.
The briefs in `examples/sports-tech-briefs/` came from it.

## The reference instance

`config/thesis.yaml` is my own, **Permission to operate**: the durable AI
companies sell where the bottleneck is permission, not the model.
Four orbits:

- regulated vertical AI;
- defence and dual-use;
- robotics and autonomy;
- AI assurance, the evaluation, security and certification layer the other three must pass through.

Edition 2 (20 October 2026) added a fifth orbit, Training data and evals, for 43 companies in all. Run
`python scripts/audit_sources.py` to re-check every recorded round and exit
against its source; on 13 October, 31 of 33 matched, and the other two (an SEC
filing and a Techleap page) couldn't be fetched from the audit's network.

## Run it locally

```bash
pip install -r requirements.txt
cp .env.example .env                 # add one model key
python main.py check                 # validate the thesis and the tracker
python main.py weekly --dry-run      # the whole pipeline, no API calls
python main.py run --refresh --limit 5
python main.py weekly                # the real thing
python main.py publish               # rebuild data/observatory.json
python -m pytest -q tests
```

## Cost

Each run records its spend, by stage and model, at the top of the run's page on
GitHub and in `data/usage/<date>.json`. It stops at a ceiling: the repository
variable `THESIS_BUDGET_USD` (default $5). The refresh goes first, so a capped run
still publishes its edition.

What keeps it down: the bulk work (the refresh, scoring) runs on the fast model;
the thesis prompt is cached across calls; each company gets at most three web
searches; companies checked in the last three days are skipped; and Scout scores
every lead in one cheap batched pass, so only the best 15 get a full evaluation
and only the top three get deep research (`scout.max_evaluate`,
`scout.max_enrich` in the thesis file).

## Providers

| Provider | Key | Web search | Defaults (fast / deep) |
|---|---|---|---|
| Anthropic | `ANTHROPIC_API_KEY` | Claude's web search tool | `claude-haiku-5-5` / `claude-sonnet-5-5` |
| OpenAI | `OPENAI_API_KEY` | Responses API `web_search` | `gpt-5-mini` / `gpt-5` |
| OpenRouter | `OPENROUTER_API_KEY` | the `web` plugin, any model | `anthropic/claude-sonnet-4.5` / `anthropic/claude-opus-4.1` |

Pin models with `THESIS_MODEL_FAST` and `THESIS_MODEL_DEEP` (environment or
repository variables). The source check is the same for all three. One
difference: when a cited page can't be fetched, Anthropic and OpenRouter can
still be checked against the passage they retrieved from it. OpenAI returns
only the link, so its paywalled finds are held for review.

## Files

```
config/thesis.yaml          the thesis (the only file a fund edits)
data/companies.json         the tracker: public fields only, every figure with a source
data/observatory.json       what the Observatory reads
data/editions/              one file per run: what changed and why
data/review.json            changes held because their source didn't support them
data/candidates.json        Scout's inbox
agents/refresh/             the weekly refresh
shared/verify.py            the source check
shared/publish.py           edition and observatory.json
```

## Limits, plainly

- The source check is textual. It confirms that the cited page names the company
  and states the figure; it can't tell whether the page is right. Low-quality
  sources are possible, so each one is shown on the map.
- Paywalled pages can't be fetched. The check then falls back to the passage
  the search tool retrieved from that page (Anthropic, OpenRouter), never to
  the model's own sentence.
- Capital is converted to dollars at fixed approximate rates, for placing dots
  on the map only. Figures are always shown as reported.
- Some sources need a free key (Companies House, Adzuna, Product Hunt); without
  one they are skipped, and the brief says which ran.

MIT licence.

## The monthly edition

`python -m reports.monthly 2026-12` writes `data/reports/2026-12.pdf`: a ten-page
edition of the map as the month closed (the month on one page, every change on
record, capital, one page per orbit, the method). It reads the published file
only and makes no model calls. The weekly workflow builds last month's edition
on the first run of each new month; the Observatory lists and serves whatever
is in `data/reports/`. Needs `pip install playwright` and
`python -m playwright install chromium`.

## Joining and leaving the map

- **Joining.** With `scout.auto_add: true`, a find that scores at least `scout.add_threshold`
  and clearly belongs to one sector joins the tracker as pending, at most `scout.max_add` a run.
  It has no figures until the next refresh gives it source-checked ones. Everything else the
  scout likes waits in `data/candidates.json` for a person.
- **Leaving.** A sourced shutdown or exit changes a company's status on its own. "No longer
  fits the thesis" is never automatic: the ops review proposes it and a person decides.


## How the scout decides (22 Dec 2026)

- **Each orbit names its own permission.** `permission:` under a sector in `config/thesis.yaml` says what the gate is there (a licence from rights holders in media, a certification in health, an approved-supplier place in defence). The evaluator places a company in an orbit first, then scores `permission_moat` against that orbit's line.
- **Every orbit is searched and shortlisted.** Search queries are read one orbit at a time, so a short run still covers all of them, and `scout.min_per_sector` reserves places on the evaluation shortlist.
- **The bar is calibrated, not guessed.** `python main.py calibrate` (or the "Calibrate the scout" workflow) scores companies already on the map with the same thin inputs a new lead gets. On 22 Dec 2026, 18 of them ran from 2.9 to 7.5, median 5.5, upper quartile 6.2; `scout.add_threshold` is that upper quartile. Re-run it after changing the rubric.
- **Stage-neutral.** A late-stage leader of a sector is a valid find; nothing is marked down for its stage.

## Sources added

- **Investor portfolio pages** (`sources.investor_tracking.portfolio_pages`): read weekly and compared with the week before; a company that appears is a lead. Only pages that list companies in plain HTML work; the run log says how many links each gave.
- **Filings by companies already on the map** (`agents/scout/filings.py`): Companies House share allotments (needs `COMPANIES_HOUSE_API_KEY`, free) and SEC Form D. A filing shows that shares were sold but not the round or its investors, so it goes to `data/review.json` for a person.
- **SEC Form D** (`sources.sec_form_d`): recent private share sales by issuers named for a thesis term. Off by default because the SEC refuses GitHub's hosted runners; it works from a laptop or a self-hosted runner.

## Calls

`data/calls.json` is the ledger shown on the Observatory: what was said, when, what has happened since, and what would make it wrong. Add a call when it is made; afterwards change only its `status` and `outcome`.

## When a source fails the check

A change is applied only when its source page states it next to the company's name. When the page cannot be read, or
does not say so, the agent no longer stops there: it looks for another public page that states the same event, at most
`refresh.second_source_attempts` times (2), each time told which pages have already failed. The same check decides.
What still fails is held in `data/review.json` with the pages tried and `"status": "exhausted"`, for a person.

`python main.py recheck` (workflow: "Recheck held changes") runs that search over everything already held.

## What the scout looked at

`data/decisions.json` lists every company the scout has scored and what became of it: `joined`, `radar` or `passed`,
with the weekly brief that holds the reasoning. Scores are not in that file.

