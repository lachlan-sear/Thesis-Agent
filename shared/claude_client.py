"""
Model client with routing, for three providers.

    THESIS_PROVIDER = anthropic | openai | openrouter
    (if unset: whichever of ANTHROPIC_API_KEY, OPENAI_API_KEY, OPENROUTER_API_KEY is set, in that order)

Bulk, structured work goes to the fast model; synthesis goes to the deep one.
Pin either with THESIS_MODEL_FAST / THESIS_MODEL_DEEP.

Every provider's search returns (text, citations). A citation's "cited_text" is
only ever text taken from the source page (Anthropic's search quotes, or
OpenRouter's page excerpt when it returns one), never the model's own sentence, so the source
check can't be satisfied by the model quoting itself.
"""

import atexit
import datetime
import json
import os
import urllib.request
from collections import defaultdict
from typing import Optional

DEFAULT_MODELS = {
    "anthropic": ("claude-haiku-5-5", "claude-sonnet-5-5"),
    "openai": ("gpt-5-mini", "gpt-5"),
    "openrouter": ("anthropic/claude-sonnet-4.5", "anthropic/claude-opus-4.1"),
}


def provider() -> str:
    p = (os.environ.get("THESIS_PROVIDER") or "").strip().lower()
    if p:
        return p
    for name, key in (("anthropic", "ANTHROPIC_API_KEY"), ("openai", "OPENAI_API_KEY"), ("openrouter", "OPENROUTER_API_KEY")):
        if os.environ.get(key):
            return name
    return "anthropic"


_fast, _deep = DEFAULT_MODELS.get(provider(), DEFAULT_MODELS["anthropic"])
FAST = os.environ.get("THESIS_MODEL_FAST") or _fast  # an empty repo variable means "use the default"
DEEP = os.environ.get("THESIS_MODEL_DEEP") or _deep

MODELS = {
    "evaluate": FAST,     # bulk scoring, structured output
    "enrich": FAST,       # research
    "audit": FAST,        # staleness and simple checks
    "refresh": FAST,      # weekly company refresh (web search)
    "synthesise": DEEP,   # trend synthesis, brief writing
    "promote": DEEP,      # calibrated recommendations
    "memo": DEEP,         # one short memo per company, from its sourced record
}

# ── Usage meter ──────────────────────────────────────────────────────────────
# USD per million tokens (input, output), and per web search. Anthropic's list
# prices, Nov 2026; anything not listed is costed at Sonnet's rate.
PRICES = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-opus-5-5": (4.0, 20.0),
    "gpt-5-mini": (0.25, 2.0),
    "gpt-5": (1.25, 10.0),
}
SEARCH_PRICE = 0.01
USAGE: dict = defaultdict(lambda: {"calls": 0, "input": 0, "output": 0, "cache_write": 0, "cache_read": 0, "searches": 0})
# A hard ceiling per run. Once spent, every further model call raises
# BudgetExceeded: the stage stops and the run publishes what it has.
BUDGET_USD = float(os.environ.get("THESIS_BUDGET_USD") or 5)


class BudgetExceeded(RuntimeError):
    pass


def _cost(model: str, u: dict) -> float:
    pin, pout = PRICES.get(model.split("/")[-1], PRICES["claude-sonnet-5-5"])
    return ((u["input"] + 1.25 * u["cache_write"] + 0.1 * u["cache_read"]) / 1e6 * pin
            + u["output"] / 1e6 * pout + u["searches"] * SEARCH_PRICE)


def _earlier_in_this_run() -> float:
    """Spend already recorded by an earlier step of the same GitHub run (the refresh, before the scout)."""
    run = os.environ.get("GITHUB_RUN_ID")
    path = f"data/usage/{datetime.date.today().isoformat()}.json"
    try:
        prev = json.load(open(path))
        return float(prev.get("usd", 0)) if run and prev.get("run") == run else 0.0
    except Exception:
        return 0.0


PRIOR_USD = _earlier_in_this_run()


def spent() -> float:
    return PRIOR_USD + sum(_cost(k.split("|", 1)[1], u) for k, u in USAGE.items())


def _guard():
    if spent() >= BUDGET_USD:
        raise BudgetExceeded(f"run budget of ${BUDGET_USD:.2f} reached")


def _meter(task_type: str, model: str, inp: int, out: int, searches: int = 0,
           cache_write: int = 0, cache_read: int = 0):
    u = USAGE[f"{task_type}|{model}"]
    u["calls"] += 1
    u["input"] += inp or 0
    u["output"] += out or 0
    u["cache_write"] += cache_write or 0
    u["cache_read"] += cache_read or 0
    u["searches"] += searches or 0


def usage_report() -> dict:
    rows, total = [], 0.0
    for key, u in sorted(USAGE.items()):
        task, model = key.split("|", 1)
        cost = _cost(model, u)
        total += cost
        rows.append({"task": task, "model": model, **u, "usd": round(cost, 3)})
    return {"date": datetime.date.today().isoformat(), "usd": round(total, 2), "budget": BUDGET_USD, "by_task": rows}


