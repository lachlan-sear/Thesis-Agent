"""
Tests for the weekly pipeline: source checks, the tracker, refresh and publish.
No network and no API calls: pages and the model are faked.
Run with: python -m pytest tests/ -v
"""

import json
import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from shared import verify, tracker  # noqa: E402
from shared.config_loader import load_config, get_search_queries, sector_map  # noqa: E402

PAGE = ("Isembard raises $50 million Series A led by Union Square Ventures. "
        "La Fraise raises €3,2M. Legora acquires Wexler, the London litigation start-up.")


def fake_fetch(url):
    return verify.normalise(PAGE) if "good" in url else None


class TestAmounts:
    @pytest.mark.parametrize("text,expected", [
        ("$50M", ("USD", 50.0)), ("$50 million", ("USD", 50.0)), ("€3,2M", ("EUR", 3.2)),
        ("£4.5m", ("GBP", 4.5)), ("$1.5B", ("USD", 1500.0)), ("USD 72.5 million", ("USD", 72.5)),
        ("32 million euros", ("EUR", 32.0)),
    ])
    def test_parse(self, text, expected):
        assert verify.parse_amount(text) == expected

    def test_thousands_separator_is_not_decimal(self):
        assert verify.parse_amount("$1,200M") == ("USD", 1200.0)

    def test_currency_must_match(self):
        assert not verify.amount_in("£50M", "raised $50 million")


class TestSourceCheck:
    def test_round_supported(self):
        ok, _, _ = verify.check("Isembard", {"kind": "round", "amount": "$50M", "source": "https://good"}, [], fake_fetch)
        assert ok

    def test_wrong_amount_held(self):
        ok, reason, _ = verify.check("Isembard", {"kind": "round", "amount": "$60M", "source": "https://good"}, [], fake_fetch)
        assert not ok and "does not state" in reason

    def test_wrong_company_held(self):
        ok, _, _ = verify.check("Neuracore", {"kind": "round", "amount": "$50M", "source": "https://good"}, [], fake_fetch)
        assert not ok

    def test_exit_needs_acquirer(self):
        good = verify.check("Wexler", {"kind": "exit", "acquirer": "Legora", "source": "https://good"}, [], fake_fetch)
        bad = verify.check("Wexler", {"kind": "exit", "acquirer": "Harvey", "source": "https://good"}, [], fake_fetch)
        assert good[0] and not bad[0]

    def test_unreadable_page_falls_back_to_search_quote(self):
        cites = [{"url": "https://paywalled", "cited_text": "Isembard has raised $50m in a Series A"}]
        ok, _, _ = verify.check("Isembard", {"kind": "round", "amount": "$50M", "source": "https://paywalled"}, cites, fake_fetch)
        assert ok

    def test_no_source_is_never_applied(self):
        ok, _, _ = verify.check("Isembard", {"kind": "round", "amount": "$50M"}, [], fake_fetch)
        assert not ok


class TestThesisAndTracker:
    def test_live_tracker_is_valid(self):
        cfg = load_config()
        assert tracker.validate(tracker.load(), set(sector_map(cfg))) == []

    def test_weights_sum_to_one(self):
        w = load_config()["thesis"]["evaluation_weights"]
        assert abs(sum(w.values()) - 1) < 0.01

    def test_queries_cover_every_sector(self):
        cfg = load_config()
        qs = " ".join(get_search_queries(cfg)).lower()
        for s in cfg["thesis"]["sectors"]:
            if s.get("outside_thesis"):  # followed on the map, never searched for
                assert s["name"].lower() not in qs
                continue
            assert any(k.lower() in qs for k in s["keywords"]), s["id"]

    def test_no_reader_firm_names_in_config(self):
        text = (Path(__file__).parent.parent / "config" / "thesis.yaml").read_text().lower()
        assert "earlybird" not in text

    def test_example_thesis_reorients(self):
        sports = load_config(Path(__file__).parent.parent / "examples" / "theses" / "sports-tech.yaml")
        assert {s["id"] for s in sports["thesis"]["sectors"]} != set(sector_map(load_config()))
        assert get_search_queries(sports)


