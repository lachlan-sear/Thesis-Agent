"""
Scout Agent — Deal Sourcing Pipeline.

Pipeline: Sources → Dedup → Evaluate → Enrich (top hits) → Brief

12 Sources covering the full company lifecycle:
  1.  Claude web search — thesis-targeted queries across 7 signal categories
  2.  Hacker News — Show HN + top stories
  3.  Companies House — UK incorporations by SIC code
  4.  GitHub — developer traction signals
  5.  Adzuna — hiring velocity (#1 breakout predictor)
  6.  RSS feeds — Sifted, TechCrunch, EU-Startups, newsletters
  7.  Product Hunt — catches companies on launch day
  8.  Reddit — practitioner frustration and adoption signals
  9.  USPTO Patents — IP defensibility signals
  10. Wikipedia — mindshare trending
  11. Podcasts — 20VC, Riding Unicorns, founder appearance signals
  12. Twitter/X — funding announcements and investor activity
"""

import re
import json
import os
from datetime import datetime
from pathlib import Path

from shared.config_loader import load_config, get_search_queries, exclusions
from shared.models import RawCandidate, Action, ScoutBrief
from shared.db import init_db, is_seen, mark_seen, save_evaluation, log_run
from agents.scout.sources.web_search import run_discovery
from agents.scout.sources.hn import scan_show_hn, scan_top_stories
from agents.scout.evaluator import evaluate_batch, triage
from agents.scout.enricher import enrich_company

# Optional sources — each gracefully skips if not available
_SRC = {}
_source_imports = {
    "companies_house": ("agents.scout.sources.companies_house", "search_recently_incorporated"),
    "github": ("agents.scout.sources.github_trending", "scan_github_for_companies"),
    "adzuna": ("agents.scout.sources.adzuna_hiring", "scan_vertical_hiring"),
    "rss": ("agents.scout.sources.rss", "scan_rss_feeds"),
    "producthunt": ("agents.scout.sources.producthunt", "scan_product_hunt"),
    "reddit": ("agents.scout.sources.reddit", "scan_reddit_signals"),
    "patents": ("agents.scout.sources.patents", "scan_patent_filings"),
    "podcasts": ("agents.scout.sources.podcasts", "scan_podcasts"),
    "twitter": ("agents.scout.sources.twitter", "scan_twitter_signals"),
    "sec_form_d": ("agents.scout.sources.sec_form_d", "scan_form_d"),
    "portfolio": ("agents.scout.sources.portfolio_pages", "scan_portfolios"),
}

for key, (module_path, func_name) in _source_imports.items():
    try:
        mod = __import__(module_path, fromlist=[func_name])
        _SRC[key] = getattr(mod, func_name)
    except (ImportError, AttributeError):
        _SRC[key] = None


def _run_source(name: str, func, source_counts: dict, all_candidates: list, **kwargs):
    """Run a source with error handling."""
    print(f"\n  [{name}] Scanning...")
    try:
        results = func(**kwargs)
        all_candidates.extend(results)
        source_counts[name.lower().replace(" ", "_")] = len(results)
        print(f"  → {len(results)} candidates")
    except Exception as e:
        print(f"  → Failed ({e})")
        source_counts[name.lower().replace(" ", "_")] = 0


SEEN_PATH = Path(__file__).resolve().parents[2] / "data" / "seen.json"
CANDIDATES_PATH = Path(__file__).resolve().parents[2] / "data" / "candidates.json"


def _load_seen() -> set[str]:
    """Names already evaluated in earlier runs. Kept in git, because Actions runners start clean."""
    try:
        return set(json.loads(SEEN_PATH.read_text()))
    except Exception:
        return set()


def _save_seen(names: set[str]) -> None:
    SEEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    SEEN_PATH.write_text(json.dumps(sorted(_load_seen() | names), indent=1) + "\n")


DECISIONS_PATH = Path(__file__).parent.parent.parent / "data" / "decisions.json"