@atexit.register
def _write_usage():
    if not USAGE:
        return
    rep = usage_report()
    rep["run"] = os.environ.get("GITHUB_RUN_ID")
    os.makedirs("data/usage", exist_ok=True)
    path = f"data/usage/{rep['date']}.json"
    prev = json.load(open(path)) if os.path.exists(path) else None
    if prev and PRIOR_USD:  # the refresh step, then the scout step of the same run: add them up
        rep["usd"] = round(rep["usd"] + prev.get("usd", 0), 2)
        rep["by_task"] = prev.get("by_task", []) + rep["by_task"]
    with open(path, "w") as f:
        json.dump(rep, f, indent=2)
    lines = [f"**Model spend this run: ${rep['usd']:.2f}** (ceiling ${BUDGET_USD:.2f})", "", "| Task | Model | Calls | Input | Output | Searches | $ |", "|---|---|---|---|---|---|---|"]
    lines += [f"| {r['task']} | {r['model']} | {r['calls']} | {r['input']:,} | {r['output']:,} | {r['searches']} | {r['usd']:.2f} |" for r in rep["by_task"]]
    print("\n".join(lines))
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write("\n".join(lines) + "\n")


WEB_SEARCH_TOOL = {"type": "web_search_20250305", "name": "web_search",
                   "max_uses": int(os.environ.get("THESIS_MAX_SEARCHES", "3"))}


def _extract_json(raw: str):
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("\n", 1)[1] if "\n" in cleaned else cleaned[3:]
    if cleaned.endswith("```"):
        cleaned = cleaned[:-3]
    first_brace, first_bracket = cleaned.find("{"), cleaned.find("[")
    if first_brace == -1 and first_bracket == -1:
        raise ValueError(f"No JSON found in response: {cleaned[:200]}")
    if first_bracket == -1 or (first_brace != -1 and first_brace < first_bracket):
        cleaned = cleaned[first_brace: cleaned.rfind("}") + 1]
    else:
        cleaned = cleaned[first_bracket: cleaned.rfind("]") + 1]
    return json.loads(cleaned)


class ClaudeClient:
    """Anthropic: Messages API with the web search tool."""

    def __init__(self):
        import anthropic
        self.client = anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY"))

    @staticmethod
    def _system(system: str):
        # The thesis-laden system prompt repeats on every call in a stage: cache it
        # (a cached read costs a tenth of a fresh one).
        return [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]

    @staticmethod
    def _usage(task_type, response, searches=0):
        u = response.usage
        _meter(task_type, MODELS.get(task_type, FAST), u.input_tokens, u.output_tokens, searches,
               getattr(u, "cache_creation_input_tokens", 0) or 0, getattr(u, "cache_read_input_tokens", 0) or 0)

    def complete(self, task_type: str, system: str, prompt: str,
                 max_tokens: int = 4096, temperature: float = 0.3) -> str:
        # Current models think before they answer, and thinking counts toward max_tokens: a tight
        # limit can be used up before the answer starts, which comes back as no text at all.
        # So give room, and if the answer still never started, try once more with a lot more.
        limit = max(max_tokens, 4096)
        text = ""
        for _ in range(2):
            _guard()
            response = self.client.messages.create(
                model=MODELS.get(task_type, FAST),
                max_tokens=limit,
                # No temperature: anthropic 2.x removed it from messages.create, and passing it
                # made every plain completion (triage, radar) fail from that release on.
                system=self._system(system),
                messages=[{"role": "user", "content": prompt}],
            )
            self._usage(task_type, response)
            text = "".join(b.text for b in response.content if getattr(b, "type", "") == "text")
            if text.strip() or getattr(response, "stop_reason", None) != "max_tokens":
                break
            limit = min(limit * 4, 32000)
        return text

    def complete_json(self, task_type: str, system: str, prompt: str, max_tokens: int = 4096):
        return _extract_json(self.complete(task_type, system, prompt, max_tokens))

    def search(self, prompt: str, task_type: str = "enrich",
               system: str = "You are a research analyst. Return concise, factual findings.",
               max_tokens: int = 4096) -> tuple[str, list[dict]]:
        """
        Run a prompt with Claude's web search tool.

        Returns (text, citations). Each citation is {"url", "title", "cited_text"}:
        the passage the search tool itself quoted from that page. Continues a
        paused turn (long searches) once.
        """
        messages = [{"role": "user", "content": prompt}]
        text_parts, citations = [], []
        for _ in range(2):  # one continuation at most: each one re-sends every search result
            _guard()
            response = self.client.messages.create(
                model=MODELS.get(task_type, FAST),
                max_tokens=max_tokens,
                system=self._system(system),
                tools=[WEB_SEARCH_TOOL],
                messages=messages,
            )
            stu = getattr(response.usage, "server_tool_use", None)
            self._usage(task_type, response, getattr(stu, "web_search_requests", 0) if stu else 0)
            for block in response.content:
                if getattr(block, "type", "") != "text":
                    continue
                text_parts.append(block.text)
                for c in getattr(block, "citations", None) or []:
                    url = getattr(c, "url", None)
                    if url:
                        citations.append({
                            "url": url,
                            "title": getattr(c, "title", "") or "",
                            "cited_text": getattr(c, "cited_text", "") or "",
                        })
            if response.stop_reason != "pause_turn":
                break
            messages = messages + [{"role": "assistant", "content": response.content}]
        return "".join(text_parts), citations

    def search_and_summarise(self, query: str, task_type: str = "enrich",
                             system: str = "You are a research analyst. Return concise, factual findings.",
                             prompt_template: Optional[str] = None) -> str:
        """Backwards-compatible wrapper used by Radar, Events and the enricher."""
        text, _ = self.search(prompt_template.replace("{query}", query) if prompt_template else query,
                              task_type=task_type, system=system)
        return text


