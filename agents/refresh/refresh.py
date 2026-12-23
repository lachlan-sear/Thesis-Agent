"""
Refresh agent — keeps the tracker true, every week.

For each tracked company (pending first, then stalest), Claude searches the
web for anything new since the company was last checked: a round, an exit, a
shutdown. Each finding must cite the page that states it. shared/verify.py then
reads that page; a change is applied only if the page names the company and
the amount (or the acquirer). Everything else is held in data/review.json for
a human, with the reason. Nothing is applied on the model's word alone.
"""

from __future__ import annotations

import re
import json
from datetime import date, datetime, timezone
from pathlib import Path

from shared import tracker, verify
from shared.config_loader import load_config, sector_map

REVIEW_PATH = tracker.DATA / "review.json"
STAGES = ["Pre-Seed", "Seed", "Series A", "Series B", "Series C", "Series D", "Series E", "Series F", "Growth"]

SYSTEM = """You are a venture analyst keeping a deal tracker accurate.
You check one company for material events since a given date and report only
what a source you opened actually states. Never infer, estimate or round.
If you find nothing new, say so. Return ONLY JSON."""

PROMPT = """Company: {name}
Website: {website}
What it does: {description}
Based in: {geo}
Tracker currently says: stage {stage}; raised {raised}; last round {last_round}.
Check for events after {since}.

Search the web, then return JSON:
{{
  "changes": [
    {{"kind": "round", "round": "Series A", "amount": "$50M", "date": "YYYY-MM",
      "leads": "lead investor(s)", "valuation": "post-money if reported, else empty",
      "total_raised": "total raised if the same source states it, else empty",
      "source": "URL of the page that states this round"}},
    {{"kind": "exit", "acquirer": "who", "type": "acquisition|ipo", "date": "YYYY-MM",
      "value": "if disclosed, else 'Not disclosed'", "state": "announced|completed",
      "source": "URL of the page that states it"}},
    {{"kind": "shutdown", "date": "YYYY-MM", "source": "URL"}}
  ],
  {baseline_block}
  "summary": "one plain sentence on what changed, or 'No change found'"
}}
Rules: include a change only if it happened after {since} and the cited page states it.
Amounts keep their original currency and are written like $50M, €32M, £4.5M, $1.2B.
An empty "changes" list is a good answer when nothing happened."""

BASELINE = """"baseline": {"stage": "latest round name", "raised": "total raised, e.g. $40M",
    "investors": ["notable investors"], "source": "URL that states the total"},"""


def _since(c: dict) -> str:
    return (c.get("lastVerified") or (c.get("lastRound") or {}).get("date") or "2026-01-01")[:10]


def _already_known(company: dict, change: dict) -> bool:
    """The round we already hold (same amount and month). Undated or unparsed rounds are never 'known'."""
    lr = company.get("lastRound") or {}
    a, b = verify.parse_amount(lr.get("amount")), verify.parse_amount(change.get("amount"))
    return bool(a and b and a == b and lr.get("date") and change.get("date")
                and lr["date"][:7] == change["date"][:7])


def _older_than_last_round(company: dict, change: dict) -> bool:
    lr = (company.get("lastRound") or {}).get("date")
    return bool(lr and change.get("date") and change["date"][:7] < lr[:7])


def _stage_from_round(name: str | None, current: str | None) -> str | None:
    if not name:
        return current
    for s in STAGES:
        if s.lower() == name.strip().lower():
            return s
    return current


def _usd_m(amount: str | None) -> float | None:
    p = verify.parse_amount(amount)
    if not p:
        return None
    cur, val = p
    rate = {"USD": 1.0, "GBP": 1.27, "EUR": 1.08, "CHF": 1.1, "SEK": 0.095}.get(cur)
    return round(val * rate, 1) if rate else None


_CLOSING = re.compile(r"\b(new|second|final|later|additional) clos|extension|tranche|top-up", re.I)