def _save_decisions(date: str, evaluations: list, joined: set[str], radar: set[str], config: dict) -> None:
    """
    What the scout scored and what became of each: joined the map, kept on the radar, or passed.
    Scores and reasons are left out on purpose: this file is public, and a low number worked out from
    a few search results is not a fair thing to publish about a company.
    """
    try:
        prior = json.loads(DECISIONS_PATH.read_text())
    except Exception:
        prior = []
    excluded = exclusions(config)
    rows = []
    for ev in evaluations:
        key = ev.company_name.lower().strip()
        if key in excluded:
            continue
        rows.append({"date": date, "name": ev.company_name,
                     "outcome": "joined" if key in joined else "radar" if key in radar else "passed",
                     "brief": f"outputs/weekly/scout_{date}.md"})
    DECISIONS_PATH.write_text(json.dumps((rows + prior)[:2000], indent=1, ensure_ascii=False) + "\n")


def _save_candidates(brief, candidates, config) -> None:
    """Scout's track and watch recommendations: the inbox a partner reviews. Never auto-added to the tracker."""
    try:
        prior = json.loads(CANDIDATES_PATH.read_text())
    except Exception:
        prior = []
    by_name = {c.name.lower(): c for c in candidates}
    rows = []
    for tier, items in (("track", brief.recommended_track), ("watch", brief.watch_list)):
        for co in items:
            ev = co.evaluation
            src = by_name.get(co.name.lower())
            rows.append({
                "date": brief.date, "name": co.name, "tier": tier, "score": ev.composite_score,
                "sector": _sector_label(co, ev, config), "oneLiner": ev.one_liner, "bull": ev.bull_case, "bear": ev.bear_case,
                "website": co.url, "foundVia": src.source if src else None,
                "sourceUrl": src.source_url if src else None,
            })
    excluded = exclusions(config)
    rows = [r for r in rows if r["name"].lower() not in excluded]
    CANDIDATES_PATH.write_text(json.dumps((rows + prior)[:150], indent=2, ensure_ascii=False) + "\n")


def _sector_label(co, evaluation, config: dict) -> str:
    """The orbit's name when the evaluator placed the company in one; otherwise the researcher's own label."""
    sid = (getattr(evaluation, "sector", "") or "").lower()
    for s in config["thesis"].get("sectors", []):
        if s["id"].lower() == sid:
            return s.get("name") or s["id"]
    return co.vertical


def _sector_for(co, evaluation, config: dict) -> str | None:
    """The thesis sector a scouted company belongs to, or None when it isn't clear."""
    sectors = [s for s in config["thesis"].get("sectors", []) if not s.get("outside_thesis")]
    named = (getattr(evaluation, "sector", "") or "").strip().lower()
    if named in {s["id"].lower() for s in sectors}:
        return next(s["id"] for s in sectors if s["id"].lower() == named)  # the evaluator said which orbit
    vertical = (co.vertical or "").strip().lower()
    for s in sectors:
        if vertical in (s["id"].lower(), (s.get("name") or "").lower(), (s.get("short") or "").lower()):
            return s["id"]
    words = lambda t: {w for w in re.findall(r"[a-z]{4,}", (t or "").lower())}
    have = words(f"{co.vertical} {co.description} {getattr(evaluation, 'one_liner', '')}")
    best, best_n = None, 0
    for s in sectors:
        n = len(have & words(f"{s.get('name')} {s.get('description')}"))
        if n > best_n:
            best, best_n = s["id"], n
    return best if best_n >= 2 else None


def _short_place(text) -> str | None:
    """'HQ London, UK. Key markets: ...' -> 'London, UK'. Research prose is not a place; None when unsure."""
    first = re.sub(r"^(HQ|Headquarters|Headquartered in|Based in)[:\s]+", "", str(text or "").split(".")[0].strip(), flags=re.I)
    return first if 0 < len(first) <= 40 and first.count(",") <= 2 else None