class FakeClient:
    def __init__(self, answers):
        self.answers = answers

    def search(self, prompt, task_type, system):
        name = prompt.split("\n", 1)[0].replace("Company: ", "")
        return json.dumps(self.answers.get(name, {"changes": [], "summary": "No change found"})), []


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    rows = [
        {"id": 1, "name": "Isembard", "sector": "robotics", "status": "tracking", "description": "x",
         "lastRound": {"round": "Seed", "amount": "$9M", "date": "2025-04", "source": "https://good"},
         "lastVerified": "2026-01-01", "verifiedBy": "manual", "sources": ["https://good"], "raisedUsdM": 9.0},
        {"id": 2, "name": "Wexler", "sector": "regulated", "status": "tracking", "description": "x",
         "lastVerified": "2026-01-01", "verifiedBy": "manual", "sources": ["https://good"]},
        {"id": 3, "name": "Neuracore", "sector": "robotics", "status": "tracking", "description": "x",
         "lastVerified": "2026-01-01", "verifiedBy": "manual", "sources": ["https://good"]},
    ]
    monkeypatch.setattr(tracker, "DATA", tmp_path)
    monkeypatch.setattr(tracker, "TRACKER_PATH", tmp_path / "companies.json")
    import agents.refresh.refresh as refresh
    monkeypatch.setattr(refresh, "REVIEW_PATH", tmp_path / "review.json")
    tracker.save(rows, tmp_path / "companies.json")
    return tmp_path


def test_refresh_applies_only_what_sources_support(sandbox):
    from agents.refresh.refresh import run_refresh
    answers = {
        "Isembard": {"changes": [{"kind": "round", "round": "Series A", "amount": "$50M", "date": "2026-03",
                                  "leads": "Union Square Ventures", "source": "https://good"}]},
        "Wexler": {"changes": [{"kind": "exit", "acquirer": "Legora", "type": "acquisition",
                                "date": "2026-07", "state": "announced", "source": "https://good"}]},
        # A hallucinated round: the cited page says nothing about Neuracore.
        "Neuracore": {"changes": [{"kind": "round", "round": "Seed", "amount": "$50M", "date": "2026-05",
                                   "source": "https://good"}]},
    }
    result = run_refresh(config=load_config(), client=FakeClient(answers), fetch=fake_fetch, today=date(2026, 10, 19))
    rows = {r["name"]: r for r in tracker.load(sandbox / "companies.json")}
    assert rows["Isembard"]["stage"] == "Series A" and rows["Isembard"]["lastRound"]["amount"] == "$50M"
    assert rows["Wexler"]["status"] == "exited" and rows["Wexler"]["exit"]["acquirer"] == "Legora"
    assert rows["Neuracore"].get("lastRound") is None
    held = json.loads((sandbox / "review.json").read_text())
    assert [h["company"] for h in held] == ["Neuracore"]
    assert len(result["applied"]) == 2 and result["held"] == 1


def test_publish_hides_excluded_companies(sandbox, monkeypatch):
    import shared.publish as publish
    for name in ("DATA", "LAST_RUN", "EDITIONS", "OUT", "CANDIDATES", "REVIEW"):
        monkeypatch.setattr(publish, name, sandbox / {"DATA": "", "LAST_RUN": "last_run.json", "EDITIONS": "editions",
                                                      "OUT": "observatory.json", "CANDIDATES": "candidates.json",
                                                      "REVIEW": "review.json"}[name])
    (sandbox / "last_run.json").write_text(json.dumps({"date": "2026-10-19", "checked": 3, "applied": [], "held": 0}))
    cfg = load_config()
    cfg["exclude_from_views"] = ["Neuracore"]
    out = publish.build(cfg)
    assert "Neuracore" not in {c["name"] for c in out["companies"]}
    assert out["edition"]["number"] == 1 and out["method"]["excludedCount"] == 1


def test_provider_follows_whichever_key_is_set(monkeypatch):
    import importlib
    import shared.claude_client as cc
    for k in ("THESIS_PROVIDER", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "x")
    assert cc.provider() == "openrouter"
    monkeypatch.setenv("THESIS_PROVIDER", "openai")
    assert cc.provider() == "openai"


def test_openai_citations_never_count_as_source_text():
    """A model's own sentence must not be able to verify itself."""
    cites = [{"url": "https://paywalled", "title": "", "cited_text": ""}]
    ok, _, _ = verify.check("Isembard", {"kind": "round", "amount": "$50M", "source": "https://paywalled"}, cites, fake_fetch)
    assert not ok


