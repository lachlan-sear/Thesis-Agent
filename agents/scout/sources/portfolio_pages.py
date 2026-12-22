"""
Investor portfolio pages.

A fund's own portfolio page often lists a new company weeks before the round
is announced. Each run reads the pages named in thesis.yaml
(sources.investor_tracking.portfolio_pages), keeps the outbound links it
finds, and compares them with the last run's. A link that was not there
before is a lead.

The first time a page is read it only sets the baseline. A page that builds
its list in the browser gives no links to plain HTTP; that is logged so the
page can be dropped from the list. No key, no model calls.
"""

from __future__ import annotations

import html
import json
import re
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

from shared.models import RawCandidate

STATE = Path(__file__).resolve().parents[3] / "data" / "portfolios.json"
UA = "Mozilla/5.0 (compatible; thesis-agent/1.0; +https://github.com/lachlan-sear/Thesis-Agent)"
ANCHOR = re.compile(r"<a\b[^>]*?href=[\"'](https?://[^\"'#\s>]+)[\"'][^>]*>(.*?)</a>", re.I | re.S)
NOT_A_COMPANY = {
    "linkedin.com", "twitter.com", "x.com", "facebook.com", "instagram.com", "youtube.com", "youtu.be", "tiktok.com",
    "medium.com", "substack.com", "github.com", "google.com", "apple.com", "spotify.com", "notion.so", "notion.site",
    "greenhouse.io", "lever.co", "ashbyhq.com", "workable.com", "typeform.com", "hubspot.com", "mailchimp.com",
    "bloomberg.com", "techcrunch.com", "sifted.eu", "ft.com", "forbes.com", "wsj.com", "nytimes.com", "reuters.com",
    "crunchbase.com", "pitchbook.com", "wikipedia.org", "cookiebot.com", "onetrust.com", "webflow.com", "wordpress.org",
    "vimeo.com", "calendly.com", "eventbrite.com", "threads.net", "bsky.app", "whatsapp.com", "t.me", "goo.gl", "bit.ly",
}
GENERIC = re.compile(r"^(visit( the)? (web)?site|website|learn more|read more|view|open|link|more|here|site|go|www)$", re.I)
TWO_PART = (".co.uk", ".com.au", ".co.jp", ".co.in", ".com.br", ".co.nz", ".org.uk", ".ac.uk")


def site(url: str) -> str:
    """The registrable part of a URL's host: 'https://www.foo.co.uk/x' -> 'foo.co.uk'."""
    host = (urllib.parse.urlparse(url).hostname or "").lower().removeprefix("www.")
    parts = host.split(".")
    keep = 3 if host.endswith(TWO_PART) else 2
    return ".".join(parts[-keep:]) if len(parts) >= keep else host


def outbound(page_url: str, markup: str) -> dict[str, str]:
    """site -> display name, for every link on the page that leaves the fund's own site."""
    own, found = site(page_url), {}
    for href, inner in ANCHOR.findall(markup):
        s = site(href)
        if not s or s == own or s in NOT_A_COMPANY or "." not in s:
            continue
        text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", inner))).strip()
        label = s.split(".")[0]
        name = text if 2 <= len(text) <= 40 and not GENERIC.match(text) and "http" not in text else label.capitalize()
        found.setdefault(s, name)
    return found


def _fetch(url: str) -> str | None:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.read(3_000_000).decode("utf-8", "replace")
    except Exception as e:
        print(f"  [WARN] {url}: {e}")
        return None


def scan_portfolios(pages: list[dict], state_path: Path = STATE, today: str | None = None, fetch=_fetch,
                    max_new_per_page: int = 12) -> list[RawCandidate]:
    today = today or datetime.utcnow().strftime("%Y-%m-%d")
    try:
        state = json.loads(state_path.read_text())
    except Exception:
        state = {}
    leads: list[RawCandidate] = []
    for page in pages or []:
        url, investor = page["url"], page.get("name") or site(page["url"])
        markup = fetch(url)
        if markup is None:
            continue
        now = outbound(url, markup)
        if len(now) < 5:
            print(f"  [{investor}] {len(now)} outbound links: the page builds its list in the browser, or has moved")
            continue
        before = state.get(url)
        if before is None:
            print(f"  [{investor}] baseline set: {len(now)} companies")
        else:
            new = [s for s in now if s not in before["sites"]]
            # A redesign shows up as dozens of "new" links at once: treat it as a new baseline, not as news.
            if len(new) > max_new_per_page:
                print(f"  [{investor}] {len(new)} new links at once: taken as a redesign, baseline reset")
            else:
                print(f"  [{investor}] {len(now)} companies, {len(new)} new")
                for s in new:
                    leads.append(RawCandidate(
                        name=now[s], url=f"https://{s}", source="portfolio", source_url=url,
                        description=f"New on {investor}'s portfolio page: not listed at the last check on {before['checked']}.",
                        raw_context=f"{investor} lists it as a portfolio company. No round has necessarily been announced."))
        state[url] = {"investor": investor, "checked": today, "sites": sorted(now)}
    state_path.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n")
    return leads
