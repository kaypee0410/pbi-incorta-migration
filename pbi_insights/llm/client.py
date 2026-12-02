"""One function for asking Claude for JSON: complete_json(system, prompt, schema) -> dict | None.

Settings, read from the environment after loading .env (the same .env as the web app and the CLI):
  LLM_PROVIDER       anthropic | none. Anything else is an error. Unset means none: the LLM is opt-in, so client
                     metadata never leaves the computer unless someone turns it on. When off, complete_json returns
                     None without importing the SDK, reading the cache or touching the network.
  LLM_MODEL          the Claude model, default claude-haiku-5-5.
  ANTHROPIC_API_KEY  the API key (required when the provider is anthropic).

How a call works:
  - The large shared context goes in `system`, sent as one block with a prompt-cache breakpoint, so repeated calls
    with the same context pay the full input price once (the cache needs a prefix of at least ~1-4K tokens,
    depending on the model; a shorter system prompt is simply not cached). The per-call question goes in `prompt`.
  - The answer is constrained to `schema` (structured outputs) and returned parsed. The schema is checked before
    anything is sent: its top level must be "type": "object", and every object in it (top level, properties,
    array items, anyOf / allOf / oneOf branches, $defs) needs "additionalProperties": false. A schema that fails
    raises LLMError naming the place, instead of an HTTP 400 from the API.
  - Results are cached on disk in <outputs>/.llm_cache/<sha256>.json, keyed by system + prompt + model + prompt
    version (+ schema, so a changed schema never returns an old shape), with the name of the model that answered.
    Bump `prompt_version` when the wording of a prompt changes in a way the hash cannot see (for example a fix in
    how the caller builds it).
  - Retried twice, with back-off (the API's retry-after when it sends one): rate limit (429), server errors 500,
    502, 503 and 504, overload (529), and connection errors and timeouts. Any other error fails at once.
  - One model only: when the model declines a request (stop_reason "refusal"), complete_json raises LLMRefused,
    whose message starts with "LLM refused". No other model is tried and nothing is cached.

Privacy: nothing here logs a prompt, a response, or the key. Log lines carry only the model, the cache key prefix,
attempt counts and token counts; error messages carry only the error class, HTTP status, the API's error type (a
fixed label such as invalid_request_error) and request id, never the API's error text. The cache
files hold the parsed answers (no prompt, no key) under outputs/, which git ignores.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import re
import time
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MODEL = "claude-haiku-5-5"
MAX_TOKENS = 16000                       # non-streaming: keeps the request under the SDK's HTTP timeout
RETRIES = 2                              # extra attempts after a retryable error
RETRY_STATUS = frozenset({429, 500, 502, 503, 504, 529})
BACKOFF_SECONDS = 2.0                    # first wait; doubled per attempt unless the API sends retry-after
ERROR_TYPE = re.compile(r"[a-z_]{1,64}")   # an API error type is a fixed label; anything else is not shown
EFFORTS = ("low", "medium", "high", "xhigh", "max")

_sleep = time.sleep                      # replaced in tests


class LLMError(RuntimeError):
    """The LLM is on but the call could not produce an answer. The message never contains prompt or response text."""


class LLMRefused(LLMError):
    """The model declined the request. str() starts with "LLM refused"; no other model was tried."""


def _load_env() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:                  # python-dotenv is a project requirement; without it, the real environment
        return
    load_dotenv(ROOT / ".env", override=False)


def _provider() -> str:
    _load_env()
    value = (os.getenv("LLM_PROVIDER") or "none").strip().lower()
    if value not in ("anthropic", "none"):
        raise LLMError(f"LLM_PROVIDER must be 'anthropic' or 'none', not {value!r}")
    return value


def enabled() -> bool:
    """True when LLM_PROVIDER=anthropic."""
    return _provider() == "anthropic"


def model_name() -> str:
    _load_env()
    return (os.getenv("LLM_MODEL") or "").strip() or DEFAULT_MODEL


def cache_dir() -> Path:
    return Path(os.getenv("PBI_OUTPUT_DIR") or ROOT / "outputs") / ".llm_cache"


def cache_key(system: str, prompt: str, schema: dict, model: str, prompt_version: str,
              effort: str | None = None) -> str:
    fields = {"prompt_version": str(prompt_version), "model": model, "system": system, "prompt": prompt,
              "schema": schema}
    if effort:                           # only when set, so answers cached before effort existed keep their keys
        fields["effort"] = effort
    blob = json.dumps(fields, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def schema_problem(schema: Any) -> str | None:
    """Why `schema` cannot be used for structured outputs, or None. Checks the two rules a 400 most often comes
    from: an object at the top, and "additionalProperties": false on every object."""
    if not isinstance(schema, dict):
        return f"the schema must be a dict, not {type(schema).__name__}"
    if schema.get("type") != "object":
        return 'schema: the top level needs "type": "object"'

    def walk(node: Any, where: str) -> str | None:
        if isinstance(node, list):
            for i, item in enumerate(node):
                found = walk(item, f"{where}[{i}]")
                if found:
                    return found
            return None
        if not isinstance(node, dict):
            return None
        is_object = node.get("type") == "object" or (isinstance(node.get("type"), list) and "object" in node["type"]) \
            or "properties" in node
        if is_object and node.get("additionalProperties") is not False:
            return f'{where}: an object needs "additionalProperties": false'
        for name, sub in (node.get("properties") or {}).items():
            found = walk(sub, f"{where}.properties.{name}")
            if found:
                return found
        for key in ("items", "prefixItems", "anyOf", "allOf", "oneOf"):
            if key in node:
                found = walk(node[key], f"{where}.{key}")
                if found:
                    return found
        for key in ("$defs", "definitions"):
            for name, sub in (node.get(key) or {}).items():
                found = walk(sub, f"{where}.{key}.{name}")
                if found:
                    return found
        return None

    return walk(schema, "schema")


def _cache_read(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))["result"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _cache_write(path: Path, model_used: str, prompt_version: str, result: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"model": model_used, "prompt_version": str(prompt_version), "result": result},
                              ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _client(anthropic: Any):
    key = (os.getenv("ANTHROPIC_API_KEY") or "").strip()
    if not key:
        raise LLMError("LLM_PROVIDER=anthropic but ANTHROPIC_API_KEY is empty: set it in .env")
    return anthropic.Anthropic(api_key=key, max_retries=0)    # retries are ours (RETRY_STATUS + connection errors)


def _retryable(err: Exception, anthropic: Any) -> bool:
    """Connection errors and timeouts (APITimeoutError is an APIConnectionError), and the HTTP statuses in
    RETRY_STATUS. Uses the SDK's typed classes, never the error text."""
    connection = getattr(anthropic, "APIConnectionError", None)
    if isinstance(connection, type) and isinstance(err, connection):
        return True
    status_error = getattr(anthropic, "APIStatusError", None)
    return (isinstance(status_error, type) and isinstance(err, status_error)
            and getattr(err, "status_code", None) in RETRY_STATUS)