class TestFalseAccepts:
    """Cases from the 13 Oct review: common-word names must not pass on unrelated text."""

    def page(self, text):
        return lambda url: verify.normalise(text)

    def test_tony_stark_ceasefire_is_not_a_shutdown(self):
        f = self.page("Tony Stark visited Berlin as the ceasefire talks resumed.")
        assert not verify.check("Stark", {"kind": "shutdown", "source": "https://x"}, [], f)[0]

    def test_anterior_ligament_is_not_a_shutdown(self):
        f = self.page("Anterior cruciate ligament injuries: the Food and Drug Administration approved a brace.")
        assert not verify.check("Anterior", {"kind": "shutdown", "source": "https://x"}, [], f)[0]

    def test_amount_far_from_name_is_rejected(self):
        filler = " lorem" * 120
        f = self.page("Humanoid robots are booming." + filler + " Figure raised $152M last week.")
        assert not verify.check("Humanoid", {"kind": "round", "amount": "$152M", "source": "https://x"}, [], f)[0]

    def test_orca_whale_is_not_orca_ai(self):
        f = self.page("An orca was seen off Norway; the trip raised $72.5M for charity.")
        assert not verify.check("Orca.AI", {"kind": "round", "amount": "$72.5M", "source": "https://x"}, [], f)[0]

    def test_alias_counts(self):
        f = self.page("ConductorOne, now C1, agreed to be acquired by Workday.")
        assert verify.check("C1", {"kind": "exit", "acquirer": "Workday", "source": "https://x"}, [], f, aliases=["ConductorOne"])[0]

    def test_nav_word_listing_is_not_an_exit(self):
        f = self.page("Wexler | Legora | Product listing | Pricing")
        assert not verify.check("Wexler", {"kind": "exit", "acquirer": "Legora", "source": "https://x"}, [], f)[0]

    def test_citation_url_normalised(self):
        cites = [{"url": "https://www.example.com/a/?utm_source=x", "cited_text": "Isembard raised $50m in a Series A"}]
        ok, _, _ = verify.check("Isembard", {"kind": "round", "amount": "$50M", "source": "https://example.com/a"}, cites, lambda u: None)
        assert ok


def test_empty_model_variable_falls_back_to_default(monkeypatch):
    import importlib
    import shared.claude_client as cc
    monkeypatch.setenv("THESIS_MODEL_FAST", "")
    monkeypatch.setenv("THESIS_PROVIDER", "anthropic")
    importlib.reload(cc)
    assert cc.FAST == "claude-haiku-5-5"


def test_older_round_is_held_not_dropped(sandbox):
    from agents.refresh.refresh import run_refresh
    answers = {"Isembard": {"changes": [{"kind": "round", "round": "Pre-Seed", "amount": "$50M", "date": "2024-01",
                                         "source": "https://good"}]}}
    run_refresh(config=load_config(), client=FakeClient(answers), fetch=fake_fetch, today=date(2026, 10, 19))
    held = json.loads((sandbox / "review.json").read_text())
    assert held and "older" in held[0]["reason"]


def test_budget_ceiling_stops_further_calls():
    import shared.claude_client as cc
    cc.USAGE.clear()
    old = cc.BUDGET_USD
    cc.BUDGET_USD = 0.05
    try:
        cc._meter("refresh", "claude-haiku-5-5", 10_000, 1_000, searches=10)  # $0.10 of searches
        import pytest
        with pytest.raises(cc.BudgetExceeded):
            cc._guard()
    finally:
        cc.BUDGET_USD = old
        cc.USAGE.clear()


def test_triage_keeps_only_the_best(monkeypatch):
    from agents.scout import evaluator
    from shared.models import RawCandidate

    class Fake:
        def complete_json(self, *a, **k):
            return {"keep": [{"i": 2, "fit": 9}, {"i": 0, "fit": 7}, {"i": 1, "fit": 3}]}
    monkeypatch.setattr(evaluator, "get_client", lambda: Fake())
    cands = [RawCandidate(name=n, source="test", description="") for n in ("A", "B", "C", "D")]
    kept = evaluator.triage(cands, {"thesis": {"sectors": []}}, keep=2)
    assert [c.name for c in kept] == ["C", "A"]


def test_anthropic_completion_sends_no_temperature(monkeypatch):
    """anthropic 2.x dropped temperature from messages.create; passing it broke triage and radar."""
    from shared import claude_client as cc
    seen = {}

    class Messages:
        def create(self, **kw):
            seen.update(kw)
            usage = type("U", (), {"input_tokens": 1, "output_tokens": 1})()
            return type("R", (), {"content": [type("B", (), {"type": "text", "text": "ok"})()], "usage": usage})()
    client = cc.ClaudeClient.__new__(cc.ClaudeClient)
    client.client = type("C", (), {"messages": Messages()})()
    monkeypatch.setattr(cc, "_guard", lambda: None)
    monkeypatch.setattr(cc.ClaudeClient, "_system", lambda self, s: s, raising=False)
    monkeypatch.setattr(cc.ClaudeClient, "_usage", staticmethod(lambda *a, **k: None), raising=False)
    assert client.complete("evaluate", "sys", "hi") == "ok"
    assert "temperature" not in seen


def test_triage_failing_on_every_batch_is_an_error(monkeypatch):
    from agents.scout import evaluator
    from shared.models import RawCandidate

    class Broken:
        def complete_json(self, *a, **k):
            raise TypeError("unexpected keyword argument")
    monkeypatch.setattr(evaluator, "get_client", lambda: Broken())
    cands = [RawCandidate(name=str(i), source="test", description="") for i in range(5)]
    with pytest.raises(RuntimeError):
        evaluator.triage(cands, {"thesis": {"sectors": []}}, keep=2)


