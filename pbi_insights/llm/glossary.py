"""Glossary pass: what the abbreviations, codes and domain terms in a report's names mean, read from the report's
own metadata by Claude and checked in code.

    glossary_view(project_map)          the slim context, split into batches that each fit max_chars
    build_glossary(project_map, stem)   ask, check, write <outputs>/<stem>_glossary.json

Input is the project map of tools/dump_context.py (metadata only: names, DAX, no data rows).

Which candidates are sent: by default only those used in the report, following the chain from the report itself.
A measure is used when it is on a visual, in a visual, page or report filter, or in measures_used_all of such a
measure. A column is used when a used measure, a visual, a filter or a slicer uses it (the map has no filter or
slicer places: they count through the columns they filter). A table is used when it has a used column or a used
measure. A candidate is used when one of its places is a visual, a page, or a used measure, column or table; source
objects, folders and roles never make it used. all_candidates=True sends every candidate. The others are listed
under "not_sent".

The view holds the sent candidates (each with its places), the measures named in those places (name, table, folder,
format string, DAX cut to 1,500 characters, comments kept), the columns named in those places, every table with its
Power Query source tables, the page names and the visual titles. Other columns, relationships, slicers and visual
fields are left out. When the view is over max_chars, the candidates are split into batches; a candidate always
travels with all its places and the measures and columns they name.

Each batch is sent twice. The view is the system prompt (identical in both runs, so the second run reads it from
the prompt cache); the user prompt is pbi_insights/llm/prompts/glossary.md followed by the candidate terms in a
shuffled order (a different, repeatable order per run). The model answers every candidate with a kind
(abbreviation, code, domain_term, technical, ordinary_word), a short meaning (none for an ordinary word) and any
explanation in `note`; it may add multi-word phrases with kind "phrase". Then, in code:
  - ordinary words: a candidate every answering run calls ordinary_word goes to "ordinary_words", not "terms".
  - phrases: kept as terms when at least one cited name exists in the map, else listed in "phrases_dropped".
  - evidence: a leading place label ("table: ", "column: ", ...) is stripped from each cited name, then the name is
    matched to the map ignoring case, spaces, underscores and symbols such as emoji (name_key; the map's own
    spelling is kept). Names that match are the evidence, the others are listed in missing_evidence.
  - status, in this order: "single_run" when only one run answered the term; "ambiguous" when the two meanings
    differ; "assumed" when none of the cited names exists in the map (or nothing was cited); else "confirmed".
    Two meanings agree when their normalised word sets (lowercase, text in brackets removed, punctuation stripped,
    stop words dropped, a trailing "s" stripped from words over 3 letters) have Jaccard similarity >= 0.5 or one
    set contains the other; the first run's meaning is kept.
  - confidence: the lower of the evidence level (high = 2 or more existing names, medium = 1, low = 0) and the
    lowest model_confidence; a single_run term is capped at medium.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import random
import re
import unicodedata
from pathlib import Path
from typing import Any, Callable

from . import prices
from .client import ROOT, LLMError, complete_json, enabled, model_name

PROMPT_FILE = Path(__file__).parent / "prompts" / "glossary.md"
PROMPT_VERSION = "glossary-5"
DAX_LIMIT = 1500
RUNS = 2
EFFORT = "low"
MAX_CANDIDATES = 100                     # per batch, so the answer fits in one call's max_tokens
EVIDENCE_LIMIT = 3                       # names kept per answer (the schema cannot limit array length)
NOTE_LIMIT = 200                         # characters of a note kept
THINKING_TOKENS = 2000                   # max_tokens allowance for thinking at low effort, per call
TOKENS_PER_TERM = 120                    # max_tokens per candidate answered (a full answer; ordinary words are less)
SIMILAR = 0.5                            # Jaccard similarity of the two runs' meaning words that counts as agreement
STOP_WORDS = frozenset({"a", "an", "the", "of", "on", "in", "for", "and", "or", "to", "by", "with"})
KINDS = ("abbreviation", "code", "domain_term", "technical", "ordinary_word", "phrase")
LEVELS = ("low", "medium", "high")
PLACE_LABELS = ("table", "column", "measure", "page", "visual", "source", "folder", "role")
SCHEMA = {                               # an ordinary word is only {term, kind}; every other answer has all fields
    "type": "object",
    "properties": {"terms": {"type": "array", "items": {"anyOf": [
        {"type": "object",
         "properties": {"term": {"type": "string"}, "kind": {"type": "string", "enum": ["ordinary_word"]}},
         "required": ["term", "kind"],
         "additionalProperties": False},
        {"type": "object",
         "properties": {
             "term": {"type": "string"},
             "kind": {"type": "string", "enum": [k for k in KINDS if k != "ordinary_word"]},
             "meaning": {"type": "string"},
             "note": {"type": "string"},
             "evidence": {"type": "array", "items": {"type": "string"}},
             "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
         },
         "required": ["term", "kind", "meaning", "note", "evidence", "confidence"],
         "additionalProperties": False},
    ]}}},
    "required": ["terms"],
    "additionalProperties": False,
}


def _ref(table: str, name: str) -> str:
    return f"{table}[{name}]"            # the same form as tools/dump_context.ref, which writes the places


def _dumps(obj: Any) -> str:
    """The exact text sent: compact JSON, so the size check and the request agree."""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


# ------------------------------------------------------------------------------------------------ candidates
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


def _filters(project_map: dict) -> list[dict]:
    """Every report, page and visual filter in the map."""
    filters = list(project_map.get("report_filters") or [])
    for p in project_map.get("pages", []):
        filters += p.get("filters") or []
        for v in p.get("visuals", []):
            filters += v.get("filters") or []
    return filters


def report_measures(project_map: dict) -> set[str]:
    """Names of the measures the report uses: on a visual, in a visual, page or report filter, and every measure
    in measures_used_all of those (followed through measures_used as well, for a map without measures_used_all).
    A measure only another unused measure needs is not one of them."""
    measures = {m["name"]: m for m in project_map.get("measures", [])}
    by_ref = {_ref(m["table"], m["name"]): m["name"] for m in measures.values()}
    roots = {name for p in project_map.get("pages", []) for v in p.get("visuals", [])
             for name in v.get("measures") or [] if name in measures}
    roots |= {by_ref[f["field"]] for f in _filters(project_map)
              if f.get("field_kind") == "Measure" and f.get("field") in by_ref}
    used, todo = set(), list(roots)
    while todo:
        name = todo.pop()
        if name in used or name not in measures:
            continue
        used.add(name)
        m = measures[name]
        todo += list(m.get("measures_used_all") or []) + list(m.get("measures_used") or [])
    return used


def used_columns(project_map: dict, measures_in_use: set[str] | None = None) -> set[str]:
    """Table[Column] of every column a used measure (report_measures), a visual, a filter (report, page, visual) or
    a slicer uses."""
    measures_in_use = report_measures(project_map) if measures_in_use is None else measures_in_use
    used: set[str] = set()
    for m in project_map.get("measures", []):
        if m["name"] in measures_in_use:
            used.update(m.get("columns_used") or [])
            used.update(m.get("base_columns") or [])
    for p in project_map.get("pages", []):
        for s in p.get("slicers") or []:
            used.update(s.get("fields") or ([s["field"]] if s.get("field") else []))
        for v in p.get("visuals", []):
            for col in v.get("columns") or []:
                inner = re.fullmatch(r"[A-Za-z]+\((.+)\)", col)      # an implicit aggregate: Sum(Table[Column])
                used.add(col)
                if inner:
                    used.add(inner.group(1))
    used.update(f["field"] for f in _filters(project_map) if f.get("field") and f.get("field_kind") != "Measure")
    return used


def used_tables(project_map: dict, columns_in_use: set[str] | None = None,
                measures_in_use: set[str] | None = None) -> set[str]:
    """Tables with a used column (used_columns) or a used measure (report_measures). Tables are found through the
    map's own column and measure lists, never by splitting Table[Name]."""
    measures_in_use = report_measures(project_map) if measures_in_use is None else measures_in_use
    columns_in_use = used_columns(project_map, measures_in_use) if columns_in_use is None else columns_in_use
    column_table = {_ref(c["table"], c["name"]): c["table"] for c in project_map.get("columns", [])}
    tables = {column_table[ref] for ref in columns_in_use if ref in column_table}
    tables.update(m["table"] for m in project_map.get("measures", []) if m["name"] in measures_in_use)
    return tables


