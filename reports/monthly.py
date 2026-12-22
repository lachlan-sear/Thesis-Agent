"""
The monthly edition: a PDF of the map as it stood at the end of a month.

    python -m reports.monthly 2026-12          # writes data/reports/2026-12.pdf and updates index.json
    python -m reports.monthly --due            # prints the month that needs (re)building, or nothing
    python -m reports.monthly 2026-10 --as-of 96f2078   # backfill: the tracker as it stood at that commit

Reads only what the weekly run has already published (data/observatory.json,
data/review.json), so it makes no model calls and adds no facts of its own.
Every sentence is arithmetic on the tracker. The weekly workflow builds last
month's edition on the first run of a new month, before the refresh, so the
edition shows the map as the month closed. Needs Playwright's Chromium for the
PDF step (pip install playwright && python -m playwright install chromium).
"""

from __future__ import annotations

import argparse
import base64
import calendar
import html
import json
import math
import statistics
import subprocess
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
FONTS = Path(__file__).resolve().parent / "fonts"
REPORTS = DATA / "reports"
INDEX = REPORTS / "index.json"
SITE = "observatory.lachlansear.com"

MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August",
          "September", "October", "November", "December"]
INK, INK2, MUTED, LINE, PAPER, TEAL, BRASS = "#0F1B2D", "#37445A", "#5F6B7E", "#C9D0DB", "#EEF1F5", "#17796F", "#85570A"
EUROPE = ("UK", "DE", "France", "Portugal", "Austria", "Spain", "Italy", "Netherlands", "Sweden",
          "Norway", "Denmark", "Finland", "Ireland", "Switzerland", "Belgium", "Poland", "Estonia")