def test_strong_scout_finds_join_the_map_as_pending(sandbox, monkeypatch):
    from types import SimpleNamespace as NS
    from agents.scout import scout
    from shared.models import RawCandidate
    config = {"thesis": {"sectors": [
                  {"id": "robotics", "name": "Robotics and autonomy", "short": "Robotics",
                   "description": "Robot learning, humanoids and autonomous vehicles"},
                  {"id": "regulated", "name": "Regulated vertical AI", "short": "Regulated",
                   "description": "AI for licensed professions: legal, health, accounting"}]},
              "scout": {"auto_add": True, "add_threshold": 7.5, "max_add": 2}}
    mk = lambda name, score, vertical, desc: NS(name=name, url=f"https://{name.lower()}.example", vertical=vertical,
                                               description=desc, geography="London, UK",
                                               evaluation=NS(composite_score=score, one_liner=desc))
    finds = [mk("Gripper", 8.2, "Robotics", "Robot learning for warehouse humanoids"),
             mk("Lowscore", 7.1, "Robotics", "Autonomous vehicles software"),
             mk("Vague", 9.0, "Consumer", "A social app"),
             mk("Wexler", 9.5, "Regulated", "Already tracked")]
    raw = [RawCandidate(name="Gripper", source="rss", description="", source_url="https://news.example/gripper")]
    today = "2026-12-28"
    (tracker.DATA / "last_run.json").write_text(json.dumps({"date": today, "applied": [], "checked": 3, "held": 0}))
    added = scout.join_map(finds, raw, config, today)
    assert [a["company"] for a in added] == ["Gripper"]
    row = tracker.by_name(tracker.load())["gripper"]
    assert row["verifiedBy"] == "pending" and row["sector"] == "robotics" and row["raisedUsdM"] is None
    assert row["sources"] == ["https://news.example/gripper"]
    run = json.loads((tracker.DATA / "last_run.json").read_text())
    assert run["applied"][0]["kind"] == "added"
    assert tracker.validate(tracker.load(), {"robotics", "regulated"}) == []
    # off by default
    assert scout.join_map(finds, raw, {"thesis": config["thesis"]}, today) == []


def test_an_answer_cut_off_by_thinking_is_retried_with_more_room(monkeypatch):
    from shared import claude_client as cc
    limits = []

    class Messages:
        def create(self, **kw):
            limits.append(kw["max_tokens"])
            first = len(limits) == 1
            blocks = [] if first else [type("B", (), {"type": "text", "text": '{"keep": []}'})()]
            return type("R", (), {"content": blocks, "usage": None,
                                  "stop_reason": "max_tokens" if first else "end_turn"})()
    client = cc.ClaudeClient.__new__(cc.ClaudeClient)
    client.client = type("C", (), {"messages": Messages()})()
    monkeypatch.setattr(cc, "_guard", lambda: None)
    monkeypatch.setattr(cc.ClaudeClient, "_system", lambda self, s: s, raising=False)
    monkeypatch.setattr(cc.ClaudeClient, "_usage", staticmethod(lambda *a, **k: None), raising=False)
    assert client.complete_json("evaluate", "sys", "hi", max_tokens=1500) == {"keep": []}
    assert limits[0] >= 4096 and limits[1] > limits[0]


def test_a_prompt_with_json_braces_survives_the_query_substitution():
    """The enricher's prompt carries a JSON schema; str.format choked on its braces."""
    from shared import claude_client as cc
    seen = {}

    class C(cc._Shared):
        def search(self, prompt, task_type="enrich", system=""):
            seen["prompt"] = prompt
            return "ok", []
    out = C().search_and_summarise("Acme", prompt_template='Research {query}. Return {"name": "string"}')
    assert out == "ok" and seen["prompt"] == 'Research Acme. Return {"name": "string"}'


def test_enrichment_never_renames_a_candidate(monkeypatch):
    """A parser answer of "Not found" must not replace the candidate's name or sector."""
    from agents.scout import enricher
    from shared.models import Evaluation

    class Fake:
        def search_and_summarise(self, **_):
            return "thin research"
        def complete_json(self, **_):
            return {"name": "Not found", "url": "Not found", "vertical": "Not found", "description": "Not found"}

    monkeypatch.setattr(enricher, "get_client", lambda: Fake())
    ev = Evaluation.model_construct(company_name="Acme Robotics", one_liner="Robots for ports", composite_score=6.0)
    out = enricher.enrich_company("Acme Robotics", "https://acme.example", ev)
    assert out.name == "Acme Robotics"
    assert out.url == "https://acme.example"
    assert out.vertical == "Unknown"
    assert out.description == "Robots for ports"


# ---- 22 Dec 2026: per-orbit scoring, shortlist places, filings and portfolio sources ----