def used_in_report(places: list[str], columns_in_use: set[str], tables_in_use: set[str] = frozenset(),
                   measure_refs_in_use: set[str] = frozenset()) -> bool:
    for place in places:
        label, _, rest = place.partition(": ")
        if label in ("visual", "page"):
            return True
        if label == "measure" and rest in measure_refs_in_use:
            return True
        if label == "column" and rest in columns_in_use:
            return True
        if label == "table" and rest in tables_in_use:
            return True
    return False


def select_candidates(project_map: dict, all_candidates: bool = False) -> tuple[list[dict], list[dict]]:
    """(sent, not_sent): every candidate marked used_in_report; only the used ones are sent unless all_candidates."""
    measures_in_use = report_measures(project_map)
    columns_in_use = used_columns(project_map, measures_in_use)
    tables_in_use = used_tables(project_map, columns_in_use, measures_in_use)
    measure_refs = {_ref(m["table"], m["name"]) for m in project_map.get("measures", [])
                    if m["name"] in measures_in_use}
    sent, not_sent = [], []
    for cand in candidates(project_map):
        used = used_in_report(cand["places"], columns_in_use, tables_in_use, measure_refs)
        cand = {**cand, "used_in_report": used}
        (sent if all_candidates or cand["used_in_report"] else not_sent).append(cand)
    return sent, not_sent


