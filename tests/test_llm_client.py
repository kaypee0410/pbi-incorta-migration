"""pbi_insights/llm/client.py with the anthropic SDK replaced by a fake module: no network, no real key, and the
tests pass whether or not the real package is installed."""
from __future__ import annotations

import json
import logging
import re
import sys
import types
from types import SimpleNamespace

import pytest

from pbi_insights.llm import client as llm

SYSTEM = "SHARED-CONTEXT-MARK " * 50
PROMPT = "QUESTION-MARK-4411"
ANSWER_TEXT = "ANSWER-MARK-4412"
KEY = "sk-ant-KEYMARK-4413"
SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"],
          "additionalProperties": False}


# ------------------------------------------------------------------------------------------------ fake SDK
class APIStatusError(Exception):
    def __init__(self, status_code: int, headers: dict | None = None, type: str | None = None):  # noqa: A002
        super().__init__(f"{status_code} error echoing {PROMPT}")          # an SDK message may echo the request
        self.status_code = status_code
        self.request_id = f"req_{status_code}"
        self.response = SimpleNamespace(headers=headers or {})
        self.type = type                                                    # the API's error type, as in the SDK


class RateLimitError(APIStatusError):
    pass


class InternalServerError(APIStatusError):
    pass


class OverloadedError(InternalServerError):
    pass


class BadRequestError(APIStatusError):
    pass


class APIConnectionError(Exception):                     # no HTTP response: no status code, no headers
    def __init__(self):
        super().__init__(f"connection failed while sending {PROMPT}")


class APITimeoutError(APIConnectionError):
    pass


def response(text: str = json.dumps({"answer": ANSWER_TEXT}), stop: str = "end_turn", category=None):
    return SimpleNamespace(
        model=None, stop_reason=stop,                    # model None: the fake client fills in the requested one
        stop_details=SimpleNamespace(category=category) if stop == "refusal" else None,
        content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=text)],
        usage=SimpleNamespace(input_tokens=10, cache_read_input_tokens=900, cache_creation_input_tokens=0,
                              output_tokens=5))


class FakeSDK:
    """Stands in for the anthropic module: records clients and requests, replays scripted outcomes."""

    def __init__(self):
        self.outcomes: list = []
        self.requests: list[dict] = []
        self.clients: list[dict] = []
        self.module = types.ModuleType("anthropic")
        for cls in (APIStatusError, RateLimitError, InternalServerError, OverloadedError, BadRequestError,
                    APIConnectionError, APITimeoutError):
            setattr(self.module, cls.__name__, cls)
        self.module.Anthropic = self._make_client

    def _make_client(self, **kwargs):
        self.clients.append(kwargs)

        def create(**request):
            self.requests.append(request)
            outcome = self.outcomes.pop(0) if self.outcomes else response()
            if isinstance(outcome, Exception):
                raise outcome
            outcome.model = outcome.model or request["model"]
            return outcome
        return SimpleNamespace(messages=SimpleNamespace(create=create))      # no beta namespace: never used


