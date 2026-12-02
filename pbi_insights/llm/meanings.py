"""Measure business meanings: what each measure's number means for a business reader, written by Claude from the
report's metadata and its glossary, and checked in code.

    build_meanings(project_map, stem)   ask, check, write <outputs>/<stem>_meanings.json

Inputs: the project map of tools/dump_context.py and the glossary of build_glossary (<outputs>/<stem>_glossary.json).

Scope: by default the measures that reach the report (glossary.report_measures: on a visual, in a visual, page or
report filter, or in measures_used_all of one); all_measures=True takes every measure.

Order: measure_order levels from the project map, lowest first (measures in a dependency cycle last), up to
BATCH_SIZE measures of one level per call, so each prompt carries the business_meaning already written for the
measures it uses. One run per batch.

System prompt, identical for every call so it is cached: prompts/meanings.md + the glossary (confirmed terms as facts;
ambiguous, single_run and assumed terms as "uncertain" with their meanings; ordinary words left out). User prompt,
per measure: name, table, folder, format string, DAX (comments kept), measures_used with their business_meaning,
columns_used and base_columns, the visuals and pages that show it, the filters on those visuals and pages (field and
condition text) and the slicer fields on those pages.

The model separates calculation_terms (what the calculation depends on) from context_terms (known only from
slicers, filters, visuals or table names), and reports the filters on the visuals and pages that show the measure in
shown_with, not in assumptions. It does not say a measure follows slicers or filters, only when it ignores, removes
or overrides them, or adds its own.

Checks in code: a term in calculation_terms or context_terms must be a glossary term, an ordinary word of the
glossary, or a name in the map (table, column, measure, page, visual...), else it is listed in unknown_terms and
added to assumptions; confidence = the lower of the model's confidence and the lowest confidence of the glossary
terms in calculation_terms; an uncertain glossary term in calculation_terms caps it at medium. Context terms never
change the confidence (a term in both lists counts as a calculation term).
"""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
from typing import Any, Callable

from . import prices
from .client import ROOT, LLMError, complete_json, enabled, model_name
from .glossary import (EFFORT, LEVELS, THINKING_TOKENS, _dumps, _filters, known_names, name_key, report_measures,
                       select_candidates, sha256)

PROMPT_FILE = Path(__file__).parent / "prompts" / "meanings.md"
PROMPT_VERSION = "meanings-3"
BATCH_SIZE = 25
ASSUMPTION_LIMIT = 2                     # assumptions kept per measure from the model (the schema cannot limit arrays)
ASSUMPTION_CHARS = 200                   # characters kept per assumption
TOKENS_PER_MEASURE = 250                 # max_tokens per measure answered, on top of THINKING_TOKENS
DEPENDENCY_CHARS = 300                   # estimate: characters of one dependency meaning added to a prompt
PLACEHOLDER_MEANING = 60                 # estimate without a glossary yet: characters per term meaning
SCHEMA = {
    "type": "object",
    "properties": {"measures": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "measure": {"type": "string"},
            "business_meaning": {"type": "string"},
            "calculation": {"type": "string"},
            "calculation_terms": {"type": "array", "items": {"type": "string"}},
            "context_terms": {"type": "array", "items": {"type": "string"}},
            "shown_with": {"type": "array", "items": {"type": "string"}},
            "assumptions": {"type": "array", "items": {"type": "string"}},
            "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        },
        "required": ["measure", "business_meaning", "calculation", "calculation_terms", "context_terms",
                     "shown_with", "assumptions", "confidence"],
        "additionalProperties": False,
    }}},
    "required": ["measures"],
    "additionalProperties": False,
}


def _out_dir(out_dir: Path | None) -> Path:
    return Path(out_dir or os.getenv("PBI_OUTPUT_DIR") or ROOT / "outputs")


def _level(value: Any) -> str | None:
    return value if value in LEVELS else None


# ------------------------------------------------------------------------------------------------ scope and order
def measures_in_scope(project_map: dict, all_measures: bool = False) -> tuple[list[str], list[str]]:
    """(in scope, out of scope) measure names, in the map's order."""
    names = [m["name"] for m in project_map.get("measures", [])]
    if all_measures:
        return names, []
    used = report_measures(project_map)
    return [n for n in names if n in used], [n for n in names if n not in used]