# ------------------------------------------------------------------------------------------------ the view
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


def glossary_view(project_map: dict, max_chars: int = 200_000, all_candidates: bool = False) -> list[dict]:
    """The glossary context as a list of batches (one when everything fits in max_chars characters of compact
    JSON), for the candidates select_candidates sends. A candidate is never split from its places, nor from the
    measures and columns its places name; a single candidate that does not fit on its own gets a batch anyway."""
    by_place: dict[str, tuple[str, dict]] = {}
    for m in project_map.get("measures", []):
        by_place[f"measure: {_ref(m['table'], m['name'])}"] = ("measures", _measure_entry(m))
    for c in project_map.get("columns", []):
        by_place[f"column: {_ref(c['table'], c['name'])}"] = ("columns", _column_entry(c))
    shared = _shared(project_map)
    base = len(_dumps({"candidates": [], "measures": [], "columns": [], **shared}))
    sent, _ = select_candidates(project_map, all_candidates)

    batches: list[dict] = []
    current: dict | None = None
    for selected in sent:
        cand = {"term": selected["term"], "places": selected["places"]}
        needed = [(place, *by_place[place]) for place in cand["places"] if place in by_place]

        def cost(batch: dict) -> int:          # characters this candidate adds to `batch` (+1 per comma)
            extra = len(_dumps(cand)) + 1
            return extra + sum(len(_dumps(entry)) + 1 for place, _, entry in needed if place not in batch["seen"])

        if current is not None and current["candidates"] and (current["size"] + cost(current) > max_chars
                                                              or len(current["candidates"]) >= MAX_CANDIDATES):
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


def strip_place_label(name: str) -> str:
    """'column: Stock[Qty]' -> 'Stock[Qty]'; 'source: Stock <- dbo.Stock' -> 'dbo.Stock' (the cited source)."""
    text = str(name).strip()
    label, sep, rest = text.partition(":")
    if sep and label.strip().lower() in PLACE_LABELS:
        text = rest.strip()
        if label.strip().lower() == "source" and "<-" in text:
            text = text.split("<-", 1)[1].strip()
    return text


