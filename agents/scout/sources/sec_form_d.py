"""
SEC Form D source.

A US company that sells shares privately files a Form D with the SEC, usually
within 15 days of the first sale and often before any press. The filing gives
the issuer, where it is based, its industry group and how much has been sold.

Two uses:
  - scan_form_d(): recent filings whose issuer name carries a thesis term
    ("robotics", "defense", "audio"...) become leads for the scout.
  - tracked_filings(): a recent filing by a company already on the map becomes
    a signal for a person to read. A Form D never names the round or its
    investors, so it is held for review and never applied on its own.

No key needed. The SEC asks automated clients to identify themselves and to
stay under 10 requests a second.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta

from shared.models import RawCandidate

# The SEC's fair-access rule: declare who you are, as "Name contact@address". Set SEC_CONTACT
# (or sources.sec_form_d.contact in thesis.yaml) to your own; requests without one are refused.
DEFAULT_CONTACT = "Thesis-Agent lachlan-sear@users.noreply.github.com"
_state = {"contact": os.environ.get("SEC_CONTACT") or DEFAULT_CONTACT, "refused": 0}
SEARCH = "https://efts.sec.gov/LATEST/search-index"
ARCHIVE = "https://www.sec.gov/Archives/edgar/data"

DEFAULT_TERMS = ["AI", "robotics", "autonomy", "defense", "aerospace", "legal", "health", "audio", "music", "video", "security"]
FUND = re.compile(r"\b(fund|funds|l\.?p\.?|lp|partners|capital|holdings?|spv|trust|reit|opportunit(y|ies)|ventures?|"
                  r"investors?|real estate|realty|properties|apartments|a series of|feeder|co-?invest)\b", re.I)
SUFFIX = re.compile(r"[,.]?\s+(inc|incorporated|corp|corporation|co|company|llc|l\.l\.c|ltd|limited|plc|pbc|gmbh|s\.a|ag)\.?$", re.I)


def _get(url: str, timeout: int = 15) -> bytes | None:
    if _state["refused"] >= 2:
        return None  # refused twice running: stop asking for the rest of this run
    req = urllib.request.Request(url, headers={"User-Agent": _state["contact"], "Accept-Encoding": "identity",
                                               "Accept": "application/json, text/xml, */*"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            _state["refused"] = 0
            return resp.read()
    except Exception as e:
        _state["refused"] += 1
        print(f"  [WARN] SEC request failed ({url[:70]}): {e}")
        if _state["refused"] == 2:
            print("  [WARN] The SEC is refusing this client; skipping Form D for the rest of the run.")
        return None
    finally:
        time.sleep(0.15)


def clean_name(entity: str) -> str:
    """'Acme Robotics, Inc.  (CIK 0001234567)' -> 'Acme Robotics'."""
    name = re.sub(r"\s*\(CIK[^)]*\)\s*$", "", entity or "").strip()
    for _ in range(2):
        name = SUFFIX.sub("", name).strip(" ,.")
    return name.title() if name.isupper() else name


def norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", clean_name(name).lower())


def search(term: str, start: str, end: str, size: int = 40) -> list[dict]:
    """Form D filings between two dates whose text contains the term. Newest first."""
    params = {"q": f'"{term}"', "forms": "D", "dateRange": "custom", "startdt": start, "enddt": end}
    raw = _get(f"{SEARCH}?{urllib.parse.urlencode(params)}")
    if not raw:
        return []
    try:
        hits = json.loads(raw).get("hits", {}).get("hits", [])
    except Exception as e:
        print(f"  [WARN] SEC search answer unreadable: {e}")
        return []
    out = []
    for h in hits[:size]:
        src = h.get("_source", {})
        names = src.get("display_names") or []
        ciks = src.get("ciks") or []
        adsh = src.get("adsh") or (h.get("_id", "").split(":")[0])
        if not names or not ciks or not adsh or (src.get("form") or src.get("root_form") or "D").upper() not in ("D", "D/A"):
            continue
        out.append({"entity": names[0], "cik": str(int(ciks[0])), "adsh": adsh,
                    "filed": src.get("file_date", ""), "where": (src.get("biz_locations") or [""])[0]})
    return out


def _text(root: ET.Element, tag: str) -> str:
    for el in root.iter():
        if el.tag.split("}")[-1] == tag and (el.text or "").strip():
            return el.text.strip()
    return ""


def parse_form_d(xml: bytes) -> dict:
    """The few fields worth having from a Form D's primary document."""
    root = ET.fromstring(xml)
    def money(tag):
        v = _text(root, tag)
        return float(v) if re.fullmatch(r"\d+(\.\d+)?", v or "") else None
    first_sale = ""
    for el in root.iter():
        if el.tag.split("}")[-1] == "dateOfFirstSale":
            first_sale = _text(el, "value")
    return {"entity": _text(root, "entityName"), "group": _text(root, "industryGroupType"),
            "city": _text(root, "city"), "state": _text(root, "stateOrCountry"),
            "offering": money("totalOfferingAmount"), "sold": money("totalAmountSold"), "first_sale": first_sale}