def plan_batches(project_map: dict, names: list[str]) -> list[dict]:
    """[{"level", "measures"}] in measure_order: levels lowest first, at most BATCH_SIZE measures per batch, measures
    in a cycle (or missing from measure_order) last with level None."""
    order = project_map.get("measure_order") or {}
    level = {o["name"]: o["level"] for o in order.get("order", [])}
    position = {o["name"]: i for i, o in enumerate(order.get("order", []))}
    groups: dict[Any, list[str]] = {}
    for name in sorted(names, key=lambda n: (position.get(n, len(position)), n.casefold())):
        groups.setdefault(level.get(name), []).append(name)
    plan = []
    for lvl in sorted(groups, key=lambda x: (x is None, x if x is not None else 0)):
        members = groups[lvl]
        for i in range(0, len(members), BATCH_SIZE):
            plan.append({"level": lvl, "measures": members[i:i + BATCH_SIZE]})
    return plan


# ------------------------------------------------------------------------------------------------ prompts
def load_glossary(stem: str, out_dir: Path | None = None) -> dict | None:
    path = _out_dir(out_dir) / f"{stem}_glossary.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def glossary_context(glossary: dict) -> dict:
    """Confirmed terms as facts; every other status as uncertain, with each meaning given; no ordinary words."""
    facts, uncertain = [], []
    for t in glossary.get("terms", []):
        if t.get("status") == "confirmed":
            facts.append({"term": t["term"], "meaning": t.get("meaning", "")})
        else:
            meanings = [m for m in (t.get("meanings") or [t.get("meaning", "")]) if m]
            uncertain.append({"term": t["term"], "meanings": meanings})
    return {"confirmed": facts, "uncertain": uncertain}


def system_prompt(glossary: dict) -> str:
    instructions = PROMPT_FILE.read_text(encoding="utf-8").strip()
    return (f"{instructions}\n\nGlossary of this report (confirmed terms are facts; uncertain terms have more than "
            f"one possible meaning):\n{_dumps(glossary_context(glossary))}")


def measure_context(project_map: dict, name: str, meanings: dict[str, str | None]) -> dict:
    """What the model gets for one measure. meanings: business_meaning already written, by measure name."""
    m = next(x for x in project_map.get("measures", []) if x["name"] == name)
    where = {v["id"]: (p, v) for p in project_map.get("pages", []) for v in p.get("visuals", [])}
    shown = [where[vid] for vid in m.get("visuals") or [] if vid in where]
    pages = list(dict.fromkeys(p["name"] for p, _ in shown))
    filters = list(project_map.get("report_filters") or [])
    for p in project_map.get("pages", []):
        if p["name"] in pages:
            filters += p.get("filters") or []
    for _, v in shown:
        filters += v.get("filters") or []
    slicers = [f for p in project_map.get("pages", []) if p["name"] in pages
               for s in p.get("slicers") or [] for f in (s.get("fields") or [s.get("field")]) if f]
    return {
        "name": m["name"], "table": m["table"], "folder": m.get("folder") or "",
        "format_string": m.get("format_string") or "", "dax": m.get("dax") or "",
        "measures_used": [{"name": u, "business_meaning": meanings.get(u)} for u in m.get("measures_used") or []],
        "columns_used": m.get("columns_used") or [], "base_columns": m.get("base_columns") or [],
        "shown_on": [{"page": p["name"], "visual": v.get("title") or v["id"]} for p, v in shown],
        "filters": list({(f.get("level"), f.get("field"), f.get("condition")): {
            "level": f.get("level"), "field": f.get("field"), "condition": f.get("condition")}
            for f in filters if f.get("field")}.values()),
        "slicer_fields": list(dict.fromkeys(slicers)),
    }


def user_prompt(project_map: dict, batch: dict, meanings: dict[str, str | None]) -> str:
    contexts = [measure_context(project_map, n, meanings) for n in batch["measures"]]
    return f"Measures (one answer for each, by name):\n{_dumps(contexts)}"


# ------------------------------------------------------------------------------------------------ checks
def _strings(values: Any) -> list[str]:
    return list(dict.fromkeys(str(v).strip() for v in values or [] if str(v).strip()))