def name_key(name: str) -> str:
    """How cited names are matched to the map: place label stripped; case, spaces and underscores ignored; symbols
    ignored (emoji, currency and math signs: Unicode categories S*, with emoji joiners and variation selectors).
    Punctuation such as % & / ( ) [ ] - . is kept, so "Var" and "Var %" stay different names."""
    text = strip_place_label(name)
    kept = "".join(c for c in text if not (unicodedata.category(c)[0] == "S" or unicodedata.category(c) == "Cf"
                                           or "︀" <= c <= "️"))
    return re.sub(r"[\s_]+", "", kept).casefold()


def meaning_words(meaning: str) -> set[str]:
    """Normalised words of a meaning: lowercase, text in brackets removed, punctuation stripped, stop words dropped,
    a trailing "s" stripped from words longer than 3 letters."""
    text = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", str(meaning).lower())
    words = re.sub(r"[^\w\s]|_", " ", text).split()
    return {w[:-1] if len(w) > 3 and w.endswith("s") else w for w in words if w not in STOP_WORDS}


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


def _level(value: Any) -> str | None:
    return value if value in LEVELS else None


def judge(term: str, runs: list[dict], known: dict[str, str], places: list[str] | None = None,
          used: bool | None = None) -> dict:
    """One glossary entry from the answers of the runs that returned this term (one per run). `known` maps
    name_key(name) to the map's own spelling."""
    meanings = [str(a.get("meaning") or "").strip() for a in runs]
    cited = list(dict.fromkeys(str(e).strip() for a in runs
                               for e in (a.get("evidence") or [])[:EVIDENCE_LIMIT] if str(e).strip()))
    found = list(dict.fromkeys(known[name_key(e)] for e in cited if name_key(e) in known))
    missing = [e for e in cited if name_key(e) not in known]
    if len(runs) < RUNS:
        status = "single_run"
    elif not all(same_meaning(meanings[0], m) for m in meanings[1:]):
        status = "ambiguous"
    else:
        status = "assumed" if not found else "confirmed"
    entry: dict = {"term": term, "status": status, "kinds": [a.get("kind") for a in runs]}
    if status == "ambiguous":
        entry["meanings"] = meanings
    else:
        entry["meaning"] = meanings[0]                       # the first run's wording
    model_levels = [lvl for lvl in (_level(a.get("confidence")) for a in runs) if lvl]
    evidence_level = "high" if len(found) >= 2 else ("medium" if found else "low")
    confidence = min([evidence_level, *model_levels], key=LEVELS.index)
    if status == "single_run":
        confidence = min(confidence, "medium", key=LEVELS.index)
    notes = [str(a.get("note") or "").strip()[:NOTE_LIMIT] for a in runs]
    entry.update({
        "agreement": round(similarity(meanings[0], meanings[1]), 2) if len(meanings) == RUNS else None,
        "notes": [n for n in notes if n],
        "confidence": confidence, "evidence": found, "missing_evidence": missing,
        "model_confidence": [a.get("confidence") for a in runs], "found_in_runs": len(runs),
        "places": places or [], "used_in_report": used,
    })
    return entry