def test_every_orbit_is_searched_before_any_is_searched_twice():
    from shared.config_loader import load_config, get_search_queries
    config = load_config()
    lanes = [s for s in config["thesis"]["sectors"] if not s.get("outside_thesis")]
    queries = get_search_queries(config)
    first_round = queries[:len(lanes) + 2]
    for s in lanes:
        own = [q.lower() for q in s.get("queries") or []]
        kws = [k.lower() for k in s.get("keywords") or []]
        assert any(q.lower() in own or any(k in q.lower() for k in kws) for q in first_round), s["id"]
    assert len(queries) == len(set(q.lower() for q in queries))


def test_thesis_text_states_each_orbits_permission():
    from shared.config_loader import load_config, get_thesis_text
    text = get_thesis_text(load_config())
    assert text.count("The permission here:") == 6
    assert "licence from the rights holders" in text
    assert "Beyond the thesis" not in text


def test_shortlist_gives_every_orbit_a_place():
    from agents.scout.evaluator import pick_shortlist
    scored = {i: (9, "defence") for i in range(10)}
    scored.update({10: (6, "media"), 11: (6, "media"), 12: (6, "media"), 13: (7, "data")})
    chosen = pick_shortlist(scored, keep=6, per_sector=2, sector_ids=["defence", "media", "data"])
    assert len(chosen) == 6
    assert sum(1 for i in chosen if scored[i][1] == "media") == 2
    assert 13 in chosen
    assert pick_shortlist(scored, keep=3, per_sector=0, sector_ids=["defence"]) == [0, 1, 2]


def test_evaluator_sector_decides_the_orbit():
    from types import SimpleNamespace
    from agents.scout.scout import _sector_for
    from shared.config_loader import load_config
    co = SimpleNamespace(vertical="Something unrelated", description="", name="X")
    assert _sector_for(co, SimpleNamespace(sector="media", one_liner=""), load_config()) == "media"
    assert _sector_for(co, SimpleNamespace(sector="beyond", one_liner=""), load_config()) is None


FORM_D = b"""<?xml version="1.0"?><edgarSubmission><primaryIssuer><entityName>ACME ROBOTICS, INC.</entityName>
<issuerAddress><city>AUSTIN</city><stateOrCountry>TX</stateOrCountry></issuerAddress></primaryIssuer>
<offeringData><industryGroup><industryGroupType>Other Technology</industryGroupType></industryGroup>
<typeOfFiling><dateOfFirstSale><value>2026-12-03</value></dateOfFirstSale></typeOfFiling>
<offeringSalesAmounts><totalOfferingAmount>12000000</totalOfferingAmount><totalAmountSold>9500000</totalAmountSold>
</offeringSalesAmounts></offeringData></edgarSubmission>"""


def test_form_d_parsing_and_filters():
    from agents.scout.sources import sec_form_d as f
    d = f.parse_form_d(FORM_D)
    assert d["sold"] == 9_500_000 and d["offering"] == 12_000_000 and d["first_sale"] == "2026-12-03"
    assert f.clean_name("ACME ROBOTICS, INC.  (CIK 0001234567)") == "Acme Robotics"
    assert f.is_operating_company("Acme Robotics Inc", d)
    assert not f.is_operating_company("Acme AI Opportunity Fund II LP", d)
    assert not f.is_operating_company("Acme Robotics", {"group": "Pooled Investment Fund"})
    assert f.usd(9_500_000) == "$9.5M"


def test_form_d_scan_keeps_only_issuers_named_for_the_term(monkeypatch):
    from datetime import datetime
    from agents.scout.sources import sec_form_d as f
    hits = [{"entity": "Acme Robotics, Inc. (CIK 1)", "cik": "1", "adsh": "0000000001-26-000001", "filed": "2026-12-15", "where": ""},
            {"entity": "Unrelated Bakery LLC (CIK 2)", "cik": "2", "adsh": "0000000002-26-000001", "filed": "2026-12-15", "where": ""},
            {"entity": "Robotics Growth Fund LP (CIK 3)", "cik": "3", "adsh": "0000000003-26-000001", "filed": "2026-12-15", "where": ""}]
    monkeypatch.setattr(f, "search", lambda term, start, end, size=40: hits)
    monkeypatch.setattr(f, "fetch_filing", lambda cik, adsh: f.parse_form_d(FORM_D))
    out = f.scan_form_d(terms=["robotics"], today=datetime(2026, 12, 22))
    assert [c.name for c in out] == ["Acme Robotics"]
    assert "$9.5M sold" in out[0].description and out[0].source == "sec_form_d"
    assert out[0].source_url.endswith("/1/000000000126000001/")


