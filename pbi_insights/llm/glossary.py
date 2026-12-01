"""Glossary pass: what the abbreviations, codes and domain terms in a report's names mean, read from the report's
own metadata by Claude and checked in code.

    glossary_view(project_map)          the slim context, split into batches that each fit max_chars
    build_glossary(project_map, stem)   ask, check, write <outputs>/<stem>_glossary.json

Input is the project map of tools/dump_context.py (metadata only: names, DAX, no data rows).

The view holds the candidates (uppercase tokens and recurring word parts, each with its places), the measures named
in those places (name, table, folder, format string, DAX cut to 1,500 characters, comments kept), the columns named
in those places, every table with its Power Query source tables, the page names and the visual titles. Other
columns, relationships, slicers and visual fields are left out. When the view is over max_chars, the candidates are
split into batches; a candidate always travels with all its places and the measures and columns they name.

Each batch is sent twice. The view is the system prompt (identical in both runs, so the second run reads it from
the prompt cache); the user prompt is pbi_insights/llm/prompts/glossary.md followed by the candidate terms in a
shuffled order (a different, repeatable order per run). The model gives a short meaning (at most 8 words) and puts
any explanation in `note`. Then, in code:
  - evidence: every name the model cites must exist in the map, ignoring case and spaces (the map's own spelling is
    kept); a term citing a name that does not is "assumed".
  - agreement: the meanings of the two runs are compared as word sets (lowercase, punctuation stripped, stop words
    dropped): Jaccard similarity >= 0.6, or one set inside the other, is "confirmed" and the first run's meaning is
    kept; otherwise, or for a term answered in one run only, "ambiguous", keeping every meaning given.
    Order of precedence: ambiguous, then assumed, then confirmed.
  - confidence: high = 2 or more cited names that exist, medium = 1, low = 0 (the model's own rating is kept apart
    as model_confidence).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import random
import re
from pathlib import Path
from typing import Any, Callable

from .client import ROOT, LLMError, complete_json, enabled, model_name

PROMPT_FILE = Path(__file__).parent / "prompts" / "glossary.md"
PROMPT_VERSION = "glossary-2"
DAX_LIMIT = 1500
RUNS = 2
EFFORT = "medium"
SIMILAR = 0.6                            # Jaccard similarity of the two runs' meaning words that counts as agreement
STOP_WORDS = frozenset({"a", "an", "the", "of", "on", "in", "for", "and", "or", "to"})
SCHEMA = {
    "type": "object",
    "properties": {"terms": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "term": {"type": "string"},
            "meaning": {"type": "string"},
            "note": {"type": "string"},
            "evidence": {"type": "array", "items": {"type": "string"}},
            "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        },
        "required": ["term", "meaning", "note", "evidence", "confidence"],
        "additionalProperties": False,
    }}},
    "required": ["terms"],
    "additionalProperties": False,
}


def _ref(table: str, name: str) -> str:
    return f"{table}[{name}]"            # the same form as tools/dump_context.ref, which writes the places


def _dumps(obj: Any) -> str:
    """The exact text sent: compact JSON, so the size check and the request agree."""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


# ------------------------------------------------------------------------------------------------ the view
def candidates(project_map: dict) -> list[dict]:
    """Uppercase tokens, then word parts, merged by term (case-insensitive), each with all its places."""
    merged: dict[str, dict] = {}
    c = project_map.get("candidates") or {}
    for key, items in (("token", c.get("uppercase_tokens")), ("part", c.get("word_parts"))):
        for item in items or []:
            term = str(item.get(key) or "").strip()
            if not term:
                continue
            entry = merged.setdefault(term.casefold(), {"term": term, "places": []})
            for place in item.get("places") or []:
                if place not in entry["places"]:
                    entry["places"].append(place)
    return list(merged.values())


def _measure_entry(m: dict) -> dict:
    dax = m.get("dax") or ""
    entry = {"name": m["name"], "table": m["table"], "folder": m.get("folder") or "",
             "format_string": m.get("format_string") or "", "dax": dax[:DAX_LIMIT]}
    if len(dax) > DAX_LIMIT:
        entry["dax_cut"] = True
    return entry


def _column_entry(c: dict) -> dict:
    entry = {"table": c["table"], "name": c["name"], "type": c.get("type")}
    if c.get("description"):
        entry["description"] = c["description"]
    return entry


def _shared(project_map: dict) -> dict:
    """In every batch: tables with their source tables, page names, visual titles."""
    return {
        "tables": [{"name": t["name"], "source_tables": (t.get("power_query") or {}).get("source_tables") or []}
                   for t in project_map.get("tables", [])],
        "pages": [p["name"] for p in project_map.get("pages", [])],
        "visuals": [{"id": v["id"], "page": p["name"], "title": v["title"]}
                    for p in project_map.get("pages", []) for v in p.get("visuals", [])
                    if v.get("title") and not v.get("decorative")],
    }


def glossary_view(project_map: dict, max_chars: int = 200_000) -> list[dict]:
    """The glossary context as a list of batches (one when everything fits in max_chars characters of compact
    JSON). A candidate is never split from its places, nor from the measures and columns its places name; a single
    candidate that does not fit on its own gets a batch of its own anyway."""
    by_place: dict[str, tuple[str, dict]] = {}
    for m in project_map.get("measures", []):
        by_place[f"measure: {_ref(m['table'], m['name'])}"] = ("measures", _measure_entry(m))
    for c in project_map.get("columns", []):
        by_place[f"column: {_ref(c['table'], c['name'])}"] = ("columns", _column_entry(c))
    shared = _shared(project_map)
    base = len(_dumps({"candidates": [], "measures": [], "columns": [], **shared}))

    batches: list[dict] = []
    current: dict | None = None
    for cand in candidates(project_map):
        needed = [(place, *by_place[place]) for place in cand["places"] if place in by_place]

        def cost(batch: dict) -> int:          # characters this candidate adds to `batch` (+1 per comma)
            extra = len(_dumps(cand)) + 1
            return extra + sum(len(_dumps(entry)) + 1 for place, _, entry in needed if place not in batch["seen"])

        if current is not None and current["candidates"] and current["size"] + cost(current) > max_chars:
            batches.append(current)
            current = None
        if current is None:
            current = {"candidates": [], "measures": [], "columns": [], "seen": set(), "size": base}
        current["size"] += cost(current)
        current["candidates"].append(cand)
        for place, section, entry in needed:
            if place not in current["seen"]:
                current["seen"].add(place)
                current[section].append(entry)
    if current is not None and current["candidates"]:
        batches.append(current)
    return [{"candidates": b["candidates"], "measures": b["measures"], "columns": b["columns"], **shared}
            for b in batches]


# ------------------------------------------------------------------------------------------------ checks
def known_names(project_map: dict) -> set[str]:
    """Every name the model may cite as evidence: tables, source tables, columns and measures (bare and
    Table[Name]), display folders, pages, visual ids and titles, RLS roles."""
    names: set[str] = set()
    for t in project_map.get("tables", []):
        names.add(t["name"])
        names.update((t.get("power_query") or {}).get("source_tables") or [])
    for item in project_map.get("columns", []) + project_map.get("measures", []):
        names.update((item["name"], _ref(item["table"], item["name"]), item.get("folder") or ""))
    for p in project_map.get("pages", []):
        names.add(p["name"])
        for v in p.get("visuals", []):
            names.update((v.get("id") or "", v.get("title") or ""))
    names.update(project_map.get("rls_roles") or [])
    names.discard("")
    return names


def name_key(name: str) -> str:
    """How cited evidence is matched to the map: case and spaces ignored."""
    return re.sub(r"\s+", "", str(name)).casefold()


def meaning_words(meaning: str) -> set[str]:
    """The words of a meaning: lowercase, punctuation stripped, stop words dropped."""
    return {w for w in re.sub(r"[^\w\s]|_", " ", str(meaning).lower()).split() if w not in STOP_WORDS}


def similarity(a: str, b: str) -> float:
    """Jaccard similarity of two meanings' word sets (0 when either has no words left)."""
    wa, wb = meaning_words(a), meaning_words(b)
    return len(wa & wb) / len(wa | wb) if wa and wb else 0.0