NUM = ["no", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"]


def esc(s) -> str:
    return html.escape(str(s or ""), quote=True)


def word(n: int) -> str:
    return NUM[n] if 0 <= n < len(NUM) else str(n)


def count(n: int, one: str, many: str) -> str:
    return f"{word(n)} {one if n == 1 else many}"


def usd(m: float) -> str:
    if m >= 1000:
        return f"${m / 1000:.0f}B" if m >= 10000 else f"${m / 1000:.1f}B"
    if m >= 10:
        return f"${m:.0f}M"
    return f"${m:.1f}M"


def month_name(key: str, short: bool = False) -> str:
    y, m = key.split("-")[:2]
    name = MONTHS[int(m) - 1]
    return f"{name[:3] if short else name} {y}"


def long_date(iso: str) -> str:
    y, m, d = (int(x) for x in iso[:10].split("-"))
    return f"{d} {MONTHS[m - 1]} {y}"


def domain(url: str | None) -> str:
    try:
        return urlparse(url or "").hostname.replace("www.", "")
    except Exception:
        return ""


def raised_label(c: dict) -> str:
    if not c.get("raised"):
        return "Not disclosed"
    return ("≥" if c.get("raisedBasis") == "latest_round" else "") + c["raised"]


def round_label(c: dict) -> str:
    r = c.get("lastRound") or {}
    if not r.get("amount") and not r.get("round"):
        return "No round on record"
    when = month_name(r["date"], short=True) if r.get("date") and "-" in r["date"] else (r.get("date") or "")
    return " · ".join(x for x in (r.get("amount") or r.get("round"), when) if x)


# ---------- charts (static SVG: position and a label carry identity, colour only repeats it) ----------

def log_x(v: float, x0: float, x1: float, lo: float = 1.0, hi: float = 3000.0) -> float:
    v = min(max(v, lo), hi)
    return x0 + (math.log10(v) - math.log10(lo)) / (math.log10(hi) - math.log10(lo)) * (x1 - x0)


def orrery(sectors: list, live: list, exits: list, w: int = 640, h: int = 400) -> str:
    cx, cy = w / 2, h / 2 + 6
    out = [f'<svg viewBox="0 0 {w} {h}" role="img" aria-label="The map: five orbits around the thesis">']
    n = len(sectors)
    rx0, rx1 = 96, 250
    ring_rx, ring_ry = 300, 172
    out.append(f'<ellipse cx="{cx}" cy="{cy}" rx="{ring_rx}" ry="{ring_ry}" fill="none" stroke="{BRASS}" stroke-width="1" stroke-dasharray="1.5 5"/>')
    for i in range(n):
        rx = rx0 + (rx1 - rx0) * i / max(1, n - 1)
        out.append(f'<ellipse cx="{cx}" cy="{cy}" rx="{rx:.1f}" ry="{rx * 0.56:.1f}" fill="none" stroke="{LINE}" stroke-width="1"/>')
    out.append(f'<circle cx="{cx}" cy="{cy}" r="13" fill="{PAPER}" stroke="{LINE}"/><circle cx="{cx}" cy="{cy}" r="5" fill="{INK}"/>')
    for i, s in enumerate(sectors):
        rx = rx0 + (rx1 - rx0) * i / max(1, n - 1)
        a = -math.pi / 2 + i * (math.pi * 2 * 0.618) + 0.6
        px, py = cx + rx * math.cos(a), cy + rx * 0.56 * math.sin(a)
        moons = sorted((c for c in live if c["sector"] == s["id"]), key=lambda c: -(c.get("raisedUsdM") or 0))
        halo = 26 + len(moons) * 1.6
        out.append(f'<circle cx="{px:.1f}" cy="{py:.1f}" r="{halo:.1f}" fill="{s["color"]}" opacity="0.10"/>')
        for j, c in enumerate(moons):
            ma = j / max(1, len(moons)) * math.pi * 2 - math.pi / 2
            mr = halo - 7
            v = c.get("raisedUsdM") or 0
            r = 2.2 + (math.log10(max(v, 1)) / math.log10(2000)) * 4.6 if v else 2.4
            mx, my = px + mr * math.cos(ma), py + mr * 0.8 * math.sin(ma)
            fill = s["color"] if v else PAPER
            out.append(f'<circle cx="{mx:.1f}" cy="{my:.1f}" r="{r:.1f}" fill="{fill}" stroke="{PAPER if v else s["color"]}" stroke-width="{1 if v else 1.2}"/>')
        out.append(f'<circle cx="{px:.1f}" cy="{py:.1f}" r="6.5" fill="{s["color"]}" stroke="{PAPER}" stroke-width="2"/>')
        out.append(f'<text x="{px:.1f}" y="{py - halo - 7:.1f}" text-anchor="middle" class="svg-label">{esc(s["short"])} <tspan class="svg-num">{len(moons)}</tspan></text>')
    for i, c in enumerate(exits):
        a = (i / max(1, len(exits))) * math.pi * 2 + 2.2
        ex, ey = cx + ring_rx * math.cos(a), cy + ring_ry * math.sin(a)
        right = ex > cx
        out.append(f'<circle cx="{ex:.1f}" cy="{ey:.1f}" r="4" fill="{BRASS}" stroke="{PAPER}" stroke-width="1.5"/>')
        label = f'{c["name"]} → {(c.get("exit") or {}).get("acquirer", "")}'
        out.append(f'<text x="{ex + (9 if right else -9):.1f}" y="{ey + 4:.1f}" text-anchor="{"start" if right else "end"}" class="svg-small">{esc(label)}</text>')
    out.append("</svg>")
    return "".join(out)


def week_bars(editions: list, w: int = 660, h: int = 104) -> str:
    """Changes recorded at each weekly check. One series, so no legend; every bar carries its count."""
    eds = sorted(editions, key=lambda e: e["date"])
    top = max(1, max(e["applied"] for e in eds))
    x0, x1, base, ymax = 8, w - 8, h - 34, 22
    step = (x1 - x0) / len(eds)
    bw = min(34, step * 0.56)
    out = [f'<svg viewBox="0 0 {w} {h}" role="img" aria-label="Changes recorded at each weekly check">']
    out.append(f'<line x1="{x0}" y1="{base}" x2="{x1}" y2="{base}" stroke="{LINE}"/>')
    seen_month = None
    for i, e in enumerate(eds):
        x = x0 + step * (i + 0.5)
        hgt = (base - ymax) * e["applied"] / top
        if e["applied"]:
            out.append(f'<path d="M{x - bw / 2:.1f},{base} v{-(hgt - 4):.1f} q0,-4 4,-4 h{bw - 8:.1f} q4,0 4,4 v{hgt - 4:.1f} z" fill="{INK}"/>')
            out.append(f'<text x="{x:.1f}" y="{base - hgt - 6:.1f}" text-anchor="middle" class="svg-val">{e["applied"]}</text>')
        else:
            out.append(f'<circle cx="{x:.1f}" cy="{base}" r="2.5" fill="{PAPER}" stroke="{MUTED}" stroke-width="1.2"/>')
        d = int(e["date"][8:10])
        mk = e["date"][:7]
        out.append(f'<text x="{x:.1f}" y="{base + 15}" text-anchor="middle" class="svg-tick">{d}</text>')
        if mk != seen_month:
            out.append(f'<text x="{x - bw / 2:.1f}" y="{base + 30}" class="svg-small">{MONTHS[int(mk[5:7]) - 1]}</text>')
            seen_month = mk
    out.append("</svg>")
    return "".join(out)


def strip(sectors: list, live: list, exits: list, w: int = 660, row: int = 46) -> str:
    """One row per orbit, each company a dot by capital raised on a log scale."""
    x0, x1, top = 96, w - 16, 14
    if len(sectors) > 6:  # keep the capital page to one sheet as orbits are added
        row = max(34, round(row * 6 / len(sectors)) - 2)
    h = top + row * len(sectors) + 30
    out = [f'<svg viewBox="0 0 {w} {h}" role="img" aria-label="Capital raised by company, one row per orbit, log scale">']
    for v, lab in ((1, "$1M"), (10, "$10M"), (100, "$100M"), (1000, "$1B")):
        x = log_x(v, x0, x1)
        out.append(f'<line x1="{x:.1f}" y1="{top}" x2="{x:.1f}" y2="{h - 26}" stroke="{LINE}" stroke-width="0.8"/>')
        out.append(f'<text x="{x:.1f}" y="{h - 10}" text-anchor="middle" class="svg-tick">{lab}</text>')
    for i, s in enumerate(sectors):
        y = top + row * (i + 0.5)
        cos = [c for c in live + exits if c["sector"] == s["id"]]
        out.append(f'<line x1="{x0}" y1="{y}" x2="{x1}" y2="{y}" stroke="{LINE}" stroke-width="0.8"/>')
        out.append(f'<text x="0" y="{y + 4}" class="svg-label">{esc(s["short"])}</text>')
        have = sorted((c for c in cos if c.get("raisedUsdM")), key=lambda c: c["raisedUsdM"])
        ends = {have[0]["name"], have[-1]["name"]} if have else set()
        for c in have:
            x = log_x(c["raisedUsdM"], x0, x1)
            exited = c.get("status") == "exited"
            out.append(f'<circle cx="{x:.1f}" cy="{y}" r="4.5" fill="{BRASS if exited else s["color"]}" stroke="{PAPER}" stroke-width="1.6"/>')
            if c["name"] in ends:
                anchor = "end" if x > x1 - 60 else "start" if x < x0 + 30 else "middle"
                out.append(f'<text x="{x + (5 if anchor == "end" else 0):.1f}" y="{y - 10}" text-anchor="{anchor}" class="svg-small">{esc(c["name"])}</text>')
    out.append("</svg>")
    return "".join(out)


def hbars(rows: list[tuple[str, float, str, str]], w: int = 320, row: int = 26, label_w: int = 112) -> str:
    """Horizontal bars from zero: (label, value, value label, colour)."""
    if len(rows) > 6:
        row = max(20, round(row * 6 / len(rows)))
    h = row * len(rows) + 4
    top = max(v for _, v, _, _ in rows) or 1
    x0, x1 = label_w, w - 64
    out = [f'<svg viewBox="0 0 {w} {h}" role="img">']
    for i, (lab, v, vl, col) in enumerate(rows):
        y = i * row + 5
        bw = max(2, (x1 - x0) * v / top)
        out.append(f'<text x="0" y="{y + 12}" class="svg-label">{esc(lab)}</text>')
        out.append(f'<path d="M{x0},{y} h{bw - 3:.1f} q3,0 3,3 v10 q0,3 -3,3 h{-(bw - 3):.1f} z" fill="{col}"/>')
        out.append(f'<text x="{x0 + bw + 7:.1f}" y="{y + 12}" class="svg-val">{esc(vl)}</text>')
    out.append("</svg>")
    return "".join(out)


def deal_timeline(buyers: list, year: str, colour: dict, w: int = 660, row: int = 56) -> str:
    """One row per acquirer across the year; a filled dot is a deal in its own market, a hollow one is adjacent."""
    x0, x1, top = 86, w - 20, 18
    h = top + row * len(buyers) + 26
    out = [f'<svg viewBox="0 0 {w} {h}" role="img" aria-label="Acquisitions in {year} by month">']
    for m in range(12):
        x = x0 + (x1 - x0) * m / 11
        out.append(f'<line x1="{x:.1f}" y1="{top}" x2="{x:.1f}" y2="{h - 22}" stroke="{LINE}" stroke-width="0.6"/>')
        out.append(f'<text x="{x:.1f}" y="{h - 7}" text-anchor="middle" class="svg-tick">{MONTHS[m][:3]}</text>')
    for i, c in enumerate(buyers):
        y = top + row * (i + 0.5)
        col = colour.get(c["sector"], INK2)
        out.append(f'<line x1="{x0}" y1="{y}" x2="{x1}" y2="{y}" stroke="{LINE}"/>')
        out.append(f'<text x="0" y="{y + 4}" class="svg-label">{esc(c["name"])}</text>')
        deals = sorted((a for a in c["acquisitions"] if a["date"].startswith(year)), key=lambda a: a["date"])
        for k, a in enumerate(deals):
            x = x0 + (x1 - x0) * (int(a["date"][5:7]) - 1) / 11
            fill = col if a.get("core") else PAPER
            out.append(f'<circle cx="{x:.1f}" cy="{y}" r="6" fill="{fill}" stroke="{col}" stroke-width="2"/>')
            up = k % 2 == 0
            out.append(f'<text x="{x:.1f}" y="{y - 13 if up else y + 22}" text-anchor="middle" class="svg-label">{esc(a["target"])}</text>')
    out.append("</svg>")
    return "".join(out)


def track(c: dict, colour: str, w: int = 150) -> str:
    """A company's place on the same log scale, drawn inside its table row."""
    out = [f'<svg viewBox="0 0 {w} 16" class="track" aria-hidden="true">']
    for v in (1, 10, 100, 1000):
        x = log_x(v, 4, w - 4)
        out.append(f'<line x1="{x:.1f}" y1="3" x2="{x:.1f}" y2="13" stroke="{LINE}" stroke-width="0.8"/>')
    out.append(f'<line x1="4" y1="8" x2="{w - 4}" y2="8" stroke="{LINE}" stroke-width="0.8"/>')
    if c.get("raisedUsdM"):
        x = log_x(c["raisedUsdM"], 4, w - 4)
        out.append(f'<circle cx="{x:.1f}" cy="8" r="4.5" fill="{BRASS if c.get("status") == "exited" else colour}" stroke="{PAPER}" stroke-width="1.5"/>')
    out.append("</svg>")
    return "".join(out)


# ---------- pages ----------

def font_face() -> str:
    def b64(name):
        return base64.b64encode((FONTS / name).read_bytes()).decode()
    faces = [
        ("Newsreader", "normal", "200 800", "newsreader-latin-opsz-normal.woff2"),
        ("Newsreader", "italic", "200 800", "newsreader-latin-opsz-italic.woff2"),
        ("Onest", "normal", "100 900", "onest-latin-wght-normal.woff2"),
        ("Onest", "normal", "100 900", "onest-latin-ext-wght-normal.woff2"),
    ]
    return "".join(
        f'@font-face{{font-family:"{fam}";font-style:{style};font-weight:{wght};'
        f'src:url(data:font/woff2;base64,{b64(f)}) format("woff2");}}' for fam, style, wght, f in faces)


CSS = """
@page { size: A4; margin: 0; }
* { box-sizing: border-box; }
html, body { margin: 0; background: %(paper)s; color: %(ink)s; font: 400 9.6pt/1.5 "Onest", system-ui, sans-serif; -webkit-print-color-adjust: exact; print-color-adjust: exact; }
.page { width: 210mm; height: 297mm; padding: 17mm 18mm 15mm; position: relative; page-break-after: always; overflow: hidden; display: flex; flex-direction: column; }
.page:last-child { page-break-after: auto; }
.run { display: flex; justify-content: space-between; font-size: 8pt; color: %(muted)s; letter-spacing: 0.02em; padding-bottom: 5mm; }
.run b { font: 500 10.5pt "Newsreader", serif; color: %(ink)s; letter-spacing: -0.01em; }
.foot { margin-top: auto; padding-top: 4mm; border-top: 0.6pt solid %(line)s; display: flex; justify-content: space-between; font-size: 7.4pt; color: %(muted)s; }
h1 { font: 400 54pt/0.98 "Newsreader", serif; letter-spacing: -0.02em; margin: 0; }
h2 { font: 400 26pt/1.05 "Newsreader", serif; letter-spacing: -0.015em; margin: 0 0 3mm; }
h3 { font: 400 14pt/1.2 "Newsreader", serif; margin: 7mm 0 2mm; }
p { margin: 0 0 2.5mm; }
a { color: inherit; text-decoration: underline; text-decoration-color: %(line)s; text-underline-offset: 2pt; }
.eyebrow { font-size: 8pt; letter-spacing: 0.14em; text-transform: uppercase; color: %(ink2)s; margin: 0 0 4mm; }
.lede { font: 400 14pt/1.42 "Newsreader", serif; max-width: 150mm; margin: 0 0 4mm; }
.sub { color: %(ink2)s; max-width: 150mm; }
.fine { font-size: 8pt; color: %(muted)s; }
.cover h1 { margin-top: 8mm; }
.cover .lede { margin-top: 7mm; max-width: 128mm; }
.cover .plate { margin: 3mm -4mm 0; flex: 1; display: flex; align-items: center; }
.cover .plate svg { width: 100%%; }
.tiles { display: grid; grid-template-columns: repeat(4, 1fr); border-top: 0.8pt solid %(ink)s; }
.tile { padding: 3.5mm 4mm 3mm 0; border-bottom: 0.6pt solid %(line)s; }
.tile + .tile { padding-left: 4mm; border-left: 0.6pt solid %(line)s; }
.tile b { display: block; font: 400 24pt/1.05 "Newsreader", serif; letter-spacing: -0.01em; }
.tile span { font-size: 8.2pt; color: %(ink2)s; }
.cols { display: grid; grid-template-columns: 1fr 1fr; gap: 10mm; }
table { width: 100%%; border-collapse: collapse; }
th, td { text-align: left; vertical-align: top; padding: 2.1mm 3mm 2.1mm 0; border-top: 0.6pt solid %(line)s; font-size: 8.6pt; }
th { font-weight: 500; font-size: 7.4pt; letter-spacing: 0.08em; text-transform: uppercase; color: %(ink2)s; border-top: 0.8pt solid %(ink)s; }
tr:last-child td { border-bottom: 0.6pt solid %(line)s; }
td b { font: 500 10.4pt/1.25 "Newsreader", serif; display: block; }
td small { font-size: 7.8pt; color: %(muted)s; display: block; line-height: 1.35; }
.kind { font-weight: 500; white-space: nowrap; }
.dot { display: inline-block; width: 6.5pt; height: 6.5pt; border-radius: 50%%; margin-right: 4pt; transform: translateY(-0.5pt); }
.track { width: 34mm; height: 4.2mm; display: block; margin-top: 0.6mm; }
.orbit-head { display: flex; align-items: baseline; gap: 3mm; }
.orbit-head .dot { width: 10pt; height: 10pt; }
.facts { display: grid; grid-template-columns: repeat(4, 1fr); gap: 0; margin: 4mm 0 5mm; border-top: 0.8pt solid %(ink)s; }
.facts div { padding: 2.6mm 3mm 2.4mm 0; border-bottom: 0.6pt solid %(line)s; }
.facts b { display: block; font: 400 17pt/1.1 "Newsreader", serif; }
.facts span { font-size: 7.8pt; color: %(ink2)s; }
.svg-label { font: 500 10px "Onest", sans-serif; fill: %(ink)s; }
.svg-num { font-weight: 400; fill: %(muted)s; }
.svg-small { font: 400 9px "Onest", sans-serif; fill: %(ink2)s; }
.svg-tick { font: 400 9px "Onest", sans-serif; fill: %(muted)s; }
.svg-val { font: 500 10px "Onest", sans-serif; fill: %(ink)s; }
.chart { margin: 2mm 0 1mm; }
.chart svg { width: 100%%; display: block; }
.steps { counter-reset: s; list-style: none; padding: 0; margin: 3mm 0 0; }
.steps li { counter-increment: s; display: grid; grid-template-columns: 9mm 44mm 1fr; padding: 2.6mm 0; border-top: 0.6pt solid %(line)s; }
.steps li::before { content: counter(s); font: 400 13pt "Newsreader", serif; color: %(muted)s; }
.steps b { font: 500 10.4pt "Newsreader", serif; }
.held td:first-child { white-space: nowrap; }
.deals table { table-layout: fixed; }
.deals th, .deals td { padding-top: 1.3mm; padding-bottom: 1.3mm; }
.deals td small { font-size: 7.4pt; line-height: 1.3; }
.deals .one { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.deals td:last-child { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.orbit table { table-layout: fixed; }
.orbit th, .orbit td { padding-top: 1.5mm; padding-bottom: 1.5mm; }
.orbit td small { font-size: 7.4pt; line-height: 1.3; }
.tight th, .tight td { padding-top: 0.9mm; padding-bottom: 0.9mm; }
.tight .facts { margin: 3mm 0 3mm; }
.orbit .one { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.orbit col.c1 { width: 43%%; } .orbit col.c2 { width: 16%%; } .orbit col.c3 { width: 21%%; } .orbit col.c4 { width: 20%%; }
""" % dict(paper=PAPER, ink=INK, ink2=INK2, muted=MUTED, line=LINE)


def page(body: str, label: str, n: int, total: int, cls: str = "") -> str:
    return (f'<section class="page {cls}"><div class="run"><b>The Observatory</b><span>{esc(label)}</span></div>'
            f'{body}<div class="foot"><span>{SITE} · Figures are public reports, linked at source. Nothing here is investment advice.</span>'
            f'<span>{n} / {total}</span></div></section>')


def _at(rev: str | None, name: str, default):
    """A data file now, or as it stood at a git revision."""
    try:
        if rev:
            text = subprocess.run(["git", "show", f"{rev}:data/{name}"], cwd=ROOT, check=True,
                                  capture_output=True, text=True).stdout
        else:
            text = (DATA / name).read_text(encoding="utf-8")
        return json.loads(text)
    except (OSError, subprocess.CalledProcessError, json.JSONDecodeError):
        return default


def build(key: str, as_of: str | None = None) -> str:
    now = json.loads((DATA / "observatory.json").read_text(encoding="utf-8"))
    data = _at(as_of, "observatory.json", None) or (None if as_of else now)
    if data is None:
        raise SystemExit(f"Couldn't read data/observatory.json at {as_of}; a shallow clone may not have that commit.")
    review = _at(as_of, "review.json", [])
    # The record of checks and changes always comes from today's file (it carries corrections),
    # cut off at the end of the month this edition covers.
    end = f"{key}-{calendar.monthrange(int(key[:4]), int(key[5:7]))[1]:02d}"
    data["editions"] = [e for e in now["editions"] if e["date"] <= end]
    data["history"] = [c for c in now.get("history", []) if c["edition"] <= end]
    thesis, sectors = data["thesis"], data["thesis"]["sectors"]
    colour = {s["id"]: s["color"] for s in sectors}
    companies = data["companies"]
    live = [c for c in companies if c["status"] not in ("exited", "shut_down")]
    exits = [c for c in companies if c["status"] == "exited"]
    capital = sum(c.get("raisedUsdM") or 0 for c in live)
    editions = sorted(data["editions"], key=lambda e: e["date"])
    history = data.get("history", [])
    in_month = [e for e in editions if e["date"].startswith(key)]
    if not in_month:
        raise SystemExit(f"No weekly checks are recorded for {key}.")
    month_changes = [c for c in history if c["edition"].startswith(key)]
    closing = in_month[-1]
    label = f"Edition · {month_name(key)}"
    name = month_name(key).split()[0]
    author = thesis["fund"].replace("Reference instance (", "").rstrip(")")
    first = thesis["coreBelief"].split(". ")[0] + "."
    held = [r for r in review]
    pages: list[tuple[str, str]] = []

    # 1. Cover
    pages.append((f"""
      <p class="eyebrow">A thesis map by {esc(author)}</p>
      <h1>{esc(thesis["name"])}</h1>
      <p class="lede">{esc(first)}</p>
      <div class="plate">{orrery(sectors, live, exits)}</div>
      <div class="tiles">
        <div class="tile"><b>{len(live)}</b><span>companies on the map</span></div>
        <div class="tile"><b>{len(sectors)}</b><span>orbits, one per sector of the thesis</span></div>
        <div class="tile"><b>{usd(capital)}</b><span>raised between them, at least</span></div>
        <div class="tile"><b>{len(exits)}</b><span>agreed or completed exits</span></div>
      </div>
      <p class="fine" style="margin-top:4mm">The {esc(month_name(key))} edition, as checked on {long_date(closing["date"])}. Each moon is a company, sized by capital raised. The dotted ring holds exits.</p>
    """, "cover"))

    # 2. The month
    lead = (f"{name} recorded {count(len(month_changes), 'change', 'changes')} across {count(len(in_month), 'weekly check', 'weekly checks')} of {closing['checked']} companies."
            if month_changes else
            f"A quiet {name}. {count(len(in_month), 'weekly check', 'weekly checks').capitalize()} of {closing['checked']} companies recorded no change.")
    if held:
        lead += f" {count(len(held), 'reported change is', 'reported changes are').capitalize()} held until a source confirms {'it' if len(held) == 1 else 'them'}."
    held_rows = "".join(
        f"<tr><td><b>{esc(r['company'])}</b></td>"
        f"<td>{esc(' '.join(x for x in ((r['change'].get('amount') or 'Amount not stated'), (r['change'].get('round') or '') if (r['change'].get('round') or '').lower() != 'not stated' else '') if x))}"
        f"<small>Reported {esc(month_name(r['change']['date'], short=True)) if r['change'].get('date') else ''} · <a href=\"{esc(r['change'].get('source'))}\">{esc(domain(r['change'].get('source')))}</a></small></td>"
        f"<td>{esc(r['reason'][0].upper() + r['reason'][1:])}.</td></tr>"
        for r in held)
    cap = max(2, 5 - len(held))  # the page also carries the held table and the chart
    month_rows = "".join(change_row(c, colour) for c in month_changes[:cap])
    more = len(month_changes) - cap
    more_note = f'<p class="fine" style="margin-top:2mm">And {word(more)} more, listed in full on the next page.</p>' if more > 0 else ""
    since = editions[0]["date"]
    pages.append((f"""
      <p class="eyebrow">The month</p>
      <h2>{esc(name)} in one page</h2>
      <p class="lede">{esc(lead)}</p>
      <div class="tiles">
        <div class="tile"><b>{len(in_month)}</b><span>weekly checks</span></div>
        <div class="tile"><b>{len(month_changes)}</b><span>changes recorded</span></div>
        <div class="tile"><b>{len(held)}</b><span>held for review</span></div>
        <div class="tile"><b>{data["audit"]["passed"]} of {data["audit"]["checked"]}</b><span>figures matched to their source</span></div>
      </div>
      {f'<h3>Recorded in {esc(name)}</h3><table><tr><th>Kind</th><th>Change</th><th>Source</th></tr>{month_rows}</table>{more_note}' if month_changes else ''}
      {f'''<h3>Held for review</h3>
      <p class="fine">Reported, but not yet stated by a readable source next to the company's name, so the map does not show them.</p>
      <table class="held"><tr><th>Company</th><th>Reported</th><th>Why it is held</th></tr>{held_rows}</table>''' if held else ''}
      <h3>Changes recorded at each weekly check</h3>
      <p class="fine">Since {long_date(since)}. A hollow mark is a check that found nothing to record.</p>
      <div class="chart">{week_bars(editions)}</div>
    """, ""))

    # 3. Everything recorded so far
    by_kind = {k: sum(1 for c in history if c["kind"] == k) for k in ("round", "exit", "added")}
    other = len(history) - sum(by_kind.values())
    mix = ", ".join(x for x in (
        count(by_kind["round"], "funding round", "funding rounds") if by_kind["round"] else "",
        count(by_kind["exit"], "exit", "exits") if by_kind["exit"] else "",
        count(by_kind["added"], "company joining", "companies joining") if by_kind["added"] else "",
        count(other, "note or correction", "notes and corrections") if other else "") if x)
    title = f"Every change recorded in {esc(name)}" if since[:7] == key else f"Every change since {esc(month_name(since[:7]))}"
    per = 16
    if len(history) > per:  # share the rows evenly rather than leave a few on the last page
        per = math.ceil(len(history) / math.ceil(len(history) / per))
    for start in range(0, max(1, len(history)), per):
        rows = "".join(change_row(c, colour, with_edition=True) for c in history[start:start + per])
        intro = (f'<p class="sub">{len(history)} changes in {len(editions)} weekly checks: {mix}. Newest first.</p>'
                 if start == 0 else "")
        pages.append((f"""
          <p class="eyebrow">The record{", continued" if start else ""}</p>
          <h2>{title}</h2>
          {intro}
          <table style="margin-top:4mm"><tr><th>Checked</th><th>Kind</th><th>Change</th><th>Source</th></tr>{rows}</table>
        """, ""))

    # 4. Capital and geography
    ranked = sorted(live, key=lambda c: -(c.get("raisedUsdM") or 0))
    share2 = round(((ranked[0].get("raisedUsdM") or 0) + (ranked[1].get("raisedUsdM") or 0)) / capital * 100)
    sec_rows = []
    for s in sectors:
        tot = sum(c.get("raisedUsdM") or 0 for c in live if c["sector"] == s["id"])
        sec_rows.append((s["short"], tot, f"{usd(tot)} · {round(tot / capital * 100)}%", s["color"]))
    cities: dict[str, int] = {}
    for c in live:
        if c.get("geo"):
            cities[c["geo"]] = cities.get(c["geo"], 0) + 1
    top_cities = sorted(cities.items(), key=lambda kv: (-kv[1], kv[0]))[:7]
    europe = sum(1 for c in live if c.get("geo") and c["geo"].split(", ")[-1] in EUROPE)
    exit_rows = "".join(
        f"<tr><td><b>{esc(c['name'])} → {esc((c.get('exit') or {}).get('acquirer'))}</b><small>{esc(c['description'])}</small></td>"
        f"<td>{'Agreed, pending completion' if (c.get('exit') or {}).get('state') == 'announced' else esc((c.get('exit') or {}).get('state', '')).capitalize()}"
        f"<small>{esc(month_name((c.get('exit') or {}).get('date', key), short=True))} · <a href=\"{esc((c.get('exit') or {}).get('source'))}\">{esc(domain((c.get('exit') or {}).get('source')))}</a></small></td></tr>"
        for c in exits)
    pages.append((f"""
      <p class="eyebrow">Capital</p>
      <h2>Where the money sits</h2>
      <p class="lede">{esc(ranked[0]["name"])} and {esc(ranked[1]["name"])} hold {share2}% of the {usd(capital)} recorded on the map.</p>
      <p class="sub">Each dot is a company, placed by disclosed capital raised on a log scale, which keeps the seed and Series A companies readable beside the largest. The smallest and largest in each orbit are named. Brass dots are exits. {sum(1 for c in live if not c.get('raisedUsdM'))} companies have no disclosed figure and are not drawn.</p>
      <div class="chart">{strip(sectors, live, exits)}</div>
      <div class="cols">
        <div><h3>Capital by orbit</h3><div class="chart">{hbars(sec_rows, label_w=74)}</div></div>
        <div><h3>Where they are built</h3><p class="fine">{europe} of {len(live)} are built in the UK or Europe.</p><div class="chart">{hbars([(k, v, str(v), INK2) for k, v in top_cities], row=22, label_w=112)}</div></div>
      </div>
      <h3>Exits</h3>
      <table><tr><th>Company</th><th>Status</th></tr>{exit_rows}</table>
    """, ""))

    # M&A: what the companies on the map are buying
    buyers = []
    for c in companies:
        deals = [a for a in (c.get("acquisitions") or []) if a.get("date", "") <= key]
        if deals:
            buyers.append(c | {"acquisitions": sorted(deals, key=lambda a: a["date"])})
    buyers.sort(key=lambda c: (-len(c["acquisitions"]), c["name"]))
    if buyers:
        year = key[:4]
        n_deals = sum(len(c["acquisitions"]) for c in buyers)
        parts = []
        for c in buyers:
            core = sum(1 for a in c["acquisitions"] if a.get("core"))
            n = len(c["acquisitions"])
            parts.append(f"{'None' if core == 0 else 'All' if core == n else word(core).capitalize()} of {c['name']}'s {word(n)} {'was' if core == 1 else 'were'} in its own market")
        rows = "".join(
            f"<tr><td><span class='dot' style='background:{colour.get(c['sector'], INK2)}'></span>{esc(c['name'])}</td>"
            f"<td><b>{esc(a['target'])}</b><small>{esc(a.get('what'))}</small></td>"
            f"<td style='white-space:nowrap'>{esc(month_name(a['date'], short=True))}</td>"
            f"<td><div class='one'>{'Own market' if a.get('core') else 'Adjacent'}</div><small class='one'>{esc(a.get('field'))}</small></td>"
            f"<td><a href=\"{esc(a['source'])}\">{esc(domain(a['source']))}</a></td></tr>"
            for c in buyers for a in c["acquisitions"])
        pages.append((f"""
          <p class="eyebrow">M&amp;A</p>
          <h2>What the map is buying</h2>
          <p class="lede">{count(len(buyers), 'company', 'companies').capitalize()} on the map {'has' if len(buyers) == 1 else 'have'} made {count(n_deals, 'acquisition', 'acquisitions')} on record. {'. '.join(parts)}.</p>
          <p class="sub">A filled mark is a target that sold into the acquirer's own market; a hollow mark is a move into an adjacent one. That reading is this map's, from what the target sold at the time.</p>
          <div class="chart">{deal_timeline(buyers, year, colour)}</div>
          <table style="margin-top:2mm"><colgroup><col style="width:12%"><col style="width:43%"><col style="width:11%"><col style="width:19%"><col style="width:15%"></colgroup><tr><th>Acquirer</th><th>Target</th><th>Announced</th><th>Reading</th><th>Source</th></tr>{rows}</table>
        """, "deals"))

    # 5+. One page per orbit
    for s in sectors:
        cos = sorted((c for c in companies if c["sector"] == s["id"] and c["status"] != "shut_down"),
                     key=lambda c: -(c.get("raisedUsdM") or 0))
        active = [c for c in cos if c["status"] != "exited"]
        tot = sum(c.get("raisedUsdM") or 0 for c in active)
        vals = [c["raisedUsdM"] for c in active if c.get("raisedUsdM")]
        eu = sum(1 for c in active if c.get("geo") and c["geo"].split(", ")[-1] in EUROPE)
        sec_changes = [c for c in history if c["sector"] == s["id"]]
        top = active[0] if active else None
        read = []
        if top and tot:
            read.append(f"{top['name']} holds {round((top.get('raisedUsdM') or 0) / tot * 100)}% of the orbit's recorded capital.")
        mc = [c for c in sec_changes if c["edition"].startswith(key)]
        read.append(f"{name}: {count(len(mc), 'change', 'changes')} recorded." if mc else f"Nothing recorded in {name}.")
        if sec_changes:
            if since[:7] != key:
                read.append(f"{count(len(sec_changes), 'change', 'changes').capitalize()} since {month_name(since[:7])}.")
        def row(c):
            return (f"<tr><td><b>{esc(c['name'])}</b><small>{esc(c['description'])}</small></td>"
                    f"<td><span class='one'>{esc(c.get('stage') or '')}</span><small class='one'>{esc(c.get('geo') or '')}</small></td>"
                    f"<td><div class='one'>{esc(round_label(c))}</div><small class='one'>{esc(lead_label(c))}</small></td>"
                    f"<td>{esc(raised_label(c))}{track(c, s['color'])}</td></tr>")
        head = ('<colgroup><col class="c1"><col class="c2"><col class="c3"><col class="c4"></colgroup>'
                '<tr><th>Company</th><th>Stage · based in</th><th>Latest round</th><th>Raised · log scale to $1B+</th></tr>')
        # rows that fit under the orbit's header (one fewer when its description runs to three lines),
        # and on a continuation page
        first, per_page = (12 if len(s["description"]) < 160 else 11), 17
        tight = 0 < len(cos) - first <= 2  # one or two rows over: tighten the rows instead of spilling
        if tight:
            first = len(cos)
        pages.append((f"""
          <p class="eyebrow">Orbit</p>
          <div class="orbit-head"><span class="dot" style="background:{s['color']}"></span><h2>{esc(s['name'])}</h2></div>
          <p class="sub">{esc(s['description'])}</p>
          <div class="facts">
            <div><b>{len(active)}</b><span>companies{f", plus {count(len(cos) - len(active), 'exit', 'exits')}" if len(cos) > len(active) else ""}</span></div>
            <div><b>{usd(tot)}</b><span>raised, {round(tot / capital * 100)}% of the map</span></div>
            <div><b>{usd(statistics.median(vals)) if vals else "n/a"}</b><span>median raised per company</span></div>
            <div><b>{eu} of {len(active)}</b><span>built in the UK or Europe</span></div>
          </div>
          <p class="sub">{esc(' '.join(read))}</p>
          <table style="margin-top:2mm">{head}{"".join(row(c) for c in cos[:first])}</table>
        """, "orbit tight" if tight else "orbit"))
        rest = cos[first:]
        while rest:
            pages.append((f"""
              <p class="eyebrow">Orbit, continued</p>
              <div class="orbit-head"><span class="dot" style="background:{s['color']}"></span><h2>{esc(s['name'])}</h2></div>
              <table style="margin-top:4mm">{head}{"".join(row(c) for c in rest[:per_page])}</table>
            """, "orbit"))
            rest = rest[per_page:]

    # Last. Method
    aud = data["audit"]
    pages.append((f"""
      <p class="eyebrow">Method</p>
      <h2>How it stays current</h2>
      <p class="lede">The model proposes; the source decides.</p>
      <ol class="steps">
        <li><b>One interests file</b><span>A belief, the orbits, the signals worth trusting and how to score. Swap the file and every step below re-orients.</span></li>
        <li><b>Refresh, each Monday</b><span>Each tracked company is searched for a new round, an exit or a shutdown since it was last checked.</span></li>
        <li><b>Source check</b><span>A change is applied only if the page it cites states the amount or the acquirer next to the company's name. Anything else is held for a person.</span></li>
        <li><b>Publish</b><span>The tracker and a dated record of each check are committed to a public repository. The site reads them within the hour.</span></li>
        <li><b>This edition</b><span>Built from the published file by code. It makes no model calls: every sentence and figure in it is arithmetic on the tracker.</span></li>
      </ol>
      <h3>What the figures are</h3>
      <p class="sub">Capital raised is the disclosed total where a source states one. Where only the latest round is known, the figure is that round alone and is marked ≥. Amounts in other currencies are converted at approximate rates for placement on the charts only. {aud["passed"]} of {aud["checked"]} recorded figures were matched to their source on {long_date(aud["date"])}; {aud.get("unreadable", 0)} sources could not be fetched that day.</p>
      <h3>Run it on your own thesis</h3>
      <p class="sub">The map and this edition come from one open-source engine. Fork it, rewrite the interests file with your own orbits and point a copy of the site at your fork: <a href="https://github.com/lachlan-sear/thesis-agent">github.com/lachlan-sear/thesis-agent</a>. The live map is at <a href="https://{SITE}">{SITE}</a>.</p>
    """, ""))

    total = len(pages)
    body = "".join(page(b, label, i + 1, total, cls) for i, (b, cls) in enumerate(pages))
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>The Observatory: {esc(month_name(key))}</title>'
            f"<style>{font_face()}{CSS}</style></head><body>{body}</body></html>")


