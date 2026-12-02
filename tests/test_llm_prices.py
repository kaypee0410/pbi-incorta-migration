"""pbi_insights/llm/prices.py: rates, the long-prompt rate card, the estimate's upper bound, the limit, the meter."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from pbi_insights.llm import prices


def test_rates_per_million_tokens():
    # Claude Haiku 5.5 up to 100K prompt tokens: $0.10 in, $0.50 out per million
    assert prices.call_cost("claude-haiku-5-5", input_tokens=100_000) == pytest.approx(0.01)
    assert prices.call_cost("claude-haiku-5-5", output_tokens=1_000_000) == pytest.approx(0.50)   # output: no tier
    assert prices.call_cost("claude-haiku-5-5", cache_write=100_000) == pytest.approx(0.0125)    # 1.25x input
    assert prices.call_cost("claude-haiku-5-5", cache_read=50_000) == pytest.approx(0.0005)      # 0.1x input
    assert prices.call_cost("claude-sonnet-5-5", input_tokens=1_000_000, output_tokens=1_000_000) == pytest.approx(12.0)
    assert prices.call_cost("claude-sonnet-5-5", cache_read=1_000_000) == pytest.approx(0.10)


def test_haiku_long_prompt_rate_card():
    short = prices.call_cost("claude-haiku-5-5", input_tokens=100_000, output_tokens=1000)
    long = prices.call_cost("claude-haiku-5-5", input_tokens=100_001, output_tokens=1000)
    assert short == pytest.approx((100_000 * 0.10 + 1000 * 0.50) / 1e6)
    assert long == pytest.approx((100_001 * 0.50 + 1000 * 2.50) / 1e6)
    # the prompt length counts cache reads and writes too
    mixed = prices.call_cost("claude-haiku-5-5", input_tokens=10, cache_read=100_000)
    assert mixed == pytest.approx((10 * 0.50 + 100_000 * 0.05) / 1e6)


def test_estimate_is_an_upper_bound():
    # 3,000 system characters (priced as a cache write), 300 prompt characters, 1,000 output tokens
    est = prices.estimate("claude-haiku-5-5", [(3000, 300, 1000)] * 2)
    one = prices.call_cost("claude-haiku-5-5", input_tokens=101, output_tokens=1000, cache_write=1001)
    assert est == pytest.approx(2 * one)
    real = prices.call_cost("claude-haiku-5-5", input_tokens=75, output_tokens=400, cache_write=750)  # ~4 chars/token
    assert est > 2 * real


def test_unknown_model_and_the_limit(monkeypatch):
    with pytest.raises(prices.PriceError, match="no price for model 'claude-unknown'"):
        prices.price("claude-unknown")
    assert prices.max_cost() == 0.10
    monkeypatch.setenv("LLM_MAX_COST_USD", "0.25")
    assert prices.max_cost() == 0.25
    monkeypatch.setenv("LLM_MAX_COST_USD", "ten")
    with pytest.raises(prices.PriceError, match="LLM_MAX_COST_USD"):
        prices.max_cost()


def test_meter():
    m = prices.Meter()
    m.add("claude-haiku-5-5", SimpleNamespace(input_tokens=100, output_tokens=50, cache_creation_input_tokens=2000,
                                              cache_read_input_tokens=0))
    m.add("claude-haiku-5-5", {"input_tokens": 100, "output_tokens": 40, "cache_read_input_tokens": 2000})
    m.hit()
    d = m.as_dict()
    assert (d["calls"], d["from_cache"], d["input_tokens"], d["output_tokens"]) == (3, 1, 200, 90)
    assert (d["cache_write_tokens"], d["cache_read_tokens"]) == (2000, 2000)
    assert d["cost_usd"] == pytest.approx((200 * 0.10 + 90 * 0.50 + 2000 * 0.125 + 2000 * 0.01) / 1e6, abs=1e-6)
    assert "1 from the answer cache" in m.line() and m.line().startswith("actual cost $")