def test_tracked_form_d_is_held_not_applied(monkeypatch, tmp_path):
    from datetime import datetime
    from agents.scout.sources import sec_form_d as f
    from agents.scout import filings
    monkeypatch.setattr(f, "search", lambda term, start, end, size=10: [
        {"entity": "Acme Robotics, Inc. (CIK 1)", "cik": "1", "adsh": "0000000001-26-000001", "filed": "2026-12-15", "where": ""}])
    monkeypatch.setattr(f, "fetch_filing", lambda cik, adsh: f.parse_form_d(FORM_D))
    companies = [{"name": "Acme Robotics", "geo": "Austin, US", "status": "tracking", "aliases": []},
                 {"name": "Londoner", "geo": "London, UK", "status": "tracking", "aliases": []}]
    signals = f.tracked_filings(companies, today=datetime(2026, 12, 22))
    assert len(signals) == 1 and signals[0]["company"] == "Acme Robotics"
    assert signals[0]["change"]["amount"] == "$9.5M" and signals[0]["change"]["date"] == "2026-12"
    path = tmp_path / "review.json"
    path.write_text("[]")
    assert filings.hold(signals, path) == 1
    assert filings.hold(signals, path) == 0   # the same filing is never held twice


def test_portfolio_diff_baseline_then_new(tmp_path):
    from agents.scout.sources import portfolio_pages as p
    page = [{"name": "Fund", "url": "https://fund.example/portfolio"}]
    link = lambda d, t: f'<a class="x" href="https://www.{d}/">{t}</a>'
    base = "".join(link(f"co{i}.com", f"Co {i}") for i in range(6)) + '<a href="https://linkedin.com/company/fund">LinkedIn</a>' \
           + '<a href="https://fund.example/team">Team</a>'
    state = tmp_path / "portfolios.json"
    assert p.scan_portfolios(page, state, today="2026-12-15", fetch=lambda u: base) == []
    leads = p.scan_portfolios(page, state, today="2026-12-22", fetch=lambda u: base + link("newco.co.uk", "<span>NewCo</span>"))
    assert [(c.name, c.url) for c in leads] == [("NewCo", "https://newco.co.uk")]
    assert "2026-12-15" in leads[0].description
    redesign = "".join(link(f"other{i}.io", f"O{i}") for i in range(20))
    assert p.scan_portfolios(page, state, today="2026-12-29", fetch=lambda u: redesign) == []
    assert p.site("https://www.foo.co.uk/x") == "foo.co.uk"


def test_join_needs_the_evaluators_own_track_when_required(sandbox):
    from types import SimpleNamespace as NS
    from agents.scout import scout
    from shared.models import Action
    from shared import tracker
    config = {"thesis": {"sectors": [{"id": "media", "name": "Media, music and film", "short": "Media", "description": "voice music video film"}]},
              "scout": {"auto_add": True, "add_threshold": 6.2, "max_add": 2, "require_track": True}}
    mk = lambda name, score, action: NS(name=name, url=None, vertical="x", description="d", geography=None,
                                        evaluation=NS(composite_score=score, one_liner="d", sector="media", action=action))
    before = len(tracker.load())
    added = scout.join_map([mk("Watched", 6.9, Action.WATCH), mk("Tracked", 6.4, Action.TRACK), mk("Low", 6.0, Action.TRACK)],
                           [], config, "2026-12-29")
    assert [a["company"] for a in added] == ["Tracked"]
    assert len(tracker.load()) == before + 1


def test_published_data_carries_calls_and_the_bar(monkeypatch, tmp_path):
    from pathlib import Path
    from shared import publish
    real = Path(__file__).resolve().parents[1] / "data"
    monkeypatch.setattr(publish, "DATA", real)       # the repo's own ledger, whatever an earlier test pointed at
    monkeypatch.setattr(publish, "OUT", tmp_path / "observatory.json")
    out = publish.build()
    assert out["scout"]["addThreshold"] == 6.2 and out["scout"]["requireTrack"] is False
    assert [c["id"] for c in out["calls"]][:1] == ["wexler-memo"]
    for c in out["calls"]:
        assert c["status"] in ("open", "early support", "played out", "wrong") and c["caveat"]
        assert c["outcome"] is None or c["outcome"]["source"]


def test_research_prose_never_becomes_a_place():
    from agents.scout.scout import _short_place
    assert _short_place("HQ London, UK. Key markets: UK defence and government; expansion into Europe") == "London, UK"
    assert _short_place("Berlin, DE") == "Berlin, DE"
    assert _short_place("Operates across many allied nations, with offices planned in several of them over five years") is None
    assert _short_place(None) is None


# ---- 23 Dec 2026: mini-memos ----