def lead_label(c: dict) -> str:
    leads = ((c.get("lastRound") or {}).get("leads") or "").strip()
    if not leads or leads.lower().startswith(("not ", "none", "undisclosed")):
        return ""
    return f"Led by {leads}"


def change_row(c: dict, colour: dict, with_edition: bool = False) -> str:
    kind = {"exit": "Exit", "round": "Round", "shutdown": "Shut down", "added": "Joined"}.get(c["kind"], "Note")
    dot = BRASS if c["kind"] == "exit" else colour.get(c["sector"], INK2)
    ed = f"<td style='white-space:nowrap'>{int(c['edition'][8:10])} {MONTHS[int(c['edition'][5:7]) - 1][:3]}</td>" if with_edition else ""
    src = f'<a href="{esc(c["source"])}">{esc(domain(c["source"]))}</a>' if c.get("source") else ""
    return (f"<tr>{ed}<td class='kind'><span class='dot' style='background:{dot}'></span>{kind}</td>"
            f"<td>{esc(c['headline'])}</td><td>{src}</td></tr>")


def due(today: date | None = None) -> str:
    """The month that needs building: the latest complete month whose checks aren't all in its edition."""
    today = today or datetime.now(timezone.utc).date()
    this_month = today.isoformat()[:7]
    editions = json.loads((DATA / "observatory.json").read_text(encoding="utf-8"))["editions"]
    past = sorted({e["date"][:7] for e in editions if e["date"][:7] < this_month})
    if not past:
        return ""
    key = past[-1]
    last = max(e["date"] for e in editions if e["date"].startswith(key))
    index = json.loads(INDEX.read_text(encoding="utf-8")) if INDEX.exists() else {}
    return "" if index.get(key, {}).get("through", "") >= last else key