def join_map(enriched: list, raw: list, config: dict, today: str) -> list[dict]:
    """
    Add the scout's strongest finds to the tracker as pending companies.

    A company joins only if scout.auto_add is on, it scored at least
    scout.add_threshold, its sector is clear and it isn't excluded or already
    tracked. It joins with no figures: the next refresh gives it its first
    source-checked numbers, and until then the Observatory draws it hollow.
    Everything else stays in the candidates inbox for a person.
    """
    from shared import tracker
    cfg = config.get("scout", {})
    if not cfg.get("auto_add", False):
        return []
    threshold, limit = float(cfg.get("add_threshold", 7.5)), int(cfg.get("max_add", 2))
    companies = tracker.load()
    known = set(tracker.by_name(companies)) | exclusions(config)
    by_raw = {c.name.lower(): c for c in raw}
    added = []
    for co in sorted(enriched, key=lambda c: -c.evaluation.composite_score):
        if len(added) >= limit:
            break
        ev = co.evaluation
        sector = _sector_for(co, ev, config)
        if ev.composite_score < threshold or not sector or co.name.lower().strip() in known:
            continue
        if cfg.get("require_track", False) and getattr(getattr(ev, "action", None), "value", getattr(ev, "action", "")) != "track":
            continue  # a high score the evaluator itself would only watch stays in the inbox
        src = by_raw.get(co.name.lower())
        link = (src.source_url if src else None) or co.url
        companies.append({
            "id": tracker.next_id(companies), "name": co.name, "aliases": [], "website": co.url,
            "sector": sector, "description": (ev.one_liner or co.description or "").strip().rstrip("."),
            "geo": _short_place(co.geography), "founded": None, "stage": None, "raised": None, "raisedUsdM": None,
            "raisedBasis": None, "investors": [], "lastRound": None, "exit": None, "status": "tracking",
            "writeUp": None,
            "note": f"Found by the scout on {today} and scored {ev.composite_score:.1f} of 10. Figures await the first source check.",
            "dateAdded": today, "lastVerified": None, "verifiedBy": "pending", "confidence": "low",
            "sources": [link] if link else [],
        })
        known.add(co.name.lower().strip())
        added.append({"company": co.name, "sector": sector, "kind": "added",
                      "headline": f"{co.name} joins the map: {(ev.one_liner or co.description or '').strip().rstrip('.')}",
                      "date": today[:7], "source": link})
    if added:
        tracker.save(companies)
        run_path = tracker.DATA / "last_run.json"
        try:  # the edition is written from this file, so the additions show as this week's changes
            run = json.loads(run_path.read_text())
            if run.get("date") == today:
                run["applied"] = run.get("applied", []) + added
                run_path.write_text(json.dumps(run, indent=2, ensure_ascii=False) + "\n")
        except Exception:
            pass
        for a in added:
            print(f"  [JOINED] {a['company']} → {a['sector']}")
    return added


