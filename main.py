#!/usr/bin/env python3
"""
thesis-agent — a deal-intelligence engine any fund can point at its own thesis.

Usage:
    python main.py weekly                 # The scheduled run: refresh, scout, radar, ops, events, publish
    python main.py run --refresh          # Check every tracked company for rounds, exits, shutdowns
    python main.py run --scout            # Source new companies against the thesis
    python main.py run --radar [--weekly] # Market signals (and weekly synthesis)
    python main.py run --ops              # Tracker staleness and cross-references
    python main.py run --events           # Upcoming outbound triggers
    python main.py run --all --dry-run    # Everything, no API calls
    python main.py publish                # Rebuild data/observatory.json for the Observatory
    python main.py check                  # Validate thesis.yaml and the tracker
    python main.py thesis                 # Print the thesis as the agents see it
    python main.py health                 # Tracker freshness summary
"""

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:  # .env support is optional; Actions passes secrets as env vars
    pass

from shared.config_loader import get_thesis_text, load_config, sector_map


def _banner(config):
    print(f"\n{'#' * 60}\n  thesis-agent — {config['thesis'].get('name', '')}"
          f"\n  {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}\n{'#' * 60}")


def cmd_run(args):
    config = load_config()
    picks = {k: args.all or getattr(args, k) for k in ("refresh", "scout", "radar", "ops", "events")}
    if not any(picks.values()):
        print("Specify at least one agent: --all, --refresh, --scout, --radar, --ops or --events")
        return
    _banner(config)
    if picks["refresh"]:
        from agents.refresh.refresh import run_refresh
        run_refresh(config=config, dry_run=args.dry_run, limit=args.limit)
    if picks["scout"]:
        from agents.scout.scout import run_scout
        run_scout(config=config, max_search_queries=args.max_queries,
                  output_dir="outputs/weekly", dry_run=args.dry_run)
    if picks["radar"]:
        from agents.radar.radar import run_radar
        run_radar(config=config, weekly=args.weekly, output_dir="outputs/weekly", dry_run=args.dry_run)
    if picks["ops"]:
        from agents.ops.ops import run_ops
        run_ops(config=config, output_dir="outputs/weekly", dry_run=args.dry_run)
    if picks["events"]:
        from agents.events.events import run_events
        run_events(config=config, output_dir="outputs/weekly", dry_run=args.dry_run)


def cmd_weekly(args):
    """The scheduled pipeline. Each stage is isolated so one failure doesn't lose the rest."""
    config = load_config()
    _banner(config)
    from agents.refresh.refresh import run_refresh
    stages = [] if getattr(args, "skip_refresh", False) else [
        ("refresh", lambda: run_refresh(config=config, dry_run=args.dry_run))]
    if not args.refresh_only:
        from agents.scout.scout import run_scout
        from agents.radar.radar import run_radar
        from agents.ops.ops import run_ops
        from agents.events.events import run_events
        stages += [
            ("scout", lambda: run_scout(config=config, max_search_queries=args.max_queries,
                                        output_dir="outputs/weekly", dry_run=args.dry_run)),
            ("radar", lambda: run_radar(config=config, weekly=True, output_dir="outputs/weekly", dry_run=args.dry_run)),
            ("ops", lambda: run_ops(config=config, output_dir="outputs/weekly", dry_run=args.dry_run)),
            ("events", lambda: run_events(config=config, output_dir="outputs/weekly", dry_run=args.dry_run)),
        ]
    failed = []
    for name, fn in stages:
        try:
            fn()
        except Exception as e:
            failed.append(name)
            print(f"\n  [ERROR] {name} failed: {e}\n")
    if not args.dry_run:
        from shared.publish import build
        out = build(config)
        print(f"  Published edition {out['edition']['number'] if out['edition'] else '-'} → data/observatory.json")
    if "refresh" in failed:
        sys.exit(1)  # the tracker is the product; a failed refresh should show red in Actions