def sha256(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def fingerprint(project_map: dict, max_chars: int = 200_000, all_candidates: bool = False) -> str:
    """Hash of the project-map content this pass uses: the view it sends (candidates and their places, measures,
    columns, tables, pages, visual titles) and the names evidence is checked against. Equal fingerprints mean a
    saved glossary still describes the report."""
    return sha256({"view": glossary_view(project_map, max_chars, all_candidates),
                   "known": sorted(known_names(project_map))})


# ------------------------------------------------------------------------------------------------ the pass
def _order(terms: list[str], stem: str, batch: int, run: int) -> list[str]:
    order = list(terms)
    random.Random(f"{stem}|{batch}|{run}").shuffle(order)   # repeatable, so a rerun is served from the disk cache
    return order


def max_tokens_for(batch: dict) -> int:
    """max_tokens of one call: an allowance for thinking plus a full answer per candidate."""
    return THINKING_TOKENS + TOKENS_PER_TERM * len(batch["candidates"])


def _calls(project_map: dict, max_chars: int = 200_000, all_candidates: bool = False) -> list[tuple[int, int, int]]:
    """(system characters, user prompt characters, max_tokens) of every call the pass would make."""
    instruction = PROMPT_FILE.read_text(encoding="utf-8").strip()
    calls = []
    for view in glossary_view(project_map, max_chars, all_candidates):
        user = len(f"{instruction}\n\nCandidates (in this order):\n") + len(_dumps([c["term"] for c in view["candidates"]]))
        calls += [(len(_dumps(view)), user, max_tokens_for(view))] * RUNS
    return calls


def estimate_cost(project_map: dict, max_chars: int = 200_000, all_candidates: bool = False,
                  model: str | None = None) -> float:
    """Upper bound in USD of the pass (prices.estimate). Raises prices.PriceError for a model without a price."""
    return prices.estimate(model or model_name(), _calls(project_map, max_chars, all_candidates))


def build_glossary(project_map: dict, stem: str, dry_run: bool = False, *, max_chars: int = 200_000,
                   all_candidates: bool = False, out_dir: Path | None = None,
                   say: Callable[[str], None] = print) -> dict | None:
    """Ask for the glossary and write <out_dir>/<stem>_glossary.json. dry_run prints the size and the estimated
    cost only, without the API. A real run stops before the first call when the estimate is over
    LLM_MAX_COST_USD. Returns the glossary, or None for a dry run, when the LLM is off or when the cost guard
    stops it."""
    sent, not_sent = select_candidates(project_map, all_candidates)
    batches = glossary_view(project_map, max_chars, all_candidates)
    chars = sum(len(_dumps(b)) for b in batches)
    say(f"glossary view: {chars:,} characters, about {chars // 4:,} tokens, {len(batches)} batch(es), "
        f"{len(sent)} candidates sent, {len(not_sent)} not sent (not used in the report), {RUNS} runs per batch")
    model = model_name()
    try:
        estimated = estimate_cost(project_map, max_chars, all_candidates, model)
    except prices.PriceError as err:
        say(f"cost: {err}")
        return None
    say(f"glossary: estimated cost at most ${estimated:.4f} with {model} "
        f"(limit LLM_MAX_COST_USD ${prices.max_cost():.2f})")
    if dry_run:
        return None
    if not enabled():
        say("the LLM is off (LLM_PROVIDER=none): nothing was sent")
        return None
    if estimated > prices.max_cost():
        say(f"glossary not built: the estimated cost ${estimated:.4f} is over LLM_MAX_COST_USD "
            f"${prices.max_cost():.2f}; nothing was sent")
        return None

    meter = prices.Meter()
    instruction = PROMPT_FILE.read_text(encoding="utf-8").strip()
    known = {name_key(n): n for n in sorted(known_names(project_map))}
    used = {c["term"].casefold(): c["used_in_report"] for c in sent}
    answers: dict[str, dict] = {}                   # term (casefold) -> {"term", "places", "runs": {run: answer}}
    phrases: dict[str, dict] = {}                   # the same for kind "phrase" answers that are not candidates
    unexpected: set[str] = set()
    errors: list[dict] = []
    for b, view in enumerate(batches, 1):
        system = _dumps(view)
        allowed = {c["term"].casefold(): c for c in view["candidates"]}
        for run in range(1, RUNS + 1):
            order = _order([c["term"] for c in view["candidates"]], stem, b, run)
            prompt = f"{instruction}\n\nCandidates (in this order):\n{_dumps(order)}"
            try:
                result = complete_json(system, prompt, SCHEMA, prompt_version=PROMPT_VERSION, effort=EFFORT,
                                       max_tokens=max_tokens_for(view), meter=meter)
            except LLMError as err:                 # LLMRefused included: recorded, the other runs go on
                errors.append({"batch": b, "run": run, "error": str(err)})
                say(f"batch {b}, run {run}: {err}")
                continue
            if result is None:
                errors.append({"batch": b, "run": run, "error": "the LLM was turned off during the pass"})
                continue
            for answer in result.get("terms") or []:
                name = str(answer.get("term") or "").strip()
                key = name.casefold()
                if key in allowed:
                    slot = answers.setdefault(key, {"term": allowed[key]["term"], "places": allowed[key]["places"],
                                                    "runs": {}})
                elif answer.get("kind") == "phrase" and name:
                    slot = phrases.setdefault(key, {"term": name, "places": [], "runs": {}})
                else:
                    unexpected.add(name)
                    continue
                slot["runs"].setdefault(run, answer)          # the first answer for a term in a run counts

    def runs_of(slot: dict) -> list[dict]:
        return [slot["runs"][r] for r in sorted(slot["runs"])]

    terms, ordinary = [], []
    for key, slot in answers.items():
        runs = runs_of(slot)
        if all(a.get("kind") == "ordinary_word" for a in runs):
            ordinary.append(slot["term"])
        else:
            terms.append(judge(slot["term"], runs, known, slot["places"], used.get(key)))
    kept_phrases, dropped_phrases = [], []
    for slot in phrases.values():
        entry = judge(slot["term"], runs_of(slot), known)
        (kept_phrases if entry["evidence"] else dropped_phrases).append(entry if entry["evidence"] else slot["term"])
    statuses = {"confirmed": 0, "assumed": 1, "ambiguous": 2, "single_run": 3}
    terms = sorted(terms + kept_phrases, key=lambda e: (statuses[e["status"]], e["term"].casefold()))
    answered = set(answers)
    glossary = {
        "file": stem, "generated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M"), "model": model_name(),
        "prompt_version": PROMPT_VERSION, "fingerprint": fingerprint(project_map, max_chars, all_candidates),
        "effort": EFFORT, "runs": RUNS, "batches": len(batches),
        "estimated_cost_usd": round(estimated, 6), "cost": meter.as_dict(),
        "counts": {**{s: sum(1 for t in terms if t["status"] == s) for s in statuses},
                   "ordinary_words": len(ordinary), "phrases_kept": len(kept_phrases),
                   "phrases_dropped": len(dropped_phrases), "sent": len(sent), "not_sent": len(not_sent)},
        "terms": terms,
        "ordinary_words": sorted(ordinary, key=str.casefold),
        "phrases_dropped": sorted(dropped_phrases, key=str.casefold),
        "not_returned": sorted((c["term"] for c in sent if c["term"].casefold() not in answered), key=str.casefold),
        "not_sent": sorted((c["term"] for c in not_sent), key=str.casefold),
        "unexpected_terms": sorted(unexpected, key=str.casefold),
        "errors": errors,
    }
    out = Path(out_dir or os.getenv("PBI_OUTPUT_DIR") or ROOT / "outputs")
    out.mkdir(parents=True, exist_ok=True)
    dest = out / f"{stem}_glossary.json"
    dest.write_text(json.dumps(glossary, indent=2, ensure_ascii=False), encoding="utf-8")
    c = glossary["counts"]
    say(f"{dest}: {c['confirmed']} confirmed, {c['assumed']} assumed, {c['ambiguous']} ambiguous, "
        f"{c['single_run']} single run, {c['ordinary_words']} ordinary words, {c['phrases_kept']} phrases, "
        f"{len(glossary['not_returned'])} not returned, {c['not_sent']} not sent"
        + (f", {len(errors)} failed runs" if errors else ""))
    say(f"glossary: {meter.line()}")
    return glossary