def _retry_wait(err: Any, attempt: int) -> float:
    try:
        header = err.response.headers.get("retry-after")
        if header:
            return min(float(header), 60.0)
    except (AttributeError, TypeError, ValueError):
        pass
    return BACKOFF_SECONDS * (2 ** attempt) + random.uniform(0, 1)


def _describe(err: Any) -> str:
    """Error class, HTTP status, API error type and request id only: an SDK error's message may echo request content."""
    parts = [type(err).__name__]
    status = getattr(err, "status_code", None)
    if status is not None:
        parts.append(f"HTTP {status}")
    error_type = getattr(err, "type", None)
    if isinstance(error_type, str) and ERROR_TYPE.fullmatch(error_type):
        parts.append(error_type)
    request_id = getattr(err, "request_id", None)
    if request_id:
        parts.append(f"request {request_id}")
    return ", ".join(parts)


def _answer(response: Any, max_tokens: int = MAX_TOKENS) -> dict:
    stop = getattr(response, "stop_reason", None)
    if stop == "refusal":
        category = getattr(getattr(response, "stop_details", None), "category", None)
        raise LLMRefused(f"LLM refused (category: {category})" if category else "LLM refused")
    if stop == "max_tokens":
        raise LLMError(f"the answer was cut off at max_tokens={max_tokens}")
    text = next((b.text for b in response.content if getattr(b, "type", None) == "text"), None)
    if text is None:
        raise LLMError(f"the response has no text block (stop_reason: {stop})")
    try:
        data = json.loads(text)
    except ValueError:
        raise LLMError("the response is not valid JSON") from None
    if not isinstance(data, dict):
        raise LLMError("the response is JSON but not an object")
    return data