def test_memo_is_written_from_the_record_and_held_until_reviewed(sandbox, monkeypatch):
    from agents.memo import memo
    from shared import tracker, publish
    from shared.config_loader import load_config
    config = load_config()
    config["memos"] = {"enabled": True, "show_scores": False, "by_hand": ["Hand Written Co"]}
    companies = tracker.load()
    first = next(c for c in companies if c.get("status") != "exited")
    monkeypatch.setattr(memo, "MEMOS", sandbox / "memos")
    seen = {}

    class Fake:
        def complete_json(self, task_type, system, prompt, max_tokens=0):
            seen["task"], seen["system"], seen["prompt"] = task_type, system, prompt
            return {"permission": "A certificate.  It holds one.", "fit": "It sells where permission is the gate.",
                    "moat": "Regulatory or approval", "must_be_true": ["a", "b", "c", "d"], "questions": ["q"],
                    "acquirers": "An incumbent platform.", "scores": {"thesis_fit": 9}}

    counts = memo.run(only=first["name"], config=config, client=Fake())
    assert counts["written"] == 1 and seen["task"] == "memo"
    assert "State no figure" in seen["system"] and '"scores"' not in seen["system"]
    assert first["name"] in seen["prompt"] and "http" not in seen["prompt"]      # sources are not fed back as text
    m = json.loads((sandbox / "memos" / f"{memo.slug(first['name'])}.json").read_text())
    assert m["reviewed"] is False and m["moat"] == "regulatory or approval" and len(m["mustBeTrue"]) == 3
    assert "scores" not in m and m["permission"] == "A certificate. It holds one."
    # unchanged record: not rewritten
    assert memo.run(only=first["name"], config=config, client=Fake())["current"] == 1
    # unpublished until reviewed
    monkeypatch.setattr(publish, "DATA", sandbox)
    assert publish._memos(config, set()) == {}
    m["reviewed"] = True
    (sandbox / "memos" / f"{m['slug']}.json").write_text(json.dumps(m))
    assert list(publish._memos(config, set())) == [m["slug"]]


def test_memo_slug_and_by_hand():
    from agents.memo import memo
    assert memo.slug("Orca.AI") == "orca-ai" and memo.slug("Model ML") == "model-ml"
    from shared.config_loader import load_config
    by_hand = load_config()["memos"]["by_hand"]
    assert "Mercor" in by_hand and len(by_hand) == len(set(by_hand))


def test_memo_rules_allow_ordinary_words():
    from agents.memo.memo import BANNED
    assert not BANNED.search("Record labels licence the model; the public record shows three.")
    assert BANNED.search("The RECORD shows no contracts.")
    assert BANNED.search("It sits outside the fund's focus.")


class _SecondSource:
    """Stands in for the model: hands back the pages it is told to, one per search, and records what it was asked."""
    def __init__(self, answers):
        self.answers, self.prompts = list(answers), []

    def search(self, prompt, task_type="refresh", system=""):
        import json as _j
        self.prompts.append(prompt)
        a = self.answers.pop(0)
        return _j.dumps(a), [{"url": (a.get("change") or {}).get("source", ""), "cited_text": ""}]


def test_second_source_rescues_an_unreadable_page():
    from agents.refresh.refresh import recover
    co = {"name": "Acme Robotics", "description": "robots"}
    ch = {"kind": "round", "round": "Series B", "amount": "$40M", "date": "2026-12", "source": "https://paywalled.example/a"}
    pages = {"https://acme.example/news": "Acme Robotics has raised $40M in a Series B round."}
    client = _SecondSource([{"found": True, "change": {"kind": "round", "amount": "$40M", "source": "https://acme.example/news"}}])
    fixed, why, tried = recover(client, co, ch, "source could not be read and the search retrieved nothing from it", fetch=pages.get)
    assert fixed and fixed["source"] == "https://acme.example/news" and fixed["round"] == "Series B"
    assert tried == ["https://paywalled.example/a", "https://acme.example/news"]


def test_second_source_is_checked_bounded_and_told_what_failed():
    from agents.refresh.refresh import recover
    co = {"name": "Acme Robotics", "description": "robots"}
    ch = {"kind": "round", "amount": "$40M", "source": "https://paywalled.example/a"}
    pages = {"https://blog.example/1": "Robotics funding hit $40M somewhere.", "https://blog.example/2": "Nothing about it."}
    client = _SecondSource([{"found": True, "change": {"kind": "round", "amount": "$40M", "source": f"https://blog.example/{i}"}} for i in (1, 2, 3)])
    fixed, why, tried = recover(client, co, ch, "source could not be read", fetch=pages.get, attempts=2)
    assert fixed is None and len(client.prompts) == 2            # two tries, then stop
    assert "https://blog.example/1" in client.prompts[1]           # the second try knows what already failed
    assert len(tried) == 3