def run_scout(
    config: dict | None = None,
    max_search_queries: int = 10,
    enrich_threshold: float = 7.0,
    output_dir: str = "outputs/daily",
    dry_run: bool = False,
) -> ScoutBrief:
    """Run the full scout pipeline."""
    if config is None:
        config = load_config()

    init_db()
    sources_cfg = config.get("sources", {})
    available = sum(1 for v in _SRC.values() if v is not None) + 2  # modules present, not keys set

    print("\n" + "=" * 60)
    print("  SCOUT AGENT — Deal Sourcing")
    print(f"  Sources available: {available}/12")
    print("=" * 60)

    all_candidates: list[RawCandidate] = []
    source_counts = {}

    # --- Gather from all sources ---
    print("\n[1/5] Gathering candidates...")

    # 1. Web search (primary — always on unless dry run)
    if not dry_run:
        queries = get_search_queries(config)[:max_search_queries]
        print(f"\n  [Web Search] {len(queries)} thesis-targeted queries...")
        web = run_discovery(queries, max_per_query=5)
        all_candidates.extend(web)
        source_counts["web_search"] = len(web)
        print(f"  → {len(web)} candidates")

    # 2. Hacker News (always on)
    print(f"\n  [Hacker News] Show HN + top stories...")
    hn_show = scan_show_hn(max_items=30)
    hn_top = scan_top_stories(max_items=30)
    all_candidates.extend(hn_show + hn_top)
    source_counts["hacker_news"] = len(hn_show) + len(hn_top)
    print(f"  → {source_counts['hacker_news']} candidates")

    # 3. Companies House (needs a free key; without one every call is a 401)
    if (_SRC["companies_house"] and sources_cfg.get("companies_house", {}).get("enabled")
            and os.environ.get("COMPANIES_HOUSE_API_KEY")):
        _run_source("Companies House", _SRC["companies_house"], source_counts, all_candidates, days_back=90)
    else:
        print(f"\n  [Companies House] Skipped")

    # 4. GitHub
    if _SRC["github"] and sources_cfg.get("github_trending", {}).get("enabled"):
        _run_source("GitHub", _SRC["github"], source_counts, all_candidates,
                     min_stars=sources_cfg.get("github_trending", {}).get("min_stars_velocity", 50))
    else:
        print(f"\n  [GitHub] Skipped")

    # 5. Adzuna hiring
    if _SRC["adzuna"] and not dry_run:
        _run_source("Adzuna Hiring", _SRC["adzuna"], source_counts, all_candidates)
    else:
        print(f"\n  [Adzuna] Skipped")

    # 6. RSS feeds
    if _SRC["rss"] and sources_cfg.get("rss_feeds", {}).get("enabled"):
        feeds = sources_cfg.get("rss_feeds", {}).get("feeds", [])
        _run_source("RSS Feeds", _SRC["rss"], source_counts, all_candidates,
                     feeds=feeds if feeds else None)
    else:
        print(f"\n  [RSS] Skipped")

    # 7. Product Hunt
    if _SRC["producthunt"] and not dry_run:
        _run_source("Product Hunt", _SRC["producthunt"], source_counts, all_candidates)
    else:
        print(f"\n  [Product Hunt] Skipped")

    # 8. Reddit: blocks GitHub's runners (HTTP 403), so off unless switched on in the thesis
    if _SRC["reddit"] and not dry_run and sources_cfg.get("reddit", {}).get("enabled"):
        _run_source("Reddit", _SRC["reddit"], source_counts, all_candidates)
    else:
        print(f"\n  [Reddit] Skipped")

    # 9. Patents: the free USPTO (PatentsView) endpoint was retired; off unless switched on
    if _SRC["patents"] and not dry_run and sources_cfg.get("patents", {}).get("enabled"):
        _run_source("Patents", _SRC["patents"], source_counts, all_candidates)
    else:
        print(f"\n  [Patents] Skipped")

    # 10. Podcasts (20VC, Riding Unicorns, etc.)
    if _SRC["podcasts"] and not dry_run:
        _run_source("Podcasts", _SRC["podcasts"], source_counts, all_candidates)
    else:
        print(f"\n  [Podcasts] Skipped")

    # 11. Twitter/X
    if _SRC["twitter"] and not dry_run:
        _run_source("Twitter/X", _SRC["twitter"], source_counts, all_candidates)
    else:
        print(f"\n  [Twitter/X] Skipped")

    # 12. SEC Form D: US private share sales, usually filed before any press
    form_d_cfg = sources_cfg.get("sec_form_d", {})
    if _SRC["sec_form_d"] and not dry_run and form_d_cfg.get("enabled"):
        _run_source("SEC Form D", _SRC["sec_form_d"], source_counts, all_candidates,
                     terms=form_d_cfg.get("terms"), days_back=form_d_cfg.get("days_back", 14),
                     min_sold=float(form_d_cfg.get("min_sold_usd", 2_000_000)), contact=form_d_cfg.get("contact"))
    else:
        print(f"\n  [SEC Form D] Skipped")

    # 13. Investor portfolio pages: what is listed now that was not last week
    pages = sources_cfg.get("investor_tracking", {}).get("portfolio_pages") or []
    if _SRC["portfolio"] and not dry_run and pages:
        _run_source("Investor portfolios", _SRC["portfolio"], source_counts, all_candidates, pages=pages)
    else:
        print(f"\n  [Investor portfolios] Skipped")

    # Filings by companies already on the map go to the review file, not the candidate list.
    if not dry_run and sources_cfg.get("filings", {}).get("enabled", True):
        print(f"\n  [Filings] Checking tracked companies...")
        try:
            from agents.scout.filings import check_tracked
            check_tracked(sec=bool(form_d_cfg.get("enabled")))
        except Exception as e:
            print(f"  → Failed ({e})")

    raw_count = len(all_candidates)
    print(f"\n  ┌─────────────────────────────────")
    print(f"  │ Total raw candidates: {raw_count}")
    for src, count in source_counts.items():
        print(f"  │   {src}: {count}")
    print(f"  └─────────────────────────────────")

    # --- Dedup ---
    print("\n[2/5] Deduplicating...")
    from shared import tracker as _tracker
    known = set(_tracker.by_name(_tracker.load())) | _load_seen() | exclusions(config)
    new = [c for c in all_candidates if not is_seen(c.name) and c.name.lower().strip() not in known]
    seen_batch = set()
    deduped = []
    for c in new:
        key = c.name.lower().strip()
        if key not in seen_batch:
            seen_batch.add(key)
            deduped.append(c)
    print(f"  {raw_count} raw → {len(deduped)} new")

    if not deduped:
        return ScoutBrief(date=datetime.utcnow().strftime("%Y-%m-%d"),
                          raw_candidates=raw_count, passed_dedup=0, high_scoring=0)

    # --- Evaluate ---
    print(f"\n[3/5] Evaluating {len(deduped)} candidates...")
    scout_cfg = config.get("scout", {})
    shortlist = deduped if dry_run else triage(deduped, config, keep=scout_cfg.get("max_evaluate", 15),
                                               per_sector=scout_cfg.get("min_per_sector", 2))
    evaluations = [] if dry_run else evaluate_batch(shortlist, config)
    if dry_run:
        print("  [DRY RUN] Skipped")

    for ev in evaluations:
        mark_seen(ev.company_name, source="scout", composite_score=ev.composite_score, action=ev.action.value)
        save_evaluation(ev.company_name, ev.model_dump())
    if evaluations:
        _save_seen({e.company_name.lower().strip() for e in evaluations})

    # --- Enrich ---
    enrich_threshold = float(config.get("scout", {}).get("enrich_threshold", enrich_threshold))
    high_scoring = [e for e in evaluations if e.composite_score >= enrich_threshold]
    print(f"\n[4/5] Enriching {len(high_scoring)} companies scoring {enrich_threshold}+...")

    enriched_track, enriched_watch = [], []
    max_enrich = scout_cfg.get("max_enrich", 3)  # deep research is the dearest call: top few only
    if not dry_run:
        for ev in evaluations:
            if len(enriched_track) + len(enriched_watch) >= max_enrich:
                break
            orig = next((c for c in deduped if c.name.lower() == ev.company_name.lower()), None)
            url = orig.url if orig else None
            if ev.action == Action.TRACK and ev.composite_score >= enrich_threshold:
                print(f"  Enriching: {ev.company_name}...")
                try:
                    enriched_track.append(enrich_company(ev.company_name, url, ev))
                except Exception as e:
                    print(f"  [STOP] enrichment stopped: {e}")
                    break
            elif ev.action == Action.WATCH:
                try:
                    enriched_watch.append(enrich_company(ev.company_name, url, ev))
                except Exception as e:
                    print(f"  [STOP] enrichment stopped: {e}")
                    break

    # --- Brief ---
    print(f"\n[5/5] Generating brief...")
    skipped = [{"name": ev.company_name, "reason": ev.reasoning[:100]}
               for ev in evaluations if ev.action == Action.SKIP]

    brief = ScoutBrief(
        date=datetime.utcnow().strftime("%Y-%m-%d"),
        raw_candidates=raw_count, passed_dedup=len(deduped),
        high_scoring=len(high_scoring),
        recommended_track=enriched_track, watch_list=enriched_watch,
        skipped=skipped,
    )

    if not dry_run:
        _save_candidates(brief, deduped, config)
        joined = join_map(enriched_track, deduped, config, brief.date) or []
        _save_decisions(brief.date, evaluations,
                        joined={str(j.get("company") or j.get("name") or "").lower().strip() for j in joined},
                        radar={c.name.lower().strip() for c in enriched_track + enriched_watch}, config=config)

    output_path = Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)
    brief_file = output_path / f"scout_{brief.date}.md"
    brief_file.write_text(format_brief(brief, config, source_counts), encoding='utf-8')
    print(f"\n  Brief → {brief_file}")
    log_run("scout", raw_count=raw_count, passed_count=len(deduped), output_path=str(brief_file))

    print(f"\n{'=' * 60}")
    print(f"  SCOUT COMPLETE")
    print(f"  Raw: {raw_count} | New: {len(deduped)} | Track: {len(enriched_track)} | Watch: {len(enriched_watch)}")
    print(f"{'=' * 60}\n")
    return brief