def complete_json(system: str, prompt: str, schema: dict, *, prompt_version: str = "1",
                  use_cache: bool = True, effort: str | None = None, max_tokens: int | None = None,
                  meter: Any = None) -> dict | None:
    """Ask Claude for a JSON object matching `schema`. Returns None when the LLM is off (LLM_PROVIDER=none).

    `system` is the large shared context (prompt-cached), `prompt` the question for this call. `effort` (low,
    medium, high, xhigh, max; default: the model's own) trades depth for tokens. `max_tokens` caps the answer
    (thinking included; at most MAX_TOKENS). `meter` (prices.Meter) is told about every call: the usage of each
    response, billed even when the answer is then refused or cut off, or a hit of the disk cache. Raises
    LLMRefused when the model declines (show it as "LLM refused"), LLMError when no valid answer comes back."""
    if not enabled():
        return None                      # off: not even the schema is checked, so a bad LLM caller can't break a run
    problem = schema_problem(schema)
    if problem:
        raise LLMError(f"the schema is not usable for structured outputs: {problem}")
    if effort is not None and effort not in EFFORTS:
        raise LLMError(f"effort must be one of {', '.join(EFFORTS)}, not {effort!r}")
    model = model_name()
    key = cache_key(system, prompt, schema, model, prompt_version, effort)
    path = cache_dir() / f"{key}.json"
    if use_cache:
        cached = _cache_read(path)
        if cached is not None:
            log.debug("llm cache hit %s (model %s)", key[:12], model)
            if meter is not None:
                meter.hit()
            return cached
    try:
        import anthropic
    except ImportError:
        raise LLMError("LLM_PROVIDER=anthropic but the anthropic package is not installed: "
                       "pip install -r requirements.txt") from None
    client = _client(anthropic)
    output_config: dict = {"format": {"type": "json_schema", "schema": schema}}
    if effort:
        output_config["effort"] = effort
    limit = min(int(max_tokens), MAX_TOKENS) if max_tokens else MAX_TOKENS
    request = dict(
        model=model, max_tokens=limit,
        system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
        messages=[{"role": "user", "content": prompt}],
        output_config=output_config,
    )
    for attempt in range(RETRIES + 1):
        try:
            response = client.messages.create(**request)
            break
        except Exception as err:  # noqa: BLE001 - classified below; reported without the SDK's message
            if not _retryable(err, anthropic):
                raise LLMError(f"request failed: {_describe(err)}") from None
            if attempt == RETRIES:
                raise LLMError(f"gave up after {attempt + 1} attempts: {_describe(err)}") from None
            wait = _retry_wait(err, attempt)
            log.info("llm %s, retry %d/%d in %.1fs (model %s)", _describe(err), attempt + 1, RETRIES, wait, model)
            _sleep(wait)
    model_used = getattr(response, "model", None) or model
    usage = getattr(response, "usage", None)
    if meter is not None and usage is not None:
        meter.add(model_used, usage)                     # billed whatever the answer turns out to be
    result = _answer(response, limit)
    log.info("llm call %s (model %s, attempts %d): input %s, cache read %s, cache write %s, output %s tokens",
             key[:12], model_used, attempt + 1, getattr(usage, "input_tokens", "?"),
             getattr(usage, "cache_read_input_tokens", "?"), getattr(usage, "cache_creation_input_tokens", "?"),
             getattr(usage, "output_tokens", "?"))
    if use_cache:
        _cache_write(path, model_used, prompt_version, result)
    return result