def _is_later_closing(company: dict, change: dict) -> bool:
    """A further closing of the round already recorded, smaller than it: Tekever's EUR 13M added to a $580M Series D."""
    lr = company.get("lastRound") or {}
    old, new = _usd_m(lr.get("amount")), _usd_m(change.get("amount"))
    if not (old and new and new < old):
        return False
    same = bool(lr.get("round")) and lr["round"].lower() in str(change.get("round") or "").lower()
    return bool(_CLOSING.search(str(change.get("round") or ""))) or same


def research(client, company: dict) -> tuple[dict, list[dict]]:
    pending = company.get("verifiedBy") == "pending"
    lr = company.get("lastRound") or {}
    prompt = PROMPT.format(
        name=company["name"], website=company.get("website") or "unknown",
        description=company.get("description", ""), geo=company.get("geo") or "unknown",
        stage=company.get("stage") or "unknown", raised=company.get("raised") or "unknown",
        last_round=f"{lr.get('round', '')} {lr.get('amount', '')} {lr.get('date', '')}".strip() or "unknown",
        since=_since(company), baseline_block=BASELINE if pending else "",
    )
    text, citations = client.search(prompt, task_type="refresh", system=SYSTEM)
    from shared.claude_client import _extract_json
    try:
        result = _extract_json(text)
    except Exception:
        result = None  # an unreadable answer is not a check
    return result, citations



RECOVER = """A report says this about {name} ({description}):
  {claim}
The page it came from could not be used: {reason}.
Pages already tried (do not return these): {tried}

Find ONE other public page that states this event next to the company's name: the company's own announcement,
or a news report. Do not guess, and do not return a page you have not read.

Return JSON only:
{{"found": true or false,
  "change": {{"kind": "{kind}", "round": "", "amount": "as that page states it", "date": "YYYY-MM", "leads": "",
             "valuation": "", "total_raised": "", "acquirer": "", "type": "", "state": "", "source": "the page's URL"}}}}"""

# Why a check failed, as a code: the two a second source can fix, and the one it cannot.
UNREADABLE = "source could not be read"
NOT_STATED = "does not state this change"


def _claim(change: dict) -> str:
    if change.get("kind") == "exit":
        return f"acquired by {change.get('acquirer') or 'an unnamed buyer'} ({change.get('date') or 'date unknown'})"
    if change.get("kind") == "shutdown":
        return f"shut down ({change.get('date') or 'date unknown'})"
    bits = [change.get("amount") or "an undisclosed amount", change.get("round") or "funding round", change.get("date") or ""]
    lead = f", led by {change['leads']}" if change.get("leads") else ""
    return "raised " + " ".join(b for b in bits if b and b.lower() != "not stated") + lead


def recover(client, company: dict, change: dict, reason: str, fetch=verify.fetch_text,
            attempts: int = 2, tried: list[str] | None = None) -> tuple[dict | None, str, list[str]]:
    """
    A change failed its source check. Look for another page that states it, at most `attempts` times,
    each time told which pages have already failed. The same check decides; nothing is taken on trust.
    Returns (the change with its new source, or None; the last reason; every page tried).
    """
    from shared.claude_client import _extract_json
    tried = list(dict.fromkeys([*(tried or []), *([change["source"]] if change.get("source") else [])]))
    if not (UNREADABLE in reason or NOT_STATED in reason):
        return None, reason, tried          # nothing a second source would fix
    for _ in range(max(0, attempts)):
        prompt = RECOVER.format(name=company["name"], description=company.get("description", ""), claim=_claim(change),
                                reason=reason, tried=", ".join(tried) or "none", kind=change["kind"])
        try:
            text, citations = client.search(prompt, task_type="refresh", system=SYSTEM)
            answer = _extract_json(text)
        except Exception as e:
            reason = f"second-source search failed ({type(e).__name__})"
            continue
        found = (answer or {}).get("change") or {}
        src = (found.get("source") or "").strip()
        if not (answer or {}).get("found") or not src or verify._norm_url(src) in {verify._norm_url(u) for u in tried}:
            reason = "no second source found"
            break                            # no new evidence: another identical attempt would not help
        tried.append(src)
        # The claim stays as it was reported; the new page only supplies the source and fills what was blank.
        blank = lambda v: not v or str(v).strip().lower() in ("not stated", "unknown", "undisclosed")
        candidate = {**change, **{k: v for k, v in found.items() if v and blank(change.get(k))}, "source": src, "kind": change["kind"]}
        ok, why, _ = verify.check(company["name"], candidate, citations, fetch, aliases=company.get("aliases") or [])
        if ok:
            return candidate, why, tried
        reason = why
    return None, reason, tried


