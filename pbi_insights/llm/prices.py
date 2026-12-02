"""Claude API prices and the cost guard of the LLM passes.

    price(model)                     the rates of a model (USD per million tokens); PriceError when unknown
    estimate(model, calls)           an upper bound of what a list of calls costs, before sending them
    Meter                            adds up the real cost from each response's usage
    max_cost()                       LLM_MAX_COST_USD from the environment (default 0.10)

Rates, USD per million tokens, from the Claude API pricing (as of 2026-11; check the pricing page before relying on
them for a budget). Cache writes are the 5-minute TTL rate (1.25x input), cache reads 0.1x input on Claude Haiku 5.5
and 0.05x on Claude Sonnet 5.5. Claude Haiku 5.5 has a second rate card for prompts over 100K tokens; the prompt
length of a call is its input + cache-write + cache-read tokens.

The estimate is deliberately high so the guard errs on the side of stopping: tokens = characters / 3 (names and
JSON tokenise more densely than prose), every system prompt priced as a cache write (no cache reads counted), every
call's output at its max_tokens (thinking included), and no credit for answers already in the disk cache.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

PRICES: dict[str, dict] = {
    "claude-haiku-5-5": {"input": 0.10, "output": 0.50, "cache_write": 0.125, "cache_read": 0.01,
                         "long": {"above": 100_000, "input": 0.50, "output": 2.50, "cache_write": 0.625,
                                  "cache_read": 0.05}},
    "claude-sonnet-5-5": {"input": 2.00, "output": 10.00, "cache_write": 2.50, "cache_read": 0.10},
}
CHARS_PER_TOKEN = 3.0
DEFAULT_MAX_COST = 0.10


class PriceError(RuntimeError):
    """No price for the model: the guard cannot estimate, so nothing is sent."""


def price(model: str) -> dict:
    try:
        return PRICES[model]
    except KeyError:
        raise PriceError(f"no price for model {model!r} in pbi_insights/llm/prices.py: add it before using it") from None


def _rates(model: str, prompt_tokens: int) -> dict:
    p = price(model)
    long = p.get("long")
    return long if long and prompt_tokens > long["above"] else p


def call_cost(model: str, input_tokens: int = 0, output_tokens: int = 0, cache_write: int = 0,
              cache_read: int = 0) -> float:
    r = _rates(model, input_tokens + cache_write + cache_read)
    return (input_tokens * r["input"] + output_tokens * r["output"] + cache_write * r["cache_write"]
            + cache_read * r["cache_read"]) / 1_000_000


def tokens(chars: int) -> int:
    return int(chars / CHARS_PER_TOKEN) + 1


def estimate(model: str, calls: list[tuple[int, int, int]]) -> float:
    """Upper bound in USD for calls given as (system characters, user prompt characters, max_tokens)."""
    return sum(call_cost(model, input_tokens=tokens(user), output_tokens=max_out, cache_write=tokens(system))
               for system, user, max_out in calls)


def max_cost() -> float:
    raw = (os.getenv("LLM_MAX_COST_USD") or "").strip()
    try:
        return float(raw) if raw else DEFAULT_MAX_COST
    except ValueError:
        raise PriceError(f"LLM_MAX_COST_USD must be a number of dollars, not {raw!r}") from None


@dataclass
class Meter:
    """Real cost of a pass, from the usage of each response (cache hits cost nothing)."""
    calls: int = 0
    cache_hits: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    cost_usd: float = 0.0
    models: list[str] = field(default_factory=list)

    def add(self, model: str, usage: Any) -> None:
        self.calls += 1
        if model not in self.models:
            self.models.append(model)
        get = (lambda k: int(usage.get(k) or 0)) if isinstance(usage, dict) else (lambda k: int(getattr(usage, k, 0) or 0))
        i, o = get("input_tokens"), get("output_tokens")
        w, r = get("cache_creation_input_tokens"), get("cache_read_input_tokens")
        self.input_tokens += i
        self.output_tokens += o
        self.cache_write_tokens += w
        self.cache_read_tokens += r
        self.cost_usd += call_cost(model, i, o, w, r)

    def hit(self) -> None:
        self.calls += 1
        self.cache_hits += 1

    def as_dict(self) -> dict:
        return {"calls": self.calls, "from_cache": self.cache_hits, "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens, "cache_write_tokens": self.cache_write_tokens,
                "cache_read_tokens": self.cache_read_tokens, "cost_usd": round(self.cost_usd, 6),
                "models": self.models}

    def line(self) -> str:
        return (f"actual cost ${self.cost_usd:.4f} ({self.calls} call(s), {self.cache_hits} from the answer cache, "
                f"{self.input_tokens + self.cache_write_tokens + self.cache_read_tokens:,} input and "
                f"{self.output_tokens:,} output tokens)")