def filing_url(cik: str, adsh: str) -> str:
    return f"{ARCHIVE}/{cik}/{adsh.replace('-', '')}/"


def fetch_filing(cik: str, adsh: str) -> dict | None:
    raw = _get(filing_url(cik, adsh) + "primary_doc.xml")
    if not raw:
        return None
    try:
        return parse_form_d(raw)
    except Exception as e:
        print(f"  [WARN] Form D unreadable ({adsh}): {e}")
        return None


def usd(v: float | None) -> str:
    if not v:
        return "an undisclosed amount"
    return f"${v / 1e9:.1f}B" if v >= 1e9 else f"${v / 1e6:.1f}M" if v >= 1e6 else f"${v / 1e3:.0f}K"


def is_operating_company(entity: str, detail: dict | None) -> bool:
    if FUND.search(entity or ""):
        return False
    return "pooled investment fund" not in ((detail or {}).get("group") or "").lower()


def scan_form_d(terms: list[str] | None = None, days_back: int = 14, min_sold: float = 2e6,
                max_candidates: int = 40, max_fetch: int = 60, today: datetime | None = None,
                contact: str | None = None) -> list[RawCandidate]:
    """Recent Form D filings by operating companies whose name carries a thesis term."""
    if contact:
        _state["contact"] = contact
    today = today or datetime.utcnow()
    start, end = (today - timedelta(days=days_back)).strftime("%Y-%m-%d"), today.strftime("%Y-%m-%d")
    seen, hits = set(), []
    for term in terms or DEFAULT_TERMS:
        for h in search(term, start, end):
            # The search reads the whole filing; keep it only when the term is in the issuer's own name.
            if h["adsh"] in seen or not re.search(rf"\b{re.escape(term)}\b", h["entity"], re.I):
                continue
            seen.add(h["adsh"])
            if is_operating_company(h["entity"], None):
                hits.append(h)
    out, fetched = [], 0
    for h in hits:
        if fetched >= max_fetch or len(out) >= max_candidates:
            break
        fetched += 1
        d = fetch_filing(h["cik"], h["adsh"])
        if not d or not is_operating_company(h["entity"], d) or (d.get("sold") or 0) < min_sold:
            continue
        place = ", ".join(p for p in (d.get("city", "").title(), d.get("state", "")) if p) or h.get("where", "")
        out.append(RawCandidate(
            name=clean_name(h["entity"]), url=None, source="sec_form_d", source_url=filing_url(h["cik"], h["adsh"]),
            description=(f"Filed a Form D with the SEC on {h['filed']}: {usd(d.get('sold'))} sold of "
                         f"{usd(d.get('offering')) if d.get('offering') else 'an open-ended'} offering. "
                         f"Based in {place or 'the US'}. Industry group: {d.get('group') or 'not stated'}."),
            raw_context="A Form D records a private share sale. It names no investors and no round."))
    out.sort(key=lambda c: c.description)
    return out


def tracked_filings(companies: list[dict], days_back: int = 60, today: datetime | None = None) -> list[dict]:
    """Recent Form D filings by companies already on the map, as signals held for a person."""
    today = today or datetime.utcnow()
    start, end = (today - timedelta(days=days_back)).strftime("%Y-%m-%d"), today.strftime("%Y-%m-%d")
    signals = []
    for c in companies:
        if c.get("status") == "exited" or not str(c.get("geo") or "").strip().endswith("US"):
            continue
        names = {norm(n) for n in [c["name"], c.get("legalName") or "", *(c.get("aliases") or [])] if n and len(norm(n)) >= 4}
        for h in search(c.get("legalName") or c["name"], start, end, size=10):
            if norm(h["entity"]) not in names:
                continue
            d = fetch_filing(h["cik"], h["adsh"]) or {}
            if not is_operating_company(h["entity"], d):
                continue
            signals.append({
                "date": end, "company": c["name"],
                "change": {"kind": "round", "round": "Not stated (SEC Form D)", "amount": usd(d.get("sold")) if d.get("sold") else "",
                           "date": (d.get("first_sale") or h["filed"])[:7], "leads": "", "valuation": "", "total_raised": "",
                           "source": filing_url(h["cik"], h["adsh"])},
                "reason": "an SEC Form D filing: the amount sold is on record, the round's name and investors are not",
            })
            break
    return signals