_NO_LEAD = re.compile(r"^\s*(not named|none|n/?a|unknown|undisclosed|not disclosed|no lead|unnamed)\b", re.I)


def _named_leads(leads) -> str:
    """The lead investors as a short phrase, or "" when the model returned a non-answer."""
    text = " ".join(str(leads or "").split())
    if not text or _NO_LEAD.match(text):
        return ""
    return re.split(r"(?<=[a-z)])[.;]\s", text)[0].rstrip(".;")

def apply(company: dict, change: dict, today: str) -> dict:
    """Mutate the company with an accepted change; return the edition entry."""
    kind = change["kind"]
    src = change.get("source")
    company.setdefault("sources", [])
    if src and src not in company["sources"]:
        company["sources"].insert(0, src)
    if kind == "round" and _is_later_closing(company, change):
        # More money into a round already on the record: it adds to the note and the sources, and replaces nothing.
        rnd = (company.get("lastRound") or {}).get("round") or "last round"
        headline = f"{company['name']} added {change.get('amount')} to its {rnd} in a later closing"
        company["note"] = f"{(company.get('note') or '').rstrip()} Added {change.get('amount')} in a later closing ({change.get('date') or today}).".strip()
        return {"company": company["name"], "sector": company.get("sector"), "kind": kind,
                "headline": headline, "date": change.get("date") or today, "source": src}
    if kind == "round":
        if str(change.get("round") or "").strip().lower() in ("not stated", "unknown", "undisclosed"):
            change = {**change, "round": ""}
        before_usd = company.get("raisedUsdM") if company.get("raisedBasis") == "total" else None
        company["lastRound"] = {k: change.get(k, "") for k in ("round", "amount", "date", "leads", "valuation")}
        company["lastRound"]["leads"] = _named_leads(change.get("leads"))
        company["lastRound"]["source"] = src
        company["stage"] = _stage_from_round(change.get("round"), company.get("stage"))
        if change.get("total_raised_verified"):
            company["raised"] = change["total_raised"]
            company["raisedUsdM"] = _usd_m(change["total_raised"])
            company["raisedBasis"] = "total"
        elif company.get("raisedBasis") == "latest_round" or not company.get("raised"):
            # we only ever knew the latest round, so the new round replaces it
            company["raised"] = change.get("amount") or company.get("raised")
            company["raisedUsdM"] = _usd_m(change.get("amount")) or company.get("raisedUsdM")
            company["raisedBasis"] = "latest_round"
        elif before_usd and _usd_m(change.get("amount")):
            # a sourced total plus a sourced round: the sum, marked as worked out and not as reported
            total = before_usd + _usd_m(change["amount"])
            company["raised"] = f"${total / 1000:.2f}B" if total >= 1000 else f"${total:.0f}M"
            company["raisedUsdM"] = total
            company["raisedBasis"] = "estimate"
        # otherwise a sourced total stands until a source states the new total
        lead = f", led by {_named_leads(change.get('leads'))}" if _named_leads(change.get("leads")) else ""
        val = f" at {change['valuation']}" if change.get("valuation") else ""
        headline = f"{company['name']} raised {change.get('amount') or 'an undisclosed amount'} ({change.get('round') or 'round'}){val}{lead}"
    elif kind == "exit":
        company["status"] = "exited"
        company["stage"] = "Public" if change.get("type") == "ipo" else "Acquired"
        company["exit"] = {k: change.get(k, "") for k in ("type", "acquirer", "date", "value", "state")}
        company["exit"]["source"] = src
        verb = "listed" if change.get("type") == "ipo" else f"agreed to be acquired by {change.get('acquirer')}"
        headline = f"{company['name']} {verb}"
    elif kind == "shutdown":
        company["status"] = "shut_down"
        headline = f"{company['name']} shut down"
    else:  # baseline
        company["stage"] = change.get("stage") or company.get("stage")
        company["raised"] = change.get("raised")
        company["raisedUsdM"] = _usd_m(change.get("raised"))
        company["raisedBasis"] = "total"
        if change.get("investors"):
            company["investors"] = change["investors"][:8]
        headline = f"{company['name']}: first verified figures ({company['raised']} raised)"
    company["note"] = headline + "."  # former names live in `aliases`, so nothing is lost here
    return {"company": company["name"], "sector": company.get("sector"), "kind": kind,
            "headline": headline, "date": change.get("date") or today, "source": src}


