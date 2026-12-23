"""
Publish: turn the tracker and the latest run into data/observatory.json.

The Observatory (a separate Next.js app) fetches that one file, so a fund that
forks this repo gets its own map by pointing the Observatory at its own copy.
Each run also writes a dated edition to data/editions/, which is the archive
the Observatory lists as "Editions".
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from shared import tracker
from shared.config_loader import exclusions, load_config

DATA = tracker.DATA
LAST_RUN = DATA / "last_run.json"
EDITIONS = DATA / "editions"
OUT = DATA / "observatory.json"
CANDIDATES = DATA / "candidates.json"
REVIEW = DATA / "review.json"


def _read(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def write_edition(run: dict) -> dict:
    """Write data/editions/<date>.json for this run (idempotent per date)."""
    EDITIONS.mkdir(parents=True, exist_ok=True)
    existing = sorted(EDITIONS.glob("*.json"))
    path = EDITIONS / f"{run['date']}.json"
    number = next((json.loads(p.read_text())["number"] for p in existing if p.name == path.name),
                  len(existing) + 1)
    edition = {
        "number": number,
        "date": run["date"],
        "kind": run.get("kind", "weekly"),
        "checked": run.get("checked", 0),
        "applied": len(run.get("applied", [])),
        "held": run.get("held", 0),
        "changes": run.get("applied", []),
        "note": run.get("note", ""),
    }
    path.write_text(json.dumps(edition, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return edition


def _memos(config: dict, hidden: set) -> dict:
    """Reviewed agent memos, keyed by slug. Unreviewed ones, and companies left to a person, stay out."""
    if not config.get("memos", {}).get("enabled"):
        return {}
    by_hand = {n.lower() for n in config.get("memos", {}).get("by_hand", [])}
    out = {}
    for path in sorted((DATA / "memos").glob("*.json")):
        if path.name == "human.json":
            continue
        m = _read(path, None)
        if not m or not m.get("reviewed") or m["company"].lower() in hidden or m["company"].lower() in by_hand:
            continue
        out[m["slug"]] = {k: m[k] for k in ("company", "date", "permission", "fit", "moat", "mustBeTrue", "questions", "acquirers") if k in m}
        if config["memos"].get("show_scores") and m.get("scores"):
            out[m["slug"]]["scores"] = m["scores"]
    return out


def build(config: dict | None = None) -> dict:
    config = config or load_config()
    thesis = config["thesis"]
    hidden = exclusions(config)
    run = _read(LAST_RUN, None)
    edition = write_edition(run) if run else None

    companies = [c for c in tracker.load() if c["name"].lower() not in hidden]
    editions = []
    history = []  # every change ever applied, newest edition first, for the monthly view
    for p in sorted(EDITIONS.glob("*.json"), reverse=True):
        e = _read(p, None)
        if e:
            history += [c | {"edition": e["date"]} for c in e.get("changes", [])
                        if c.get("company", "").lower() not in hidden]
            editions.append({k: e[k] for k in ("number", "date", "kind", "checked", "applied", "held")} |
                            {"headlines": [c["headline"] for c in e.get("changes", [])][:4]})
    latest = edition or (_read(sorted(EDITIONS.glob("*.json"))[-1], None) if list(EDITIONS.glob("*.json")) else None)

    on_map = {c["name"].lower() for c in companies}
    candidates = [c for c in _read(CANDIDATES, []) if c["name"].lower() not in hidden and c["name"].lower() not in on_map]
    if candidates:
        newest = candidates[0]["date"]
        candidates = [c for c in candidates if c["date"] == newest]

    out = {
        "schema": 1,
        "generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "thesis": {
            "fund": thesis.get("fund", ""),
            "name": thesis.get("name", ""),
            "coreBelief": " ".join((thesis.get("core_belief") or "").split()),
            "updated": thesis.get("updated", ""),
            "stage": thesis.get("stage_focus", {}).get("sweet_spot", ""),
            "geography": thesis.get("geography", {}),
            "sectors": [{k: s.get(k) for k in ("id", "name", "short", "description", "color", "outside_thesis")}
                        | {"description": " ".join((s.get("description") or "").split())}
                        for s in thesis.get("sectors", [])],
            "lenses": [f["name"] for f in thesis.get("frameworks", [])],
        },
        "edition": latest and {k: latest[k] for k in ("number", "date", "kind", "checked", "applied", "held", "note") if k in latest},
        "changes": (latest or {}).get("changes", []),
        "editions": editions,
        "history": history,
        "reports": [{"month": m, **v} for m, v in sorted(_read(DATA / "reports" / "index.json", {}).items(), reverse=True)],
        "companies": companies,
        "candidates": candidates,
        "heldForReview": len(_read(REVIEW, [])),
        "memos": _memos(config, hidden),
        "writtenMemos": {k: v for k, v in _read(DATA / "memos" / "human.json", {}).items()},
        "contact": config.get("contact") or {},
        "calls": [c for c in _read(DATA / "calls.json", []) if (c.get("company") or "").lower() not in hidden],
        "scout": {
            "autoAdd": bool(config.get("scout", {}).get("auto_add")),
            "addThreshold": config.get("scout", {}).get("add_threshold"),
            "requireTrack": bool(config.get("scout", {}).get("require_track")),
            "calibration": (lambda c: c and {k: c.get(k) for k in ("date", "n", "min", "lowerQuartile", "median", "upperQuartile", "max")})(_read(DATA / "calibration.json", None)),
        },
        "audit": _read(DATA / "source_audit.json", None),
        "method": {
            "schedule": config.get("scheduling", {}).get("weekly", "Weekly"),
            "requireSourceMatch": config.get("refresh", {}).get("require_source_match", True),
            "excludedCount": len(hidden),
        },
    }
    OUT.write_text(json.dumps(out, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return out