@pytest.fixture()
def sdk(monkeypatch, tmp_path):
    fake = FakeSDK()
    monkeypatch.setitem(sys.modules, "anthropic", fake.module)
    monkeypatch.setattr(llm, "_load_env", lambda: None)          # never read the developer's real .env
    monkeypatch.setattr(llm, "_sleep", lambda s: fake.__dict__.setdefault("sleeps", []).append(s))
    monkeypatch.setenv("PBI_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    return fake


# ------------------------------------------------------------------------------------------------ tests
def test_off_by_default_and_with_none(monkeypatch, tmp_path):
    monkeypatch.setattr(llm, "_load_env", lambda: None)
    monkeypatch.setenv("PBI_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setitem(sys.modules, "anthropic", None)         # importing it would raise ImportError
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    assert llm.complete_json(SYSTEM, PROMPT, SCHEMA) is None
    monkeypatch.setenv("LLM_PROVIDER", "none")
    assert llm.complete_json(SYSTEM, PROMPT, SCHEMA) is None and not llm.enabled()
    assert not (tmp_path / ".llm_cache").exists()


def test_unknown_provider_is_an_error(sdk, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    with pytest.raises(llm.LLMError, match="LLM_PROVIDER"):
        llm.complete_json(SYSTEM, PROMPT, SCHEMA)


def test_request_shape(sdk):
    assert llm.complete_json(SYSTEM, PROMPT, SCHEMA) == {"answer": ANSWER_TEXT}
    assert sdk.clients == [{"api_key": KEY, "max_retries": 0}]
    [req] = sdk.requests
    assert req["model"] == "claude-haiku-5-5" and req["max_tokens"] == llm.MAX_TOKENS
    assert req["system"] == [{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}]
    assert req["messages"] == [{"role": "user", "content": PROMPT}]
    assert req["output_config"] == {"format": {"type": "json_schema", "schema": SCHEMA}}
    assert not {"betas", "fallbacks", "temperature", "top_p", "top_k", "thinking"} & set(req)


def test_model_from_env(sdk, monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "claude-opus-5-5")
    llm.complete_json(SYSTEM, PROMPT, SCHEMA)
    assert sdk.requests[0]["model"] == "claude-opus-5-5"


def test_disk_cache_key(sdk, monkeypatch, tmp_path):
    first = llm.complete_json(SYSTEM, PROMPT, SCHEMA)
    assert llm.complete_json(SYSTEM, PROMPT, SCHEMA) == first and len(sdk.requests) == 1      # served from disk
    llm.complete_json(SYSTEM, PROMPT, SCHEMA, prompt_version="2")                             # new version
    llm.complete_json(SYSTEM + "x", PROMPT, SCHEMA)                                           # new system
    llm.complete_json(SYSTEM, PROMPT + "x", SCHEMA)                                           # new prompt
    monkeypatch.setenv("LLM_MODEL", "claude-opus-5-5")
    llm.complete_json(SYSTEM, PROMPT, SCHEMA)                                                 # new model
    assert len(sdk.requests) == 5
    files = list((tmp_path / ".llm_cache").glob("*.json"))
    assert len(files) == 5
    for f in files:                                    # the cache keeps answers only: no prompt, context or key
        text = f.read_text(encoding="utf-8")
        assert PROMPT not in text and "SHARED-CONTEXT-MARK" not in text and KEY not in text
    llm.complete_json(SYSTEM, PROMPT, SCHEMA, use_cache=False)
    assert len(sdk.requests) == 6


def test_max_tokens_per_call_is_capped(sdk):
    llm.complete_json(SYSTEM, PROMPT, SCHEMA, max_tokens=4500, use_cache=False)
    llm.complete_json(SYSTEM, PROMPT, SCHEMA, max_tokens=99_999, use_cache=False)
    assert [r["max_tokens"] for r in sdk.requests] == [4500, llm.MAX_TOKENS]
    sdk.outcomes = [response(stop="max_tokens")]
    with pytest.raises(llm.LLMError, match="max_tokens=4500"):
        llm.complete_json(SYSTEM, PROMPT, SCHEMA, max_tokens=4500, use_cache=False)


def test_meter_counts_billed_calls_and_cache_hits(sdk):
    from pbi_insights.llm.prices import Meter, call_cost
    meter = Meter()
    llm.complete_json(SYSTEM, PROMPT, SCHEMA, meter=meter)                      # billed
    llm.complete_json(SYSTEM, PROMPT, SCHEMA, meter=meter)                      # from the disk cache: free
    sdk.outcomes = [response(stop="refusal")]
    with pytest.raises(llm.LLMRefused):
        llm.complete_json(SYSTEM, PROMPT + "x", SCHEMA, meter=meter)            # refused, still billed
    one = call_cost("claude-haiku-5-5", input_tokens=10, output_tokens=5, cache_read=900)
    assert meter.as_dict() | {"cost_usd": None} == {
        "calls": 3, "from_cache": 1, "input_tokens": 20, "output_tokens": 10, "cache_write_tokens": 0,
        "cache_read_tokens": 1800, "cost_usd": None, "models": ["claude-haiku-5-5"]}
    assert meter.cost_usd == pytest.approx(2 * one)


def test_effort_is_sent_and_part_of_the_cache_key(sdk):
    llm.complete_json(SYSTEM, PROMPT, SCHEMA, effort="medium")
    assert sdk.requests[0]["output_config"] == {"format": {"type": "json_schema", "schema": SCHEMA},
                                                "effort": "medium"}
    llm.complete_json(SYSTEM, PROMPT, SCHEMA, effort="medium")         # cached
    llm.complete_json(SYSTEM, PROMPT, SCHEMA, effort="low")            # another effort: another answer
    llm.complete_json(SYSTEM, PROMPT, SCHEMA)                          # none: the model's default
    assert len(sdk.requests) == 3 and "effort" not in sdk.requests[2]["output_config"]
    assert llm.cache_key(SYSTEM, PROMPT, SCHEMA, "m", "1") == llm.cache_key(SYSTEM, PROMPT, SCHEMA, "m", "1", None)
    with pytest.raises(llm.LLMError, match="effort must be one of"):
        llm.complete_json(SYSTEM, PROMPT, SCHEMA, effort="extreme")


def test_cache_records_the_model_used(sdk, monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_MODEL", "claude-opus-5-5")
    llm.complete_json(SYSTEM, PROMPT, SCHEMA)
    [f] = (tmp_path / ".llm_cache").glob("*.json")
    saved = json.loads(f.read_text(encoding="utf-8"))
    assert saved["model"] == "claude-opus-5-5" and saved["result"] == {"answer": ANSWER_TEXT}


RETRYABLE = [RateLimitError(429), InternalServerError(500), InternalServerError(502), InternalServerError(503),
             InternalServerError(504), OverloadedError(529), APIConnectionError(), APITimeoutError()]


@pytest.mark.parametrize("error", RETRYABLE, ids=lambda e: getattr(e, "status_code", type(e).__name__))
def test_retryable_errors_are_retried_twice(sdk, error):
    sdk.outcomes = [error, error, response()]
    assert llm.complete_json(SYSTEM, PROMPT, SCHEMA) == {"answer": ANSWER_TEXT}
    assert len(sdk.requests) == 3 and len(sdk.sleeps) == 2
    assert sdk.sleeps[1] > sdk.sleeps[0]                                   # back-off grows


def test_retry_after_is_honoured(sdk):
    sdk.outcomes = [RateLimitError(429, {"retry-after": "3"}), response()]
    llm.complete_json(SYSTEM, PROMPT, SCHEMA)
    assert sdk.sleeps == [3.0]


def test_gives_up_after_two_retries(sdk):
    sdk.outcomes = [APIConnectionError(), InternalServerError(503), OverloadedError(529), response()]
    with pytest.raises(llm.LLMError, match="3 attempts"):
        llm.complete_json(SYSTEM, PROMPT, SCHEMA)
    assert len(sdk.requests) == 3


@pytest.mark.parametrize("error", [BadRequestError(400), InternalServerError(501)], ids=["400", "501"])
def test_other_errors_are_not_retried(sdk, error):
    sdk.outcomes = [error, response()]
    with pytest.raises(llm.LLMError, match=f"HTTP {error.status_code}"):
        llm.complete_json(SYSTEM, PROMPT, SCHEMA)
    assert len(sdk.requests) == 1


def test_error_type_is_shown_next_to_the_status(sdk):
    sdk.outcomes = [BadRequestError(400, type="invalid_request_error")]
    with pytest.raises(llm.LLMError) as failed:
        llm.complete_json(SYSTEM, PROMPT, SCHEMA)
    assert str(failed.value) == "request failed: BadRequestError, HTTP 400, invalid_request_error, request req_400"
    sdk.outcomes = [OverloadedError(529, type="overloaded_error")] * 3
    with pytest.raises(llm.LLMError, match="HTTP 529, overloaded_error"):
        llm.complete_json(SYSTEM, PROMPT + "z", SCHEMA)


def test_error_type_that_is_not_a_plain_label_is_not_shown(sdk):
    sdk.outcomes = [BadRequestError(400, type=f"bad {PROMPT}")]
    with pytest.raises(llm.LLMError) as failed:
        llm.complete_json(SYSTEM, PROMPT, SCHEMA)
    assert str(failed.value) == "request failed: BadRequestError, HTTP 400, request req_400"


OBJ = {"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"], "additionalProperties": False}


@pytest.mark.parametrize("schema, place", [
    ({}, 'schema: the top level needs "type": "object"'),
    ({"type": "array", "items": OBJ}, 'schema: the top level needs "type": "object"'),
    ([OBJ], "must be a dict, not list"),
    ({"type": "object", "properties": {"x": {"type": "string"}}}, 'schema: an object needs "additionalProperties"'),
    ({**OBJ, "additionalProperties": True}, 'schema: an object needs "additionalProperties"'),
    ({**OBJ, "properties": {"child": {"type": "object", "properties": {}}}},
     "schema.properties.child: an object"),
    ({**OBJ, "properties": {"rows": {"type": "array", "items": {"type": "object", "properties": {"a": {}}}}}},
     "schema.properties.rows.items: an object"),
    ({**OBJ, "properties": {"v": {"anyOf": [{"type": "string"}, {"properties": {"a": {}}}]}}},
     r"schema.properties.v.anyOf\[1\]: an object"),
    ({**OBJ, "$defs": {"Row": {"type": "object"}}}, "schema.\\$defs.Row: an object"),
])
def test_bad_schema_is_rejected_before_sending(sdk, tmp_path, schema, place):
    with pytest.raises(llm.LLMError, match="not usable for structured outputs") as failed:
        llm.complete_json(SYSTEM, PROMPT, schema)
    assert re.search(place, str(failed.value))
    assert sdk.requests == [] and sdk.clients == [] and not (tmp_path / ".llm_cache").exists()


def test_valid_nested_schema_is_sent(sdk):
    schema = {**OBJ, "properties": {
        "rows": {"type": "array", "items": OBJ},
        "v": {"anyOf": [{"type": "string"}, {"$ref": "#/$defs/Row"}]}},
        "$defs": {"Row": OBJ}}
    assert llm.schema_problem(schema) is None
    llm.complete_json(SYSTEM, PROMPT, schema)
    assert sdk.requests[0]["output_config"]["format"]["schema"] == schema


def test_bad_schema_is_not_checked_when_off(monkeypatch):
    monkeypatch.setattr(llm, "_load_env", lambda: None)
    monkeypatch.setenv("LLM_PROVIDER", "none")
    assert llm.complete_json(SYSTEM, PROMPT, {}) is None              # off never fails a run


def test_refusal_is_reported_and_no_other_model_is_tried(sdk, tmp_path):
    sdk.outcomes = [response(stop="refusal", category="cyber"), response()]
    with pytest.raises(llm.LLMRefused) as refused:
        llm.complete_json(SYSTEM, PROMPT, SCHEMA)
    assert str(refused.value) == "LLM refused (category: cyber)"
    assert isinstance(refused.value, llm.LLMError)                         # callers catching LLMError still work
    assert len(sdk.requests) == 1 and {r["model"] for r in sdk.requests} == {"claude-haiku-5-5"}
    assert not list((tmp_path / ".llm_cache").glob("*.json"))
    sdk.outcomes = [response(stop="refusal")]
    with pytest.raises(llm.LLMRefused, match="^LLM refused$"):
        llm.complete_json(SYSTEM, PROMPT, SCHEMA)


@pytest.mark.parametrize("bad, message", [
    (response(stop="max_tokens"), "max_tokens"),
    (response(text="not json"), "not valid JSON"),
    (response(text="[1, 2]"), "not an object"),
])
def test_unusable_answers_raise_and_are_not_cached(sdk, tmp_path, bad, message):
    sdk.outcomes = [bad]
    with pytest.raises(llm.LLMError, match=message):
        llm.complete_json(SYSTEM, PROMPT, SCHEMA)
    assert not list((tmp_path / ".llm_cache").glob("*.json"))


def test_missing_package_or_key(sdk, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    with pytest.raises(llm.LLMError, match="ANTHROPIC_API_KEY"):
        llm.complete_json(SYSTEM, PROMPT, SCHEMA)
    monkeypatch.setitem(sys.modules, "anthropic", None)
    with pytest.raises(llm.LLMError, match="not installed"):
        llm.complete_json(SYSTEM, PROMPT, SCHEMA)


def test_nothing_secret_in_logs_or_errors(sdk, caplog):
    caplog.set_level(logging.DEBUG)
    sdk.outcomes = [RateLimitError(429), APIConnectionError(), response()]
    llm.complete_json(SYSTEM, PROMPT, SCHEMA)
    llm.complete_json(SYSTEM, PROMPT, SCHEMA)                                # cache hit is logged too
    sdk.outcomes = [BadRequestError(400)]
    with pytest.raises(llm.LLMError) as failed:
        llm.complete_json(SYSTEM, PROMPT + "y", SCHEMA)
    assert failed.value.__cause__ is None and failed.value.__suppress_context__    # SDK message not chained
    shown = caplog.text + str(failed.value)
    assert "llm call" in caplog.text and "llm cache hit" in caplog.text
    for secret in (PROMPT, ANSWER_TEXT, KEY, "SHARED-CONTEXT-MARK"):
        assert secret not in shown


def test_real_sdk_builds_the_request(monkeypatch, tmp_path):
    """The installed SDK (if any) accepts the request: it goes to a local mock transport, never to the network."""
    anthropic = pytest.importorskip("anthropic")
    httpx2 = pytest.importorskip("httpx2")
    seen = {}

    def handler(request):
        seen["headers"], seen["body"], seen["url"] = request.headers, json.loads(request.content), str(request.url)
        return httpx2.Response(200, json={
            "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
            "content": [{"type": "text", "text": json.dumps({"answer": "ok"})}], "stop_reason": "end_turn",
            "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}})

    real = anthropic.Anthropic
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: real(
        **kw, http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(handler))))
    monkeypatch.setattr(llm, "_load_env", lambda: None)
    monkeypatch.setenv("PBI_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    monkeypatch.delenv("LLM_MODEL", raising=False)
    assert llm.complete_json("context", "question", SCHEMA) == {"answer": "ok"}
    assert "anthropic-beta" not in seen["headers"] and seen["url"].endswith("/v1/messages")
    body = seen["body"]
    assert "fallbacks" not in body and body["model"] == "claude-haiku-5-5"
    assert body["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert body["output_config"]["format"]["schema"] == SCHEMA