def judge(answer: dict, glossary: dict, map_keys: set[str]) -> dict:
    """Terms check and confidence rule for one answer. Only calculation_terms bear on the confidence."""
    gloss = {t["term"].casefold(): t for t in glossary.get("terms", [])}
    ordinary = {str(w).casefold() for w in glossary.get("ordinary_words", [])}
    calc_terms = _strings(answer.get("calculation_terms"))
    calc_keys = {t.casefold() for t in calc_terms}
    context_terms = [t for t in _strings(answer.get("context_terms")) if t.casefold() not in calc_keys]
    used: list[tuple[dict, str]] = []                        # (glossary entry, "calculation" | "context")
    unknown = []
    for role, terms in (("calculation", calc_terms), ("context", context_terms)):
        for term in terms:
            entry = gloss.get(term.casefold())
            if entry:
                used.append((entry, role))
            elif term.casefold() not in ordinary and name_key(term) not in map_keys:
                unknown.append(term)
    in_calc = [t for t, role in used if role == "calculation"]
    model = _level(answer.get("confidence")) or "low"
    confidence = min([model, *(c for c in (_level(t.get("confidence")) for t in in_calc) if c)], key=LEVELS.index)
    uncertain = [t["term"] for t in in_calc if t.get("status") != "confirmed"]
    if uncertain:
        confidence = min(confidence, "medium", key=LEVELS.index)
    assumptions = [a[:ASSUMPTION_CHARS] for a in _strings(answer.get("assumptions"))[:ASSUMPTION_LIMIT]]
    assumptions += [f"'{t}' is not in the glossary or the report" for t in unknown]
    return {
        "business_meaning": str(answer.get("business_meaning") or "").strip(),
        "calculation": str(answer.get("calculation") or "").strip(),
        "calculation_terms": calc_terms, "context_terms": context_terms,
        "shown_with": _strings(answer.get("shown_with")),
        "unknown_terms": unknown, "uncertain_terms": uncertain,
        "uncertain_context_terms": [t["term"] for t, role in used if role == "context" and t.get("status") != "confirmed"],
        "assumptions": assumptions, "confidence": confidence, "model_confidence": answer.get("confidence"),
        "glossary_terms": [{"term": t["term"], "role": role, "status": t.get("status"), "confidence": t.get("confidence")}
                           for t, role in used],
    }


def fingerprint(project_map: dict, glossary: dict, all_measures: bool = False) -> str:
    """Hash of what this pass uses: the measures in scope and their batches, each measure's context (without the
    dependency meanings, which follow from the rest), the system prompt with the glossary, the glossary terms'
    status and confidence and its ordinary words (the checks), and the map's names. A changed report or glossary
    gives another fingerprint."""
    in_scope, _ = measures_in_scope(project_map, all_measures)
    return sha256({
        "plan": plan_batches(project_map, in_scope),
        "measures": [measure_context(project_map, n, {}) for n in in_scope],
        "system": system_prompt(glossary),
        "glossary": [(t.get("term"), t.get("status"), t.get("confidence")) for t in glossary.get("terms", [])],
        "ordinary_words": sorted(str(w) for w in glossary.get("ordinary_words", [])),
        "known": sorted(known_names(project_map)),
    })


# ------------------------------------------------------------------------------------------------ cost
def max_tokens_for(batch: dict) -> int:
    """max_tokens of one call: an allowance for thinking plus a full answer per measure."""
    return THINKING_TOKENS + TOKENS_PER_MEASURE * len(batch["measures"])


def placeholder_glossary(project_map: dict) -> dict:
    """For an estimate before the glossary exists: every candidate the glossary pass sends, as a confirmed term with
    a meaning of PLACEHOLDER_MEANING characters (the largest system prompt the real glossary can give, roughly)."""
    sent, _ = select_candidates(project_map)
    return {"terms": [{"term": c["term"], "status": "confirmed", "meaning": "x" * PLACEHOLDER_MEANING} for c in sent]}


def estimate_cost(project_map: dict, glossary: dict | None = None, all_measures: bool = False,
                  model: str | None = None) -> float:
    """Upper bound in USD of the pass (prices.estimate); glossary None = not built yet (placeholder_glossary).
    Each prompt also gets DEPENDENCY_CHARS per measure it uses, for the meanings written before it."""
    in_scope, _ = measures_in_scope(project_map, all_measures)
    system = len(system_prompt(glossary if glossary is not None else placeholder_glossary(project_map)))
    uses = {m["name"]: len(m.get("measures_used") or []) for m in project_map.get("measures", [])}
    calls = [(system, len(user_prompt(project_map, b, {})) + DEPENDENCY_CHARS * sum(uses.get(n, 0) for n in b["measures"]),
              max_tokens_for(b)) for b in plan_batches(project_map, in_scope)]
    return prices.estimate(model or model_name(), calls)


