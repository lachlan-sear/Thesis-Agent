"""
Filings by companies already on the map: SEC Form D (US) and Companies House
share allotments (UK). Each is a primary record that shares were sold, with
no round name and no investors, so it goes to data/review.json for a person
and is never applied to the tracker on its own.
"""

from __future__ import annotations

import json

from shared import tracker

REVIEW_PATH = tracker.DATA / "review.json"


def hold(signals: list[dict], path=REVIEW_PATH) -> int:
    """Add signals to the review file, skipping any whose source is already there. Returns how many were new."""
    try:
        held = json.loads(path.read_text())
    except Exception:
        held = []
    have = {(h.get("change") or {}).get("source") for h in held}
    fresh = [s for s in signals if s["change"]["source"] not in have]
    if fresh:
        path.write_text(json.dumps(fresh + held, indent=2, ensure_ascii=False) + "\n")
    return len(fresh)


def check_tracked(companies: list[dict] | None = None, sec: bool = True) -> int:
    from agents.scout.sources.sec_form_d import tracked_filings
    from agents.scout.sources.companies_house import tracked_allotments
    companies = companies if companies is not None else tracker.load()
    signals = []
    checks = ([("SEC Form D", tracked_filings)] if sec else []) + [("Companies House", tracked_allotments)]
    for name, func in checks:
        try:
            found = func(companies)
            print(f"  [{name}] {len(found)} filing(s) by tracked companies")
            signals += found
        except Exception as e:
            print(f"  [{name}] failed ({e})")
    new = hold(signals)
    if new:
        print(f"  → {new} held for review")
    return new