def same_meaning(a: str, b: str) -> bool:
    """Agreement between two runs: Jaccard >= SIMILAR, or one word set inside the other (both non-empty)."""
    wa, wb = meaning_words(a), meaning_words(b)
    if not wa or not wb:
        return False
    return similarity(a, b) >= SIMILAR or wa <= wb or wb <= wa


def judge(term: str, runs: list[dict], known: dict[str, str], places: list[str]) -> dict:
    """One glossary entry from the answers of the runs that returned this term (one per run). `known` maps
    name_key(name) to the map's own spelling."""
    meanings = [str(a.get("meaning") or "").strip() for a in runs]
    cited = list(dict.fromkeys(str(e).strip() for a in runs for e in a.get("evidence") or [] if str(e).strip()))
    found = list(dict.fromkeys(known[name_key(e)] for e in cited if name_key(e) in known))
    missing = [e for e in cited if name_key(e) not in known]
    agree = len(runs) == RUNS and all(same_meaning(meanings[0], m) for m in meanings[1:])
    status = "ambiguous" if not agree else ("assumed" if missing else "confirmed")
    entry = {"term": term, "status": status}
    if status == "ambiguous":
        entry["meanings"] = meanings
    else:
        entry["meaning"] = meanings[0]                       # the first run's wording
    notes = [str(a.get("note") or "").strip() for a in runs]
    entry.update({
        "agreement": round(similarity(meanings[0], meanings[1]), 2) if len(meanings) == RUNS else None,
        "notes": [n for n in notes if n],
        "confidence": "high" if len(found) >= 2 else ("medium" if found else "low"),
        "evidence": found, "missing_evidence": missing,
        "model_confidence": [a.get("confidence") for a in runs], "found_in_runs": len(runs), "places": places,
    })
    return entry