def render(key: str, as_of: str | None = None, out: Path = REPORTS) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    pdf_path = out / f"{key}.pdf"
    page_html = build(key, as_of)
    from playwright.sync_api import sync_playwright
    with tempfile.TemporaryDirectory() as tmp:
        html_path = Path(tmp) / f"{key}.html"
        html_path.write_text(page_html, encoding="utf-8")
        with sync_playwright() as p:
            b = p.chromium.launch()
            pg = b.new_page()
            pg.goto(html_path.as_uri(), wait_until="load")
            pg.evaluate("document.fonts.ready")
            pg.pdf(path=str(pdf_path), format="A4", print_background=True, prefer_css_page_size=True)
            b.close()
    if out == REPORTS:
        editions = json.loads((DATA / "observatory.json").read_text(encoding="utf-8"))["editions"]
        index = json.loads(INDEX.read_text(encoding="utf-8")) if INDEX.exists() else {}
        index[key] = {"through": max(e["date"] for e in editions if e["date"].startswith(key)),
                      "pages": page_html.count('<section class="page'),
                      "built": datetime.now(timezone.utc).date().isoformat()}
        INDEX.write_text(json.dumps(dict(sorted(index.items())), indent=2) + "\n", encoding="utf-8")
    return pdf_path


def main() -> None:
    ap = argparse.ArgumentParser(description="Build the monthly edition PDF.")
    ap.add_argument("month", nargs="?", help="YYYY-MM")
    ap.add_argument("--due", action="store_true", help="print the month that needs building, if any")
    ap.add_argument("--as-of", help="git revision whose tracker to use (backfilling a past month)")
    ap.add_argument("--out", default=str(REPORTS))
    args = ap.parse_args()
    if args.due:
        print(due())
        return
    if not args.month:
        ap.error("give a month as YYYY-MM, or --due")
    print(f"  {render(args.month, args.as_of, Path(args.out))}")


if __name__ == "__main__":
    main()