def run_refresh(config: dict | None = None, client=None, dry_run: bool = False,
                limit: int | None = None, fetch=verify.fetch_text, today: date | None = None) -> dict:
    config = config or load_config()
    today = today or datetime.now(timezone.utc).date()
    today_s = today.isoformat()
    rcfg = config.get("refresh", {})
    limit = limit or rcfg.get("max_companies", 60)
    companies = tracker.load()
    sectors = sector_map(config)
    problems = tracker.validate(companies, set(sectors))
    if problems:
        raise SystemExit("Tracker is inconsistent:\n  " + "\n  ".join(problems))

    print("\n" + "=" * 60 + "\n  REFRESH AGENT — keeping the tracker true\n" + "=" * 60)
    min_days = rcfg.get("min_days_between_checks", 3)  # a same-week re-run doesn't pay twice
    queue = [c for c in tracker.refresh_order(companies, today)
             if (d := tracker.days_since(c.get("lastVerified"), today)) is None or d >= min_days][:limit]
    accepted, held, checked = [], [], 0

    if dry_run:
        print(f"  [DRY RUN] would check {len(queue)} companies; no API calls")
    else:
        if client is None:
            from shared.claude_client import get_client
            client = get_client()
        for c in queue:
            checked += 1
            print(f"  Checking {c['name']} (since {_since(c)})...")
            try:
                result, citations = research(client, c)
            except Exception as e:  # network or API trouble: leave the record as it was
                print(f"    [WARN] {e}")
                continue
            if result is None:
                print("    [WARN] unreadable answer; record left as it was")
                continue
            proposals = [dict(ch) for ch in result.get("changes") or [] if ch.get("kind") in ("round", "exit", "shutdown")]
            if result.get("baseline") and c.get("verifiedBy") == "pending":
                proposals.append(dict(result["baseline"], kind="baseline"))
            ok_any = False
            for ch in proposals:
                if ch.get("kind") == "round" and _already_known(c, ch):
                    continue
                if ch.get("kind") == "round" and _older_than_last_round(c, ch):
                    held.append({"date": today_s, "company": c["name"], "change": ch,
                                 "reason": "older than the round already recorded; check by hand"})
                    continue
                ok, reason, url = verify.check(c["name"], ch, citations, fetch, aliases=c.get("aliases") or [])
                if ok and rcfg.get("require_source_match", True):
                    if ch.get("kind") == "round" and ch.get("total_raised"):
                        ch["total_raised_verified"] = verify.check(
                            c["name"], {"kind": "baseline", "raised": ch["total_raised"], "source": ch.get("source")},
                            citations, fetch, aliases=c.get("aliases") or [])[0]
                    accepted.append(apply(c, ch, today_s))
                    ok_any = True
                    print(f"    ✓ {ch['kind']}: {reason}")
                else:
                    fixed, reason2, tried = (recover(client, c, ch, reason, fetch, attempts=rcfg.get("second_source_attempts", 2))
                                             if rcfg.get("require_source_match", True) else (None, reason, []))
                    if fixed and not (fixed["kind"] == "round" and (_already_known(c, fixed) or _older_than_last_round(c, fixed))):
                        accepted.append(apply(c, fixed, today_s))
                        ok_any = True
                        print(f"    ✓ {fixed['kind']}: {reason2} (second source)")
                        continue
                    held.append({"date": today_s, "company": c["name"], "change": ch, "reason": reason,
                                 "tried": tried, "status": "exhausted" if len(tried) > 1 else "held"})
                    print(f"    ✗ held: {ch['kind']} — {reason}")
            c["lastVerified"] = today_s
            if ok_any or c.get("verifiedBy") != "pending":
                c["verifiedBy"] = "weekly-run"
            if not ok_any and result.get("summary", "").lower().startswith("no change"):
                c["confidence"] = c.get("confidence") or "medium"

    if not dry_run:
        tracker.save(companies)
        prior = json.loads(REVIEW_PATH.read_text()) if REVIEW_PATH.exists() else []
        REVIEW_PATH.write_text(json.dumps((held + prior)[:200], indent=2, ensure_ascii=False) + "\n")

    result = {"date": today_s, "kind": "weekly", "checked": checked, "applied": accepted, "held": len(held)}
    if not dry_run:
        (tracker.DATA / "last_run.json").write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n")
    print(f"\n  REFRESH COMPLETE — {checked} checked | {len(accepted)} applied | {len(held)} held for review\n")
    return result