# ------------------------------------------------------------------------------------------------ the pass
def _order(terms: list[str], stem: str, batch: int, run: int) -> list[str]:
    order = list(terms)
    random.Random(f"{stem}|{batch}|{run}").shuffle(order)   # repeatable, so a rerun is served from the disk cache
    return order


def build_glossary(project_map: dict, stem: str, dry_run: bool = False, *, max_chars: int = 200_000,
                   out_dir: Path | None = None, say: Callable[[str], None] = print) -> dict | None:
    """Ask for the glossary and write <out_dir>/<stem>_glossary.json. dry_run prints the size only, without the
    API. Returns the glossary, or None for a dry run or when the LLM is off."""
    batches = glossary_view(project_map, max_chars)
    chars = sum(len(_dumps(b)) for b in batches)
    n_cands = sum(len(b["candidates"]) for b in batches)
    say(f"glossary view: {chars:,} characters, about {chars // 4:,} tokens, {len(batches)} batch(es), "
        f"{n_cands} candidates, {RUNS} runs per batch")
    if dry_run:
        return None
    if not enabled():
        say("the LLM is off (LLM_PROVIDER=none): nothing was sent")
        return None

    instruction = PROMPT_FILE.read_text(encoding="utf-8").strip()
    known = {name_key(n): n for n in sorted(known_names(project_map))}
    answers: dict[str, dict] = {}                   # term (casefold) -> {"term", "places", "runs": {run: answer}}
    unexpected: set[str] = set()
    errors: list[dict] = []
    for b, view in enumerate(batches, 1):
        system = _dumps(view)
        allowed = {c["term"].casefold(): c for c in view["candidates"]}
        for run in range(1, RUNS + 1):
            order = _order([c["term"] for c in view["candidates"]], stem, b, run)
            prompt = f"{instruction}\n\nCandidates (in this order):\n{_dumps(order)}"
            try:
                result = complete_json(system, prompt, SCHEMA, prompt_version=PROMPT_VERSION, effort=EFFORT)
            except LLMError as err:                 # LLMRefused included: recorded, the other runs go on
                errors.append({"batch": b, "run": run, "error": str(err)})
                say(f"batch {b}, run {run}: {err}")
                continue
            if result is None:
                errors.append({"batch": b, "run": run, "error": "the LLM was turned off during the pass"})
                continue
            for answer in result.get("terms") or []:
                key = str(answer.get("term") or "").strip().casefold()
                if key not in allowed:
                    unexpected.add(str(answer.get("term") or "").strip())
                    continue
                slot = answers.setdefault(key, {"term": allowed[key]["term"], "places": allowed[key]["places"],
                                                "runs": {}})
                slot["runs"].setdefault(run, answer)          # the first answer for a term in a run counts

    order = {"confirmed": 0, "assumed": 1, "ambiguous": 2}
    terms = sorted((judge(s["term"], [s["runs"][r] for r in sorted(s["runs"])], known, s["places"])
                    for s in answers.values()), key=lambda e: (order[e["status"]], e["term"].casefold()))
    answered = {t["term"].casefold() for t in terms}
    glossary = {
        "file": stem, "generated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M"), "model": model_name(),
        "prompt_version": PROMPT_VERSION, "effort": EFFORT, "runs": RUNS, "batches": len(batches),
        "counts": {s: sum(1 for t in terms if t["status"] == s) for s in order},
        "terms": terms,
        "not_returned": sorted((c["term"] for b in batches for c in b["candidates"]
                                if c["term"].casefold() not in answered), key=str.casefold),
        "unexpected_terms": sorted(unexpected, key=str.casefold),
        "errors": errors,
    }
    out = Path(out_dir or os.getenv("PBI_OUTPUT_DIR") or ROOT / "outputs")
    out.mkdir(parents=True, exist_ok=True)
    dest = out / f"{stem}_glossary.json"
    dest.write_text(json.dumps(glossary, indent=2, ensure_ascii=False), encoding="utf-8")
    c = glossary["counts"]
    say(f"{dest}: {c['confirmed']} confirmed, {c['assumed']} assumed, {c['ambiguous']} ambiguous, "
        f"{len(glossary['not_returned'])} not returned" + (f", {len(errors)} failed runs" if errors else ""))
    return glossary
