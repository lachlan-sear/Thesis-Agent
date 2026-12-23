"""
Mini-memos.

One short memo per company on the map, written by the model from the tracker's
own sourced record and nothing else: what permission the buyer needs and
whether the company holds it, why it sits in its orbit, what has to be true,
the open questions, and who might buy it.

Rules that keep it honest:
  - The model is given the record and told to state no figure, date, person
    or customer that is not in it. A memo is a reading of the record, not
    new research.
  - No verdict and no score by default. A number computed from a few public
    lines reads as a judgement the record cannot support; set
    memos.show_scores in thesis.yaml to include the rubric scores.
  - A memo is written with "reviewed": false and is not published until a
    person sets it to true.
  - Companies listed under memos.by_hand are never written by the model.
  - A memo is rewritten only when the company's record has changed.

Files: data/memos/<slug>.json. data/memos/human.json lists memos written by a
person (date, title, availability); their text is not kept in this repository.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime

from shared import tracker
from shared.claude_client import get_client
from shared.config_loader import load_config

MEMOS = tracker.DATA / "memos"
FACT_KEYS = ("name", "sector", "description", "note", "stage", "raised", "lastRound", "investors", "geo", "founded",
             "acquisitions", "exit", "status")
MOATS = ("regulatory or approval", "data", "workflow", "network", "none")

SYSTEM = """You write short internal memos for an investor whose thesis is below.
You are given one company's RECORD: every fact in it has a public source.

{thesis}

RULES
- Use only the RECORD and the thesis. State no figure, date, person, customer, product name or event that is not in the RECORD.
  Where the RECORD does not say, write "The public record does not say." and stop; never guess.
- Judge the company against its own sector's permission, as written in the thesis.
- British English. Plain sentences. No praise words, no hype, no hedging stacks, no verdict on whether to invest.
- Each text field is at most 55 words. Each list has two or three items of at most 22 words.

Return JSON only:
{{
  "permission": "What the buyer needs before this can be used, and what the RECORD shows the company holds",
  "fit": "Why it sits in this orbit of the thesis",
  "moat": "one of: regulatory or approval | data | workflow | network | none",
  "must_be_true": ["what has to be true for this to be a durable company"],
  "questions": ["open questions a person should answer before forming a view"],
  "acquirers": "The kind of buyer that would want this and why. Name a company only if the RECORD names it."{scores}
}}"""

SCORES = """,
  "scores": {{{dims}}}"""


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def record(company: dict, config: dict) -> dict:
    """The sourced facts the memo may draw on."""
    sectors = {s["id"]: s for s in config["thesis"].get("sectors", [])}
    out = {k: company.get(k) for k in FACT_KEYS if company.get(k) not in (None, "", [])}
    out["sector"] = sectors.get(company["sector"], {}).get("name", company["sector"])
    if isinstance(out.get("lastRound"), dict):
        out["lastRound"] = {k: v for k, v in out["lastRound"].items() if k != "source" and v}
    for deal in out.get("acquisitions") or []:
        deal.pop("source", None)
    return out


def facts_hash(rec: dict) -> str:
    return hashlib.sha256(json.dumps(rec, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def _clean(text, limit: int = 420) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()[:limit]


def write_memo(company: dict, config: dict, client=None, today: str | None = None) -> dict:
    """Ask the model for one memo. Raises on an unusable answer so a bad memo is never stored."""
    cfg = config.get("memos", {})
    rec = record(company, config)
    rubric = config["thesis"].get("evaluation_rubric", {}) if cfg.get("show_scores") else {}
    from shared.config_loader import get_thesis_text
    system = SYSTEM.format(thesis=get_thesis_text(config),
                           scores=SCORES.format(dims=", ".join(f'"{k}": "1-10 or null"' for k in rubric)) if rubric else "")
    client = client or get_client()
    answer = client.complete_json(task_type="memo", system=system,
                                  prompt="RECORD\n" + json.dumps(rec, indent=1, ensure_ascii=False), max_tokens=6000)
    if not isinstance(answer, dict) or not answer.get("permission") or not answer.get("fit"):
        raise ValueError(f"unusable memo for {company['name']}")
    moat = _clean(answer.get("moat"), 40).lower()
    memo = {
        "slug": slug(company["name"]), "company": company["name"], "sector": company["sector"],
        "date": today or datetime.utcnow().strftime("%Y-%m-%d"), "basis": "agent", "reviewed": False,
        "permission": _clean(answer["permission"]), "fit": _clean(answer["fit"]),
        "moat": moat if moat in MOATS else "",
        "mustBeTrue": [_clean(x, 200) for x in (answer.get("must_be_true") or []) if _clean(x)][:3],
        "questions": [_clean(x, 200) for x in (answer.get("questions") or []) if _clean(x)][:3],
        "acquirers": _clean(answer.get("acquirers")),
        "factsHash": facts_hash(rec),
    }
    if rubric:
        memo["scores"] = {k: v for k, v in (answer.get("scores") or {}).items()
                          if k in rubric and (v is None or (isinstance(v, int) and 1 <= v <= 10))}
    return memo


def run(only: str | None = None, force: bool = False, config: dict | None = None, client=None) -> dict:
    """Write memos that are missing or whose company's record has changed. Returns counts."""
    config = config or load_config()
    cfg = config.get("memos", {})
    by_hand = {n.lower() for n in cfg.get("by_hand", [])}
    MEMOS.mkdir(parents=True, exist_ok=True)
    counts = {"written": 0, "current": 0, "by_hand": 0, "failed": 0}
    for c in tracker.load():
        if only and c["name"].lower() != only.lower():
            continue
        if c["name"].lower() in by_hand or c.get("status") == "exited":
            counts["by_hand"] += 1
            continue
        path = MEMOS / f"{slug(c['name'])}.json"
        try:
            old = json.loads(path.read_text())
        except Exception:
            old = None
        if old and not force and old.get("factsHash") == facts_hash(record(c, config)):
            counts["current"] += 1
            continue
        try:
            memo = write_memo(c, config, client)
        except Exception as e:
            if "exhausted" in str(e).lower() or "credit" in str(e).lower():
                print(f"  [STOP] {e}")
                break
            print(f"  [WARN] {c['name']}: {e}")
            counts["failed"] += 1
            continue
        path.write_text(json.dumps(memo, indent=2, ensure_ascii=False) + "\n")
        counts["written"] += 1
        print(f"  wrote {c['name']}")
    print(f"  Memos: {counts['written']} written, {counts['current']} already current, "
          f"{counts['by_hand']} left to a person, {counts['failed']} failed")
    return counts