def format_brief(brief: ScoutBrief, config: dict, source_counts: dict = None) -> str:
    """Format as VC-grade markdown."""
    thesis_name = config["thesis"].get("name", "")
    lines = [
        f"# Scout Brief — {brief.date}",
        f"**Thesis:** {thesis_name}",
        "",
        "## Pipeline Summary",
        "",
        f"| Stage | Count |",
        f"|-------|-------|",
        f"| Raw candidates scanned | {brief.raw_candidates} |",
        f"| Passed deduplication | {brief.passed_dedup} |",
        f"| Scored 7+ (enriched) | {brief.high_scoring} |",
        f"| **Recommended: Track** | **{len(brief.recommended_track)}** |",
        f"| Watch list | {len(brief.watch_list)} |",
        "",
    ]

    if source_counts:
        lines.append("**Sources scanned:**")
        for src, count in source_counts.items():
            lines.append(f"- {src.replace('_', ' ').title()}: {count}")
        lines.append("")

    if brief.recommended_track:
        lines.extend(["---\n", "## Recommended: Track\n",
                       "*Scored 7+ against thesis. Warrant a first meeting.*\n"])
        for company in brief.recommended_track:
            ev = company.evaluation
            lines.extend([
                f"### {company.name}", f"**{ev.one_liner}**", "",
                f"| | |", f"|---|---|",
                f"| **Sector** | {company.vertical} |",
                f"| **Stage** | {company.stage.value} |",
                f"| **Geography** | {company.geography or 'N/A'} |",
                f"| **Founded** | {company.founded or 'N/A'} |",
                f"| **Funding** | {company.funding_total or 'N/A'} |",
                f"| **Last Round** | {company.last_round or 'N/A'} |",
                f"| **Investors** | {', '.join(company.investors) if company.investors else 'N/A'} |",
                "",
                f"**Founders:** {', '.join(company.founders) if company.founders else 'N/A'}",
                f"**Founder-Market Fit:** {company.founder_backgrounds or 'N/A'}",
                "", "#### Thesis Scorecard", "",
                f"| Dimension | Score | Notes |",
                f"|-----------|-------|-------|",
                *[f"| {k.replace('_', ' ').title()} | **{ev.scores.get(k) or '?'}**/10 | |"
                  for k in config["thesis"].get("evaluation_rubric", {})],
                f"| **Composite** | **{ev.composite_score}**/10 | |",
                "",
                f"**Bull case:** {ev.bull_case}", "",
                f"**Bear case:** {ev.bear_case}", "",
                f"**Competitive landscape:** {company.competitive_landscape or 'N/A'}", "",
                f"**Regulatory context:** {company.regulatory_context or 'N/A'}", "",
                f"**Product maturity:** {company.product_maturity or 'N/A'}", "",
                f"**TAM estimate:** {company.tam_estimate or 'N/A'}",
                "",
                f"**Revenue model:** {company.revenue_model or 'N/A'}",
                "",
                f"**Distribution:** {company.gtm_strategy or 'N/A'}",
                "",
                f"**Distribution advantage:** {company.distribution_advantage or 'N/A'}",
                "",
                f"**Investor quality:** {company.investor_quality or 'N/A'}",
                "",
                f"**Exit comparables:** {company.exit_comparables or 'N/A'}",
                "",
                "---\n",
            ])

    if brief.watch_list:
        lines.append("## Watch List\n")
        for company in brief.watch_list:
            ev = company.evaluation
            lines.extend([
                f"**{company.name}** ({ev.composite_score}/10) — {ev.one_liner}",
                f"- Bull: {ev.bull_case}", f"- Bear: {ev.bear_case}", "",
            ])

    if brief.skipped:
        lines.extend(["---\n", f"## Skipped ({len(brief.skipped)})\n"])
        for s in brief.skipped[:15]:
            lines.append(f"- **{s['name']}**: {s['reason']}")
        if len(brief.skipped) > 15:
            lines.append(f"\n*...and {len(brief.skipped) - 15} more*")

    lines.extend([
        "", "---",
        f"*Generated by [thesis-agent](https://github.com/lachlan-sear/thesis-agent) on {brief.date}.*",
        f"*Sources scanned this run: {', '.join(sorted((source_counts or {}).keys())) or 'none'}.*",
    ])
    return "\n".join(lines)