def run_recheck(config: dict | None = None, client=None, fetch=verify.fetch_text, today: date | None = None) -> dict:
    """
    Go back over what is held for review and look for a second source for each. What now passes the
    check is applied and added to the current edition's record; the rest stays held, marked with what was tried.
    """
    config = config or load_config()
    today_s = (today or datetime.now(timezone.utc).date()).isoformat()
    attempts = config.get("refresh", {}).get("second_source_attempts", 2)
    companies = tracker.load()
    by_name = {c["name"].lower(): c for c in companies}
    held = json.loads(REVIEW_PATH.read_text()) if REVIEW_PATH.exists() else []
    if client is None and held:
        from shared.claude_client import get_client
        client = get_client()
    applied, still = [], []
    print(f"\n  RECHECK — {len(held)} held for review")
    for item in held:
        c, ch = by_name.get(item["company"].lower()), dict(item["change"])
        if not c or c.get("status") in ("exited", "shut_down"):
            still.append(item)
            continue
        fixed, reason, tried = recover(client, c, ch, item.get("reason", ""), fetch, attempts=attempts, tried=item.get("tried"))
        if fixed and fixed["kind"] == "round" and _already_known(c, fixed):
            print(f"    = {c['name']}: already on the record")      # the tracker caught up by another route
            continue
        if fixed and not (fixed["kind"] == "round" and _older_than_last_round(c, fixed)):
            applied.append(apply(c, fixed, today_s))
            c["lastVerified"] = today_s
            print(f"    ✓ {c['name']}: {reason} (second source)")
        else:
            still.append({**item, "reason": reason if not fixed else "older than the round already recorded; check by hand",
                          "tried": tried, "status": "exhausted", "rechecked": today_s})
            print(f"    ✗ {c['name']}: still held — {reason}")
    if applied:
        tracker.save(companies)
        run_path = tracker.DATA / "last_run.json"
        run = json.loads(run_path.read_text()) if run_path.exists() else {"date": today_s, "kind": "manual", "checked": 0, "applied": []}
        if isinstance(run.get("applied"), list):
            run["applied"] = run["applied"] + applied
        run["held"] = len(still)
        run_path.write_text(json.dumps(run, indent=2, ensure_ascii=False) + "\n")
    REVIEW_PATH.write_text(json.dumps(still, indent=2, ensure_ascii=False) + "\n")
    print(f"  RECHECK COMPLETE — {len(applied)} applied | {len(still)} still held\n")
    return {"applied": applied, "held": len(still)}
