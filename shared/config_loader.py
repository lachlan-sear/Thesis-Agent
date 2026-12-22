"""
Config loader. Reads thesis.yaml and provides typed access.
Everything thesis-specific comes from the YAML; nothing is hard-coded here.
"""

import random
import yaml
from pathlib import Path
from typing import Any


CONFIG_PATH = Path(__file__).parent.parent / "config" / "thesis.yaml"


def load_config(path: Path = CONFIG_PATH) -> dict:
    """Load and return the thesis configuration."""
    with open(path) as f:
        return yaml.safe_load(f)


def get_thesis_text(config: dict) -> str:
    """Format the thesis config as readable text for Claude prompts."""
    thesis = config["thesis"]
    lines = [
        f"Fund: {thesis.get('fund', 'N/A')}",
        f"Thesis: {thesis.get('name', 'N/A')}",
        f"\nCore Belief:\n{thesis.get('core_belief', '')}",
        f"\nTarget Verticals (Primary): {', '.join(thesis.get('target_verticals', {}).get('primary', []))}",
        f"Target Verticals (Secondary): {', '.join(thesis.get('target_verticals', {}).get('secondary', []))}",
        f"Target Verticals (Emerging): {', '.join(thesis.get('target_verticals', {}).get('emerging', []))}",
        f"\nStage Focus: {thesis.get('stage_focus', {}).get('sweet_spot', 'N/A')}"
        + (f". {thesis['stage_focus']['leaders']}" if thesis.get('stage_focus', {}).get('leaders') else ""),
        f"Geography: {', '.join(thesis.get('geography', {}).get('primary', []))}",
        "\nPositive Signals:",
    ]
    for s in thesis.get("signals_positive", []):
        lines.append(f"  + {s}")
    lines.append("\nNegative Signals:")
    for s in thesis.get("signals_negative", []):
        lines.append(f"  - {s}")

    if thesis.get("sectors"):
        lines.append("\nSectors:")
        for sec in thesis["sectors"]:
            if sec.get("outside_thesis"):
                continue  # followed, but not part of what the scout scores against
            lines.append(f"  [{sec['id']}] {sec['name']}: {' '.join((sec.get('description') or '').split())}")
            if sec.get("permission"):
                lines.append(f"      The permission here: {' '.join(sec['permission'].split())}")

    if thesis.get("frameworks"):
        lines.append("\nAnalytical lenses:")
        for fw in thesis["frameworks"]:
            lines.append(f"  - {fw['name']}: {fw['text']}")

    if thesis.get("portfolio_exemplars"):
        lines.append("\nPortfolio Exemplars:")
        for ex in thesis.get("portfolio_exemplars", []):
            lines.append(f"  • {ex['name']}: {ex['why']}")

    lines.append(f"\nEvaluation Rubric:")
    for k, v in thesis.get("evaluation_rubric", {}).items():
        lines.append(f"  {k}: {v}")

    # Evaluation weights (if thesis specifies custom weights)
    eval_weights = thesis.get("evaluation_weights", {})
    if eval_weights:
        lines.append(f"\nEvaluation Weights (fund-specific):")
        for k, v in eval_weights.items():
            lines.append(f"  {k}: {v}")

    autopilot = thesis.get("autopilot_lens", {})
    if autopilot.get("enabled"):
        lines.append(f"\nAutopilot Lens:\n{autopilot.get('description', '')}")

    return "\n".join(lines)


def sector_map(config: dict) -> dict[str, dict]:
    """Sector id -> sector config, in thesis order."""
    return {s["id"]: s for s in config["thesis"].get("sectors", [])}


def exclusions(config: dict) -> set[str]:
    """Lower-cased names the fund never wants scored, published or commented on."""
    return {n.lower().strip() for n in config.get("exclude_from_views") or []}


DEFAULT_TEMPLATES = [
    "{vertical} startup seed Series A 2026 Europe",
    "{vertical} startup raised funding 2026",
    "{vertical} regulation change 2026",
    "former operator founded {vertical} company",
    "{vertical} legacy software replacement AI-native",
]


def get_search_queries(config: dict) -> list[str]:
    """
    Scout's web-search queries, built entirely from thesis.yaml.

    Templates (sourcing.templates, or a neutral default set) run round-robin
    across every sector keyword, so --max-queries N gives breadth before depth.
    sourcing.thesis_queries are appended as written. Nothing here is specific
    to any one thesis: swap the YAML and the searches follow.
    """
    thesis = config["thesis"]
    sourcing = config.get("sourcing", {})
    templates = sourcing.get("templates") or DEFAULT_TEMPLATES

    # One lane per in-thesis sector: its own written queries first, then the
    # templates over its keywords. Lanes are read round-robin, so however small
    # --max-queries is, every sector is searched before any is searched twice.
    lanes: list[list[str]] = []
    for sec in thesis.get("sectors", []):
        if sec.get("outside_thesis"):
            continue
        kws = [k for k in (sec.get("keywords") or [sec.get("name", "")]) if k]
        random.shuffle(kws)
        lane = list(sec.get("queries") or []) + [t.format(vertical=k) for k in kws for t in templates]
        if lane:
            lanes.append(lane)
    if not lanes:  # older theses without sectors
        tv = thesis.get("target_verticals", {})
        lanes = [[t.format(vertical=k) for t in templates] for k in tv.get("primary", []) + tv.get("emerging", [])]
    extra = list(sourcing.get("thesis_queries", []))
    random.shuffle(extra)
    queries, seen = [], set()
    def add(q):
        if q.lower() not in seen:
            seen.add(q.lower())
            queries.append(q)
    while any(lanes) or extra:
        for lane in lanes:
            if lane:
                add(lane.pop(0))
        for _ in range(2):  # two thesis-wide searches per round keep the hand-written ones in a short run
            if extra:
                add(extra.pop(0))
    return queries