# ------------------------------------------------------------------------------------------------ the pass
def build_meanings(project_map: dict, stem: str, dry_run: bool = False, *, all_measures: bool = False,
                   out_dir: Path | None = None, say: Callable[[str], None] = print) -> dict | None:
    """Write <out_dir>/<stem>_meanings.json. dry_run prints the scope, the size and the estimated cost only, without
    the API. A real run stops before the first call when the estimate is over LLM_MAX_COST_USD. Returns the result,
    or None for a dry run, when the glossary is missing, when the LLM is off or when the cost guard stops it."""
    out = _out_dir(out_dir)
    in_scope, out_scope = measures_in_scope(project_map, all_measures)
    plan = plan_batches(project_map, in_scope)
    glossary = load_glossary(stem, out)
    if glossary is None:
        say(f"no glossary at {out / f'{stem}_glossary.json'}: run tools/build_glossary.py first")
        if not dry_run:
            return None
        glossary = {}
    system = system_prompt(glossary)
    user_chars = sum(len(user_prompt(project_map, b, {})) for b in plan)
    levels = len({b["level"] for b in plan})
    say(f"meanings: {len(in_scope)} measures in scope, {len(out_scope)} not; {len(plan)} batch(es) over {levels} "
        f"level(s); system prompt {len(system):,} characters (cached after the first call); about "
        f"{(len(system) * len(plan) + user_chars) // 4:,} tokens of input in total, before dependency meanings")
    model = model_name()
    try:
        estimated = estimate_cost(project_map, glossary or None, all_measures, model)
    except prices.PriceError as err:
        say(f"cost: {err}")
        return None
    say(f"meanings: estimated cost at most ${estimated:.4f} with {model} "
        f"(limit LLM_MAX_COST_USD ${prices.max_cost():.2f})")
    if dry_run:
        return None
    if not enabled():
        say("the LLM is off (LLM_PROVIDER=none): nothing was sent")
        return None
    if estimated > prices.max_cost():
        say(f"meanings not built: the estimated cost ${estimated:.4f} is over LLM_MAX_COST_USD "
            f"${prices.max_cost():.2f}; nothing was sent")
        return None

    meter = prices.Meter()
    map_keys = {name_key(n) for n in known_names(project_map)}
    meanings: dict[str, str | None] = {}
    results: dict[str, dict] = {}
    unexpected: set[str] = set()
    errors: list[dict] = []
    for i, batch in enumerate(plan, 1):
        prompt = user_prompt(project_map, batch, meanings)
        try:
            result = complete_json(system, prompt, SCHEMA, prompt_version=PROMPT_VERSION, effort=EFFORT,
                                   max_tokens=max_tokens_for(batch), meter=meter)
        except LLMError as err:                     # LLMRefused included: recorded, the other batches go on
            errors.append({"batch": i, "measures": batch["measures"], "error": str(err)})
            say(f"batch {i}: {err}")
            continue
        if result is None:
            errors.append({"batch": i, "measures": batch["measures"], "error": "the LLM was turned off"})
            continue
        names = {n.casefold(): n for n in batch["measures"]}
        for answer in result.get("measures") or []:
            key = str(answer.get("measure") or "").strip().casefold()
            if key not in names:
                unexpected.add(str(answer.get("measure") or "").strip())
                continue
            name = names[key]
            if name not in results:                 # the first answer for a measure counts
                results[name] = {"batch": i, "level": batch["level"], **judge(answer, glossary, map_keys)}
                meanings[name] = results[name]["business_meaning"]

    tables = {m["name"]: m["table"] for m in project_map.get("measures", [])}
    ordered = [n for b in plan for n in b["measures"]]
    entries = [{"measure": n, "table": tables.get(n), **results[n]} for n in ordered if n in results]
    meanings_out = {
        "file": stem, "generated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M"), "model": model_name(),
        "prompt_version": PROMPT_VERSION, "fingerprint": fingerprint(project_map, glossary, all_measures),
        "effort": EFFORT, "glossary_prompt_version": glossary.get("prompt_version"),
        "estimated_cost_usd": round(estimated, 6), "cost": meter.as_dict(),
        "counts": {"in_scope": len(in_scope), "out_of_scope": len(out_scope), "batches": len(plan),
                   "written": len(entries), "not_returned": len(ordered) - len(entries),
                   **{c: sum(1 for e in entries if e["confidence"] == c) for c in reversed(LEVELS)}},
        "measures": entries,
        "not_returned": [n for n in ordered if n not in results],
        "out_of_scope": out_scope,
        "unexpected_measures": sorted(unexpected, key=str.casefold),
        "errors": errors,
    }
    out.mkdir(parents=True, exist_ok=True)
    dest = out / f"{stem}_meanings.json"
    dest.write_text(json.dumps(meanings_out, indent=2, ensure_ascii=False), encoding="utf-8")
    c = meanings_out["counts"]
    say(f"{dest}: {c['written']} measures written ({c['high']} high, {c['medium']} medium, {c['low']} low "
        f"confidence), {c['not_returned']} not returned" + (f", {len(errors)} failed batches" if errors else ""))
    say(f"meanings: {meter.line()}")
    return meanings_out