def test_second_source_stops_when_nothing_new_and_skips_other_failures():
    from agents.refresh.refresh import recover
    co = {"name": "Acme Robotics"}
    ch = {"kind": "round", "amount": "$40M", "source": "https://a.example/x"}
    client = _SecondSource([{"found": True, "change": {"source": "https://a.example/x"}}, {"found": True, "change": {"source": "https://b.example"}}])
    assert recover(client, co, ch, "source could not be read", fetch=lambda u: None)[0] is None and len(client.prompts) == 1
    assert recover(client, co, ch, "older than the round already recorded; check by hand", fetch=lambda u: None)[0] is None and len(client.prompts) == 1


def test_recheck_applies_what_passes_and_keeps_the_edition(sandbox):
    import json as _j
    from agents.refresh import refresh
    from shared import tracker
    cos = tracker.load()
    c = next(x for x in cos if x.get("status") not in ("exited", "shut_down"))
    held = [{"date": "2026-12-01", "company": c["name"], "reason": "source could not be read and the search retrieved nothing from it",
             "change": {"kind": "round", "round": "Series Z", "amount": "$987M", "date": "2027-01", "source": "https://paywalled.example/a"}},
            {"date": "2026-12-01", "company": c["name"], "reason": "the source does not state this change next to the company's name",
             "change": {"kind": "round", "round": "Series Y", "amount": "$1M", "date": "2027-01", "source": "https://x.example/b"}}]
    refresh.REVIEW_PATH.write_text(_j.dumps(held))
    run_path = tracker.DATA / "last_run.json"
    run_path.write_text(_j.dumps({"date": "2026-12-21", "kind": "weekly", "checked": 5, "applied": [{"company": "Kept"}], "held": 2, "note": "by hand"}))
    pages = {"https://news.example/z": f"{c['name']} has raised $987M in a Series Z round."}
    client = _SecondSource([{"found": True, "change": {"kind": "round", "amount": "$987M", "source": "https://news.example/z"}}, {"found": False}])
    out = refresh.run_recheck(config={"refresh": {}}, client=client, fetch=pages.get)
    assert len(out["applied"]) == 1 and out["held"] == 1
    run = _j.loads(run_path.read_text())
    assert run["applied"][0] == {"company": "Kept"} and len(run["applied"]) == 2 and run["note"] == "by hand" and run["held"] == 1
    left = _j.loads(refresh.REVIEW_PATH.read_text())
    assert left[0]["status"] == "exhausted" and left[0]["change"]["amount"] == "$1M"
    assert next(x for x in tracker.load() if x["name"] == c["name"])["lastRound"]["amount"] == "$987M"


def test_scout_ledger_has_outcomes_and_no_scores(tmp_path, monkeypatch):
    import json as _j
    from types import SimpleNamespace as NS
    from agents.scout import scout
    monkeypatch.setattr(scout, "DECISIONS_PATH", tmp_path / "decisions.json")
    evs = [NS(company_name=n, composite_score=5.1) for n in ("Alpha", "Beta", "Gamma")]
    scout._save_decisions("2026-12-28", evs, joined={"alpha"}, radar={"alpha", "beta"}, config={})
    rows = _j.loads((tmp_path / "decisions.json").read_text())
    assert [r["outcome"] for r in rows] == ["joined", "radar", "passed"]
    assert all("score" not in r and r["brief"].endswith("scout_2026-12-28.md") for r in rows)


def test_a_later_closing_adds_to_the_record_and_replaces_nothing():
    from agents.refresh.refresh import apply
    c = {"name": "Tekever", "raised": "$580M", "raisedUsdM": 580, "raisedBasis": "latest_round", "stage": "Series D", "note": "First close of a $580M Series D.",
         "lastRound": {"round": "Series D", "amount": "$580M", "date": "2026-09"}, "sources": []}
    e = apply(c, {"kind": "round", "round": "Series D (new closing)", "amount": "$15M", "date": "2026-11", "source": "https://s"}, "2026-12-23")
    assert c["raised"] == "$580M" and c["lastRound"]["amount"] == "$580M" and "later closing" in c["note"] and "https://s" in c["sources"]
    assert "added $15M" in e["headline"]


def test_a_new_round_on_a_sourced_total_gives_a_marked_sum_and_no_placeholder_round():
    from agents.refresh.refresh import apply
    c = {"name": "PI", "raised": "$1.07B", "raisedUsdM": 1070.0, "raisedBasis": "total", "stage": "Series B",
         "lastRound": {"round": "Series B", "amount": "$600M", "date": "2025-11"}, "sources": []}
    e = apply(c, {"kind": "round", "round": "Not stated", "amount": "$1.5B", "date": "2026-12", "source": "https://s"}, "2026-12-23")
    assert c["raised"] == "$2.57B" and c["raisedBasis"] == "estimate" and c["lastRound"]["round"] == ""
    assert "Not stated" not in e["headline"]