def _post(url: str, key: str, body: dict, extra: dict | None = None, timeout: int = 180) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST", headers={
        "Authorization": f"Bearer {key}", "Content-Type": "application/json", **(extra or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


class _Shared:
    def complete_json(self, task_type: str, system: str, prompt: str, max_tokens: int = 4096):
        return _extract_json(self.complete(task_type, system, prompt, max_tokens))

    def search_and_summarise(self, query: str, task_type: str = "enrich",
                             system: str = "You are a research analyst. Return concise, factual findings.",
                             prompt_template: Optional[str] = None) -> str:
        text, _ = self.search(prompt_template.replace("{query}", query) if prompt_template else query,
                              task_type=task_type, system=system)
        return text


class OpenAIClient(_Shared):
    """OpenAI: Responses API with its web_search tool. Citations carry URLs only."""
    URL = "https://api.openai.com/v1/responses"

    def __init__(self):
        self.key = os.environ["OPENAI_API_KEY"]

    def _call(self, task_type, system, prompt, tools=None, max_tokens=4096):
        body = {"model": MODELS.get(task_type, FAST), "instructions": system, "input": prompt,
                "max_output_tokens": max_tokens}
        if tools:
            body["tools"] = tools
        _guard()
        out = _post(self.URL, self.key, body)
        u = out.get("usage") or {}
        _meter(task_type, body["model"], u.get("input_tokens", 0), u.get("output_tokens", 0),
               sum(1 for i in out.get("output", []) if i.get("type") == "web_search_call"))
        text, cites = [], []
        for item in out.get("output", []):
            for part in item.get("content", []) or []:
                if part.get("type") == "output_text":
                    text.append(part.get("text", ""))
                    for a in part.get("annotations", []) or []:
                        if a.get("type") == "url_citation" and a.get("url"):
                            cites.append({"url": a["url"], "title": a.get("title", ""), "cited_text": ""})
        return "".join(text), cites

    def complete(self, task_type, system, prompt, max_tokens=4096, temperature=0.3):
        return self._call(task_type, system, prompt, max_tokens=max_tokens)[0]

    def search(self, prompt, task_type="enrich", system="You are a research analyst.", max_tokens=4096):
        return self._call(task_type, system, prompt, tools=[{"type": "web_search"}], max_tokens=max_tokens)


class OpenRouterClient(_Shared):
    """OpenRouter: any model, with the web plugin. Citations carry the page excerpt it retrieved."""
    URL = "https://openrouter.ai/api/v1/chat/completions"

    def __init__(self):
        self.key = os.environ["OPENROUTER_API_KEY"]

    def _call(self, task_type, system, prompt, web=False, max_tokens=4096, temperature=0.3):
        body = {"model": MODELS.get(task_type, FAST), "max_tokens": max_tokens, "temperature": temperature,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}]}
        if web:
            body["plugins"] = [{"id": "web", "max_results": 5}]
        _guard()
        out = _post(self.URL, self.key, body, {"X-Title": "thesis-agent"})
        u = out.get("usage") or {}
        _meter(task_type, body["model"], u.get("prompt_tokens", 0), u.get("completion_tokens", 0), 1 if web else 0)
        msg = (out.get("choices") or [{}])[0].get("message", {})
        cites = []
        for a in msg.get("annotations", []) or []:
            c = a.get("url_citation") or {}
            if c.get("url"):
                cites.append({"url": c["url"], "title": c.get("title", ""), "cited_text": c.get("content", "") or ""})
        return msg.get("content") or "", cites

    def complete(self, task_type, system, prompt, max_tokens=4096, temperature=0.3):
        return self._call(task_type, system, prompt, max_tokens=max_tokens, temperature=temperature)[0]

    def search(self, prompt, task_type="enrich", system="You are a research analyst.", max_tokens=4096):
        return self._call(task_type, system, prompt, web=True, max_tokens=max_tokens)


def get_client():
    return {"anthropic": ClaudeClient, "openai": OpenAIClient, "openrouter": OpenRouterClient}[provider()]()