def cmd_calibrate(args):
    """
    Score companies already on the map with the same evaluator and the same
    thin inputs the scout gives a new lead (name, site, one line). The spread
    shows what score a company the fund already rates actually gets, which is
    the honest place to set scout.add_threshold.
    """
    import json, statistics
    from datetime import datetime
    from pathlib import Path
    from shared import tracker
    from shared.models import RawCandidate
    from agents.scout.evaluator import evaluate_candidate
    config = load_config()
    sectors = [s for s in config["thesis"]["sectors"] if not s.get("outside_thesis")]
    live = [c for c in tracker.load() if c.get("status") != "exited"]
    picks = []
    for s in sectors:  # the largest, the middle and the smallest by capital raised: a spread, chosen by rule
        group = sorted((c for c in live if c["sector"] == s["id"]), key=lambda c: -(c.get("raisedUsdM") or 0))
        idx = sorted({0, len(group) // 2, len(group) - 1}) if group else []
        picks += [group[i] for i in idx][:args.per_sector]
    rows = []
    for c in picks:
        try:
            ev = evaluate_candidate(RawCandidate(name=c["name"], url=c.get("website"), description=c.get("description") or "",
                                                 source="calibration"), config)
        except Exception as e:
            print(f"  [STOP] {e}")
            break
        # The file is public: keep the spread, not who scored what.
        rows.append({"onMap": c["sector"], "placed": ev.sector, "score": ev.composite_score, "action": ev.action.value})
        print(f"  {ev.composite_score:4.1f}  {c['name']}  (on the map: {c['sector']}; placed: {ev.sector or '?'}; {ev.action.value})")
    scored = sorted(r["score"] for r in rows if r["score"] > 0)
    if not scored:
        print("  Nothing scored."); return
    q = statistics.quantiles(scored, n=4) if len(scored) >= 4 else [scored[0], statistics.median(scored), scored[-1]]
    today = datetime.utcnow().strftime("%Y-%m-%d")
    summary = {"date": today, "n": len(scored), "min": scored[0], "lowerQuartile": round(q[0], 1),
               "median": round(statistics.median(scored), 1), "upperQuartile": round(q[2], 1), "max": scored[-1],
               "thresholdInForce": config.get("scout", {}).get("add_threshold"),
               "sectorAgreement": sum(1 for r in rows if r["placed"] == r["onMap"]), "results": rows}
    (tracker.DATA / "calibration.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n")
    out = Path("outputs/weekly"); out.mkdir(parents=True, exist_ok=True)
    lines = [f"# Calibration, {today}", "",
             f"{len(scored)} companies already on the map, scored as the scout scores a new lead.", "",
             f"- Lowest {scored[0]}, lower quartile {summary['lowerQuartile']}, median {summary['median']}, "
             f"upper quartile {summary['upperQuartile']}, highest {scored[-1]}",
             f"- Bar in force: {summary['thresholdInForce']}",
             f"- Placed in the same orbit as the map: {summary['sectorAgreement']} of {len(rows)}", "",
             "| On the map | Placed | Score | Action |", "|---|---|---|---|"]
    lines += [f"| {r['onMap']} | {r['placed'] or '?'} | {r['score']} | {r['action']} |"
              for r in sorted(rows, key=lambda r: -r["score"])]
    (out / f"calibration_{today}.md").write_text("\n".join(lines) + "\n")
    print(f"\n  Lower quartile {summary['lowerQuartile']}, median {summary['median']}; bar in force {summary['thresholdInForce']}")


def cmd_publish(args):
    from shared.publish import build
    out = build()
    print(f"  data/observatory.json: {len(out['companies'])} companies, edition {out['edition'] and out['edition']['number']}")


def cmd_check(args):
    """Validate the thesis and tracker; exits non-zero on any problem (used in CI)."""
    from shared import tracker
    config = load_config()
    problems = []
    t = config.get("thesis", {})
    sectors = sector_map(config)
    if not sectors:
        problems.append("thesis.sectors is empty")
    weights = t.get("evaluation_weights") or {}
    if weights and abs(sum(weights.values()) - 1.0) > 0.01:
        problems.append(f"evaluation_weights sum to {sum(weights.values()):.2f}, not 1.0")
    if weights and set(weights) - set(t.get("evaluation_rubric", {})):
        problems.append(f"weights without a rubric entry: {sorted(set(weights) - set(t.get('evaluation_rubric', {})))}")
    problems += tracker.validate(tracker.load(), set(sectors))
    if problems:
        print("  Problems:\n  - " + "\n  - ".join(problems))
        sys.exit(1)
    print(f"  OK: {len(sectors)} sectors, {len(tracker.load())} companies, rubric of {len(t.get('evaluation_rubric', {}))}")


def cmd_thesis(args):
    print(f"\n{get_thesis_text(load_config())}\n")


def cmd_health(args):
    from shared import tracker
    rows = tracker.load()
    pending = [c for c in rows if c.get("verifiedBy") == "pending"]
    stale = [c for c in rows if (tracker.days_since(c.get("lastVerified")) or 999) > 30
             and c.get("status") not in ("exited", "shut_down")]
    print(f"\n  Tracker: {len(rows)} companies | {len(pending)} awaiting first check | {len(stale)} not checked in 30 days")
    for c in stale[:15]:
        print(f"    {c['name']:<24} last checked {c.get('lastVerified') or 'never'}")
    print()


def main():
    parser = argparse.ArgumentParser(description="thesis-agent", formatter_class=argparse.RawDescriptionHelpFormatter,
                                     epilog=__doc__)
    sub = parser.add_subparsers(dest="command")

    run = sub.add_parser("run", help="Run individual agents")
    for flag in ("all", "refresh", "scout", "radar", "ops", "events", "weekly", "dry_run"):
        run.add_argument(f"--{flag.replace('_', '-')}", action="store_true")
    run.add_argument("--max-queries", type=int, default=24)
    run.add_argument("--limit", type=int, default=None, help="Max companies for --refresh")
    run.set_defaults(func=cmd_run)

    weekly = sub.add_parser("weekly", help="The scheduled weekly pipeline")
    weekly.add_argument("--dry-run", action="store_true")
    weekly.add_argument("--refresh-only", action="store_true")
    weekly.add_argument("--skip-refresh", action="store_true", help="Scout and market scan only")
    weekly.add_argument("--max-queries", type=int, default=24)
    weekly.set_defaults(func=cmd_weekly)

    memo = sub.add_parser("memo", help="Write mini-memos for companies whose record has changed")
    memo.add_argument("--company", default=None)
    memo.add_argument("--force", action="store_true")
    memo.set_defaults(func=lambda a: __import__("agents.memo.memo", fromlist=["run"]).run(only=a.company, force=a.force))

    sub.add_parser("recheck", help="Look for a second source for each change held for review").set_defaults(
        func=lambda a: (__import__("agents.refresh.refresh", fromlist=["run_recheck"]).run_recheck(), cmd_publish(a)))

    cal = sub.add_parser("calibrate", help="Score companies already on the map, to set the scout's bar")
    cal.add_argument("--per-sector", type=int, default=3)
    cal.set_defaults(func=cmd_calibrate)

    for name, fn in (("publish", cmd_publish), ("check", cmd_check), ("thesis", cmd_thesis), ("health", cmd_health)):
        sub.add_parser(name).set_defaults(func=fn)

    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        return
    args.func(args)


if __name__ == "__main__":
    main()
