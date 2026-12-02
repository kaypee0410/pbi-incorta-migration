"""pbi_insights/llm/glossary.py with complete_json replaced by a fake (no API, no key): the view, the relevance
filter, the batching, the evidence check, kinds, phrases, the statuses, confidence, the two shuffled runs, the dry
run and the CLI."""
from __future__ import annotations

import importlib.util
import json
import zipfile
from pathlib import Path

import pytest

from pbi_insights.llm import glossary as g
from pbi_insights.llm.client import LLMRefused, schema_problem

ROOT = Path(__file__).resolve().parents[1]


def project_map() -> dict:
    """A small map in the shape tools/dump_context.py writes, with neutral names."""
    return {
        "tables": [{"name": "Stock", "power_query": {"source_tables": ["dbo.StockOnHand"]}},
                   {"name": "Branch", "power_query": None}],
        "columns": [{"table": "Stock", "name": "SOH Qty", "type": "Int64", "description": "", "folder": ""},
                    {"table": "Stock", "name": "Unused Col", "type": "String", "description": "", "folder": ""},
                    {"table": "Stock", "name": "ERP Code", "type": "String", "description": "", "folder": ""},
                    {"table": "Branch", "name": "Region", "type": "String", "description": "Sales area", "folder": ""}],
        "measures": [
            {"name": "Total SOH", "table": "Stock", "folder": "KPIs", "format_string": "#,0",
             "dax": "SUM(Stock[SOH Qty]) -- stock on hand, units", "measures_used": [],
             "columns_used": ["Stock[SOH Qty]"], "base_columns": ["Stock[SOH Qty]"]},
            {"name": "GIT Value", "table": "Stock", "folder": "", "format_string": "", "dax": "1 + " * 600},
            {"name": "Other Measure", "table": "Stock", "folder": "", "format_string": "", "dax": "2"},
        ],
        "pages": [{"name": "Overview", "filters": [],
                   "slicers": [{"id": "OV-03", "field": "Branch[Region]", "fields": ["Branch[Region]"]}],
                   "visuals": [
                       {"id": "OV-01", "title": "Total SOH by Region", "decorative": False,
                        "measures": ["Total SOH", "GIT Value"], "columns": ["Branch[Region]"], "filters": [],
                        "slicers_on_page": ["Branch[Region]"]},
                       {"id": "OV-02", "title": "", "decorative": True}]}],
        "report_filters": [],
        "relationships": [{"from": "Stock[BranchID]", "to": "Branch[BranchID]"}],
        "rls_roles": ["Managers"],
        "candidates": {
            "uppercase_tokens": [
                {"token": "SOH", "count": 3, "places": ["column: Stock[SOH Qty]", "measure: Stock[Total SOH]",
                                                        "visual: OV-01"]},
                {"token": "GIT", "count": 1, "places": ["measure: Stock[GIT Value]"]},
                {"token": "ERP", "count": 1, "places": ["column: Stock[ERP Code]"]}],
            "word_parts": [
                {"part": "Total", "count": 2, "places": ["measure: Stock[Total SOH]", "visual: OV-01"]},
                {"part": "SOH", "count": 3, "places": ["column: Stock[SOH Qty]", "measure: Stock[Total SOH]",
                                                       "visual: OV-01"]}],
        },
    }


class FakeLLM:
    """Stands in for complete_json: records every call and answers from a function of (call number, prompt)."""

    def __init__(self, answer):
        self.answer, self.calls = answer, []

    def __call__(self, system, prompt, schema, **kwargs):
        self.calls.append({"system": system, "prompt": prompt, "schema": schema, **kwargs})
        result = self.answer(len(self.calls), prompt)
        if isinstance(result, Exception):
            raise result
        return result


def ask(monkeypatch, tmp_path, answer, pm=None, **kwargs):
    fake = FakeLLM(answer)
    monkeypatch.setattr(g, "complete_json", fake)
    monkeypatch.setattr(g, "enabled", lambda: True)
    monkeypatch.setattr(g, "model_name", lambda: "claude-sonnet-5-5")
    said: list[str] = []
    result = g.build_glossary(pm or project_map(), "shop", out_dir=tmp_path, say=said.append, **kwargs)
    return result, fake, said


def term(name, meaning, evidence=(), confidence="high", note="", kind="abbreviation"):
    return {"term": name, "kind": kind, "meaning": meaning, "note": note, "evidence": list(evidence),
            "confidence": confidence}


def same_each_run(*terms):
    return lambda n, prompt: {"terms": list(terms)}


def prompt_terms(prompt: str) -> list[str]:
    return json.loads(prompt.split("Candidates (in this order):\n", 1)[1])


def by_term(result: dict) -> dict:
    return {t["term"]: t for t in result["terms"]}


# ------------------------------------------------------------------------------------------------ relevance
def test_used_columns_come_from_measures_visuals_filters_and_slicers():
    pm = project_map()
    pm["report_filters"] = [{"field": "Stock[Report Col]", "field_kind": "Column"}]
    pm["pages"][0]["filters"] = [{"field": "Stock[Page Col]", "field_kind": "Column"},
                                 {"field": "Stock[Total SOH]", "field_kind": "Measure"}]
    pm["pages"][0]["visuals"][0]["filters"] = [{"field": "Stock[Visual Col]", "field_kind": "Column"}]
    pm["pages"][0]["visuals"][0]["columns"] = ["Branch[Region]", "Sum(Stock[Agg Col])"]
    pm["pages"][0]["slicers"] = [{"id": "OV-03", "field": "Stock[Slicer Col]", "fields": ["Stock[Slicer Col]"]}]
    used = g.used_columns(pm)
    for col in ("Stock[SOH Qty]", "Branch[Region]", "Stock[Agg Col]", "Stock[Report Col]", "Stock[Page Col]",
                "Stock[Visual Col]", "Stock[Slicer Col]"):
        assert col in used
    assert "Stock[ERP Code]" not in used and "Stock[Total SOH]" not in used          # a measure filter is no column


def test_unused_erp_column_candidate_is_not_sent(monkeypatch, tmp_path):
    sent, not_sent = g.select_candidates(project_map())
    assert [c["term"] for c in sent] == ["SOH", "GIT", "Total"] and all(c["used_in_report"] for c in sent)
    assert [(c["term"], c["used_in_report"]) for c in not_sent] == [("ERP", False)]
    result, fake, _ = ask(monkeypatch, tmp_path, same_each_run())
    assert result["not_sent"] == ["ERP"] and result["counts"]["not_sent"] == 1
    assert all("ERP" not in prompt_terms(c["prompt"]) and "ERP Code" not in c["system"] for c in fake.calls)
    every, _, _ = ask(monkeypatch, tmp_path, same_each_run(), all_candidates=True)
    assert every["not_sent"] == []
    sent_all, _ = g.select_candidates(project_map(), all_candidates=True)
    assert {c["term"]: c["used_in_report"] for c in sent_all}["ERP"] is False       # marked, but sent


def chain_map() -> dict:
    """project_map() plus measures reached in every way the report can reach them, and two that it cannot."""
    pm = project_map()
    pm["tables"] += [{"name": t, "power_query": None}
                     for t in ("Calc", "Staging", "Filtered", "PageF", "ReportF", "Deep", "Nested", "Orphan")]
    pm["columns"] += [{"table": t, "name": c, "type": "String", "description": "", "folder": ""}
                      for t, c in (("Staging", "Raw"), ("Deep", "Leaf"), ("Orphan", "Lonely"))]
    pm["measures"] += [
        {"name": "Calc M", "table": "Calc", "dax": "[Deep M]", "measures_used": ["Deep M"],
         "measures_used_all": ["Deep M"]},                                            # on a visual
        {"name": "Deep M", "table": "Deep", "dax": "SUM(Deep[Leaf])", "columns_used": ["Deep[Leaf]"],
         "base_columns": ["Deep[Leaf]"]},                                             # reached through Calc M
        {"name": "Filter M", "table": "Filtered", "dax": "1"},                        # in a visual filter
        {"name": "Page M", "table": "PageF", "dax": "1"},                             # in a page filter
        {"name": "Report M", "table": "ReportF", "dax": "1"},                         # in a report filter
        {"name": "Inner M", "table": "Nested", "dax": "1"},                           # used only by Outer M ...
        {"name": "Outer M", "table": "Stock", "dax": "[Inner M] + SUM(Orphan[Lonely])",
         "measures_used": ["Inner M"], "measures_used_all": ["Inner M"],
         "columns_used": ["Orphan[Lonely]"], "base_columns": ["Orphan[Lonely]"]},     # ... which nothing uses
    ]
    visual = pm["pages"][0]["visuals"][0]
    visual["measures"] = ["Total SOH", "GIT Value", "Calc M"]
    visual["filters"] = [{"field": "Filtered[Filter M]", "field_kind": "Measure"}]
    pm["pages"][0]["filters"] = [{"field": "PageF[Page M]", "field_kind": "Measure"}]
    pm["report_filters"] = [{"field": "ReportF[Report M]", "field_kind": "Measure"}]
    return pm


def test_measures_are_used_only_through_the_report():
    pm = chain_map()
    assert g.report_measures(pm) == {"Total SOH", "GIT Value", "Calc M", "Deep M", "Filter M", "Page M", "Report M"}
    assert "Deep[Leaf]" in g.used_columns(pm)                     # through Calc M -> Deep M
    assert "Orphan[Lonely]" not in g.used_columns(pm)             # only the unused Outer M reads it


def test_used_tables_through_columns_and_measures():
    tables = g.used_tables(chain_map())
    assert tables == {"Stock", "Branch", "Calc", "Deep", "Filtered", "PageF", "ReportF"}
    assert not {"Nested", "Orphan", "Staging"} & tables          # an unused chain and an untouched table


def test_measure_places_count_only_for_used_measures():
    pm = chain_map()
    pm["candidates"]["uppercase_tokens"] += [
        {"token": "DEEP", "count": 1, "places": ["measure: Deep[Deep M]"]},      # reached through Calc M
        {"token": "INN", "count": 1, "places": ["measure: Nested[Inner M]"]},    # only the unused Outer M uses it
        {"token": "OTH", "count": 1, "places": ["measure: Stock[Other Measure]"]}]  # not used at all
    sent, not_sent = g.select_candidates(pm)
    assert "DEEP" in {c["term"] for c in sent}
    assert {"INN", "OTH"} <= {c["term"] for c in not_sent}


def test_a_table_name_counts_when_the_table_is_used():
    pm = project_map()
    pm["tables"].append({"name": "Staging", "power_query": {"source_tables": ["erp.STG_ITEMS"]}})
    pm["columns"].append({"table": "Staging", "name": "Raw", "type": "String", "description": "", "folder": ""})
    pm["candidates"]["uppercase_tokens"] += [
        {"token": "STK", "count": 1, "places": ["table: Stock"]},                       # Stock has a used column
        {"token": "BRN", "count": 1, "places": ["table: Branch"]},                      # Branch[Region] on a visual
        {"token": "STG", "count": 1, "places": ["table: Staging"]},                     # nothing in Staging is used
        {"token": "ITM", "count": 1, "places": ["source: Staging <- erp.STG_ITEMS"]},   # source objects stay unsent
        {"token": "KPI", "count": 1, "places": ["folder: KPIs"]},                       # folders too
        {"token": "MGR", "count": 1, "places": ["role: Managers"]}]                     # and roles
    sent, not_sent = g.select_candidates(pm)
    assert {"STK", "BRN"} <= {c["term"] for c in sent}
    assert {c["term"] for c in not_sent} == {"ERP", "STG", "ITM", "KPI", "MGR"}


def test_a_column_used_only_by_a_slicer_counts_as_used():
    pm = project_map()
    pm["candidates"]["uppercase_tokens"].append({"token": "RGN", "count": 1, "places": ["column: Branch[Region]"]})
    pm["pages"][0]["visuals"][0]["columns"] = []                                       # only the slicer uses it
    assert "RGN" in [c["term"] for c in g.select_candidates(pm)[0]]


# ------------------------------------------------------------------------------------------------ the view
def test_view_keeps_only_what_the_glossary_needs():
    [view] = g.glossary_view(project_map())
    assert set(view) == {"candidates", "measures", "columns", "tables", "pages", "visuals"}
    assert [c["term"] for c in view["candidates"]] == ["SOH", "GIT", "Total"]          # SOH merged once, ERP not sent
    assert view["candidates"][0] == {"term": "SOH", "places": ["column: Stock[SOH Qty]", "measure: Stock[Total SOH]",
                                                               "visual: OV-01"]}
    assert view["columns"] == [{"table": "Stock", "name": "SOH Qty", "type": "Int64"}]  # unused columns left out
    assert [m["name"] for m in view["measures"]] == ["Total SOH", "GIT Value"]         # Other Measure left out
    soh = view["measures"][0]
    assert soh == {"name": "Total SOH", "table": "Stock", "folder": "KPIs", "format_string": "#,0",
                   "dax": "SUM(Stock[SOH Qty]) -- stock on hand, units"}                 # DAX comment kept
    git = view["measures"][1]
    assert len(git["dax"]) == g.DAX_LIMIT and git["dax_cut"] is True
    assert view["tables"] == [{"name": "Stock", "source_tables": ["dbo.StockOnHand"]},
                              {"name": "Branch", "source_tables": []}]
    assert view["pages"] == ["Overview"]
    assert view["visuals"] == [{"id": "OV-01", "page": "Overview", "title": "Total SOH by Region"}]
    text = json.dumps(view)
    for left_out in ("Unused Col", "ERP Code", "Sales area", "Other Measure", "relationships", "slicers", "BranchID"):
        assert left_out not in text


def big_map(n: int = 30) -> dict:
    pm = project_map()
    pm["measures"] = [{"name": f"M{i}", "table": "Stock", "folder": "", "format_string": "", "dax": f"{i} + " * 100}
                      for i in range(n)]
    pm["candidates"] = {"uppercase_tokens": [
        {"token": f"T{chr(65 + i % 26)}{i}", "count": 2,
         "places": [f"measure: Stock[M{i}]", f"measure: Stock[M{(i + 1) % n}]", "visual: OV-01"]}
        for i in range(n)], "word_parts": []}
    return pm


def test_batching_keeps_each_candidate_with_its_places_and_measures():
    pm = big_map()
    whole = g.glossary_view(pm, max_chars=10**9)
    assert len(whole) == 1
    limit = len(g._dumps(whole[0])) // 4
    batches = g.glossary_view(pm, max_chars=limit)
    assert len(batches) > 1
    original = {c["token"]: c["places"] for c in pm["candidates"]["uppercase_tokens"]}
    seen = []
    for b in batches:
        assert len(g._dumps(b)) <= limit
        names = {m["name"] for m in b["measures"]}
        for c in b["candidates"]:
            seen.append(c["term"])
            assert c["places"] == original[c["term"]]                       # places never split
            for place in c["places"]:
                if place.startswith("measure: "):
                    assert place[len("measure: Stock["):-1] in names         # its measures travel with it
        assert b["pages"] == whole[0]["pages"] and b["tables"] == whole[0]["tables"]
    assert sorted(seen) == sorted(original)                                 # every candidate exactly once


def test_a_candidate_too_big_for_any_batch_gets_its_own():
    pm = project_map()
    pm["measures"] = [{"name": f"M{i}", "table": "Stock", "folder": "", "format_string": "",
                       "dax": ("x" * 1500) if i == 0 else "1"} for i in range(4)]
    pm["candidates"] = {"uppercase_tokens": [{"token": f"T{i}", "count": 1, "places": [f"measure: Stock[M{i}]"]}
                                             for i in range(4)], "word_parts": []}
    pm["pages"][0]["visuals"][0]["measures"] = [f"M{i}" for i in range(4)]       # so every candidate is used
    small = g.glossary_view({**pm, "measures": pm["measures"][1:],
                             "candidates": {"uppercase_tokens": pm["candidates"]["uppercase_tokens"][1:]}})[0]
    limit = len(g._dumps(small)) + 10                    # room for T1-T3 together, never for T0's long DAX
    batches = g.glossary_view(pm, max_chars=limit)
    assert [[c["term"] for c in b["candidates"]] for b in batches] == [["T0"], ["T1", "T2", "T3"]]
    assert len(g._dumps(batches[0])) > limit and len(g._dumps(batches[1])) <= limit


def test_fingerprint_follows_what_the_glossary_pass_uses(monkeypatch, tmp_path):
    base = g.fingerprint(project_map())
    assert g.fingerprint(project_map()) == base and len(base) == 64          # stable for the same report
    pm = project_map()
    pm["measures"][0]["dax"] += " + 0"                                        # Total SOH is in the view
    assert g.fingerprint(pm) != base
    pm = project_map()
    pm["tables"].append({"name": "Extra", "power_query": None})               # a new name to check evidence against
    assert g.fingerprint(pm) != base
    pm = project_map()
    pm["pages"][0]["filters"] = [{"field": "Branch[Region]", "field_kind": "Column", "condition": "x"}]
    assert g.fingerprint(pm) == base                                          # filter conditions are not sent
    result, _, _ = ask(monkeypatch, tmp_path, same_each_run())
    assert result["fingerprint"] == base


def test_known_names_cover_every_kind_of_name():
    known = g.known_names(project_map())
    for name in ("Stock", "dbo.StockOnHand", "SOH Qty", "Stock[SOH Qty]", "Total SOH", "Stock[Total SOH]", "KPIs",
                 "Overview", "OV-01", "Total SOH by Region", "Managers"):
        assert name in known
    assert "" not in known


# ------------------------------------------------------------------------------------------------ meanings
@pytest.mark.parametrize("a, b, agree", [
    ("Sales at reduced (discounted) prices", "Sales at reduced price", True),   # brackets and plurals
    ("Goods in transit", "Gift item tax", False),                               # nothing in common
    ("Stock on hand", "Stock on hand quantity", True),                          # one set inside the other
    ("Stock on hand", "  stock ON hand ", True),                                # case and spaces
    ("Stock-on-hand.", "stock on hand", True),                                  # punctuation
    ("The value of the stock, by branch", "stock value with branch", True),     # stop words incl. by, with
    ("Goods in transit value", "Goods in transit cost", True),                  # Jaccard 2/4 = 0.5: the boundary
    ("Goods in transit value", "Goods transit cost price", False),              # 2/5 = 0.4, neither inside
    ("Gas cost [estimate]", "gas costs", True),                                 # 'gas' (3 letters) keeps its s
    ("", "", False), ("of the", "of the", False),                               # no words left: never agreement
])
def test_same_meaning(a, b, agree):
    assert g.same_meaning(a, b) is agree


def test_meaning_words_normalise():
    assert g.meaning_words("Sales at reduced (discounted) prices") == {"sale", "at", "reduced", "price"}
    assert g.meaning_words("Units [estimated] by gas") == {"unit", "gas"}


# ------------------------------------------------------------------------------------------------ the pass
def test_two_runs_per_batch_same_context_shuffled_candidates(monkeypatch, tmp_path):
    pm = big_map(12)
    _, fake, _ = ask(monkeypatch, tmp_path, same_each_run(), pm=pm)
    assert len(fake.calls) == 2
    first, second = fake.calls
    assert first["system"] == second["system"]                              # cached prefix for the second run
    assert sorted(prompt_terms(first["prompt"])) == sorted(prompt_terms(second["prompt"]))
    assert prompt_terms(first["prompt"]) != prompt_terms(second["prompt"])
    assert first["prompt"].startswith(g.PROMPT_FILE.read_text(encoding="utf-8").strip())
    assert first["effort"] == "low" and first["prompt_version"] == "glossary-5"
    assert first["max_tokens"] == g.THINKING_TOKENS + g.TOKENS_PER_TERM * 12 and first["meter"] is not None
    assert first["schema"] == g.SCHEMA and schema_problem(g.SCHEMA) is None
    for line in ("An ordinary English word gets kind ordinary_word and nothing else.",
                 "meaning: the shortest expansion or definition (at most 8 words), no explanation. note: at most "
                 "one short sentence, or empty.",
                 "evidence: at most 3 exact names from the context.",
                 "Answer each candidate on its own; do not merge two candidates into one answer. You may add "
                 "phrases separately with kind 'phrase'.",
                 "For every candidate"):
        assert line in first["prompt"]
    ordinary, full = g.SCHEMA["properties"]["terms"]["items"]["anyOf"]
    assert ordinary["required"] == ["term", "kind"] and ordinary["properties"]["kind"]["enum"] == ["ordinary_word"]
    assert full["properties"]["kind"]["enum"] == ["abbreviation", "code", "domain_term", "technical", "phrase"]
    assert set(full["required"]) == {"term", "kind", "meaning", "note", "evidence", "confidence"}
    _, again, _ = ask(monkeypatch, tmp_path, same_each_run(), pm=pm)
    assert [c["prompt"] for c in again.calls] == [c["prompt"] for c in fake.calls]   # repeatable: disk cache hits


def test_statuses_confirmed_ambiguous_single_run(monkeypatch, tmp_path):
    def answer(n, prompt):
        if n == 1:
            return {"terms": [term("SOH", "Stock on hand", ["Total SOH", "Stock[SOH Qty]"], "high"),
                              term("GIT", "Goods in transit", ["GIT Value"], "medium"),
                              term("Total", "Sum of values", ["Total SOH"], "high", kind="technical")]}
        return {"terms": [term("soh", "  stock ON hand quantity ", ["Total SOH"], "high"),
                          term("GIT", "Gift item tax", ["GIT Value"], "low")]}
    result, _, said = ask(monkeypatch, tmp_path, answer)
    by = by_term(result)
    assert by["SOH"]["status"] == "confirmed" and by["SOH"]["meaning"] == "Stock on hand"   # first run's wording
    assert by["SOH"]["kinds"] == ["abbreviation", "abbreviation"] and by["SOH"]["used_in_report"] is True
    assert by["GIT"]["status"] == "ambiguous" and by["GIT"]["meanings"] == ["Goods in transit", "Gift item tax"]
    assert by["Total"]["status"] == "single_run" and by["Total"]["found_in_runs"] == 1     # second run left it out
    assert result["counts"]["confirmed"] == 1 and result["counts"]["ambiguous"] == 1
    assert result["counts"]["single_run"] == 1
    saved = json.loads((tmp_path / "shop_glossary.json").read_text(encoding="utf-8"))
    assert saved["terms"] == result["terms"] and saved["prompt_version"] == g.PROMPT_VERSION
    assert any("1 confirmed" in s and "1 single run" in s for s in said)


def test_single_run_after_a_failed_run_is_capped_at_medium(monkeypatch, tmp_path):
    def answer(n, prompt):
        if n == 2:
            return LLMRefused("LLM refused (category: cyber)")
        return {"terms": [term("SOH", "Stock on hand", ["Total SOH", "Stock[SOH Qty]"], "high"),
                          term("XYZ", "Not a candidate")]}
    result, _, said = ask(monkeypatch, tmp_path, answer)
    soh = by_term(result)["SOH"]
    assert soh["status"] == "single_run" and soh["confidence"] == "medium"        # high evidence, capped
    assert result["errors"] == [{"batch": 1, "run": 2, "error": "LLM refused (category: cyber)"}]
    assert result["not_returned"] == ["GIT", "Total"] and result["unexpected_terms"] == ["XYZ"]
    assert any("LLM refused" in s for s in said)


@pytest.mark.parametrize("evidence_names, model, expected", [
    (["Total SOH", "Stock[SOH Qty]"], ("high", "high"), "high"),
    (["Total SOH", "Stock[SOH Qty]"], ("high", "low"), "low"),      # the lowest model rating wins
    (["Total SOH"], ("high", "high"), "medium"),                    # one existing name: medium at most
    (["Total SOH", "Stock[SOH Qty]"], ("medium", "high"), "medium"),
])
def test_confidence_is_the_lower_of_evidence_and_model(monkeypatch, tmp_path, evidence_names, model, expected):
    def answer(n, prompt):
        return {"terms": [term("SOH", "Stock on hand", evidence_names, model[n - 1])]}
    result, _, _ = ask(monkeypatch, tmp_path, answer)
    soh = by_term(result)["SOH"]
    assert soh["status"] == "confirmed" and soh["confidence"] == expected
    assert soh["model_confidence"] == list(model)


def test_place_label_citations_match(monkeypatch, tmp_path):
    cited = [["table: Stock", "column: Stock[SOH Qty]", "MEASURE:  total soh"],          # 3 per answer at most
             ["source: Stock <- dbo.StockOnHand", "visual: OV-01", "page: Overview"]]
    result, _, _ = ask(monkeypatch, tmp_path, lambda n, p: {"terms": [term("SOH", "Stock on hand", cited[n - 1])]})
    soh = by_term(result)["SOH"]
    assert soh["evidence"] == ["Stock", "Stock[SOH Qty]", "Total SOH", "dbo.StockOnHand", "OV-01", "Overview"]
    assert soh["missing_evidence"] == [] and soh["status"] == "confirmed"
    assert g.strip_place_label("table: Stock") == "Stock" and g.strip_place_label("Ratio: 2") == "Ratio: 2"


def test_evidence_matches_ignoring_case_and_spaces(monkeypatch, tmp_path):
    result, _, _ = ask(monkeypatch, tmp_path, same_each_run(
        term("SOH", "Stock on hand", [" total soh ", "STOCK[SOH  QTY]", "kpis", "TotalSOH"])))
    soh = by_term(result)["SOH"]
    assert soh["status"] == "confirmed" and soh["missing_evidence"] == []
    assert soh["evidence"] == ["Total SOH", "Stock[SOH Qty]", "KPIs"]          # the map's spelling, once each


@pytest.mark.parametrize("cited, in_map", [
    ("Prior Year", "Prior_Year"),                     # underscore = space
    ("prior_year", "Prior Year"),
    ("KPI_Measures", "📊 KPI_Measures"),              # emoji ignored
    ("KPI Measures[Unit Count]", "📊 KPI_Measures[Unit Count]"),
    ("Avg /Unit", "Avg $/Unit"),                      # currency sign ignored
    ("Expired EOP Stock", "Expired+EOP_Stock"),       # math sign ignored
    ("table: KPI Measures", "📊 KPI_Measures"),       # with a place label
    ("✅ Done Flag", "Done Flag"),                    # a symbol on the cited side
])
def test_name_key_ignores_underscores_and_symbols(cited, in_map):
    assert g.name_key(cited) == g.name_key(in_map)


@pytest.mark.parametrize("a, b", [
    ("Sales Var", "Sales Var %"),                     # punctuation is kept
    ("Stock[Qty]", "Stock Qty"),                      # brackets are kept
    ("Unit-Count", "Unit Count"),
])
def test_name_key_keeps_punctuation(a, b):
    assert g.name_key(a) != g.name_key(b)


def test_evidence_matches_underscores_and_emoji_names(monkeypatch, tmp_path):
    pm = project_map()
    pm["tables"] += [{"name": "Prior_Year", "power_query": None}, {"name": "📊 KPI_Measures", "power_query": None}]
    result, _, _ = ask(monkeypatch, tmp_path, same_each_run(
        term("SOH", "Stock on hand", ["Prior Year", "KPI Measures", "Total SOH"])), pm=pm)
    soh = by_term(result)["SOH"]
    assert soh["evidence"] == ["Prior_Year", "📊 KPI_Measures", "Total SOH"] and soh["missing_evidence"] == []


def test_assumed_only_when_no_cited_name_exists(monkeypatch, tmp_path):
    result, _, _ = ask(monkeypatch, tmp_path, same_each_run(
        term("GIT", "Goods in transit", ["GIT Value", "Transit Table"], "medium"),   # one valid, one invalid
        term("SOH", "Stock on hand", ["Nowhere", "Neither"]),                       # none valid
        term("Total", "Sum", [])))                                                   # nothing cited
    by = by_term(result)
    assert by["GIT"]["status"] == "confirmed" and by["GIT"]["evidence"] == ["GIT Value"]
    assert by["GIT"]["missing_evidence"] == ["Transit Table"] and by["GIT"]["confidence"] == "medium"
    assert by["SOH"]["status"] == "assumed" and by["SOH"]["confidence"] == "low"
    assert by["Total"]["status"] == "assumed"


def test_ordinary_words_are_listed_apart(monkeypatch, tmp_path):
    def answer(n, prompt):
        return {"terms": [term("Total", "", kind="ordinary_word"),
                          term("GIT", "Goods in transit", ["GIT Value"], kind="ordinary_word" if n == 1 else "code"),
                          term("SOH", "Stock on hand", ["Total SOH"])]}
    result, _, _ = ask(monkeypatch, tmp_path, answer)
    assert result["ordinary_words"] == ["Total"] and "Total" not in by_term(result)
    git = by_term(result)["GIT"]
    assert git["kinds"] == ["ordinary_word", "code"]                 # the runs disagree on the kind: still a term
    assert result["counts"]["ordinary_words"] == 1


def test_phrases_are_kept_only_with_existing_evidence(monkeypatch, tmp_path):
    result, _, _ = ask(monkeypatch, tmp_path, same_each_run(
        term("SOH", "Stock on hand", ["Total SOH"]),
        term("Stock On Hand Total", "Total units in stock", ["column: Stock[SOH Qty]"], kind="phrase"),
        term("Gross Margin", "Sales minus cost", ["Margin Table"], kind="phrase"),
        term("Random Term", "Not a phrase", ["Total SOH"], kind="domain_term")))
    by = by_term(result)
    phrase = by["Stock On Hand Total"]
    assert phrase["kinds"] == ["phrase", "phrase"] and phrase["status"] == "confirmed"
    assert phrase["places"] == [] and phrase["used_in_report"] is None
    assert result["phrases_dropped"] == ["Gross Margin"] and "Gross Margin" not in by
    assert result["unexpected_terms"] == ["Random Term"]                # not a candidate and not a phrase
    assert result["counts"]["phrases_kept"] == 1 and result["counts"]["phrases_dropped"] == 1


def test_dry_run_makes_no_api_call(monkeypatch, tmp_path):
    def boom(*a, **k):
        raise AssertionError("the API must not be called in a dry run")
    monkeypatch.setattr(g, "complete_json", boom)
    monkeypatch.setattr(g, "enabled", boom)
    said: list[str] = []
    assert g.build_glossary(project_map(), "shop", dry_run=True, out_dir=tmp_path, say=said.append) is None
    line, cost = said
    chars = len(g._dumps(g.glossary_view(project_map())[0]))
    assert f"{chars:,} characters" in line and f"about {chars // 4:,} tokens" in line and "1 batch(es)" in line
    assert "3 candidates sent, 1 not sent" in line
    assert cost == (f"glossary: estimated cost at most ${g.estimate_cost(project_map()):.4f} with claude-haiku-5-5 "
                    f"(limit LLM_MAX_COST_USD $0.10)")
    assert not list(tmp_path.iterdir())


# ------------------------------------------------------------------------------------------------ cost
def test_estimate_counts_two_runs_per_batch_at_their_max_tokens():
    from pbi_insights.llm import prices
    [view] = g.glossary_view(project_map())
    calls = g._calls(project_map())
    assert len(calls) == g.RUNS and all(c[0] == len(g._dumps(view)) and c[2] == g.max_tokens_for(view) for c in calls)
    assert g.estimate_cost(project_map()) == pytest.approx(prices.estimate("claude-haiku-5-5", calls))
    assert g.estimate_cost(project_map(), model="claude-sonnet-5-5") > 10 * g.estimate_cost(project_map())


def test_at_most_100_candidates_per_batch():
    pm = big_map(130)
    batches = g.glossary_view(pm, max_chars=10**9)
    assert [len(b["candidates"]) for b in batches] == [100, 30]


def test_cost_limit_stops_before_any_call(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_MAX_COST_USD", "0.000001")
    result, fake, said = ask(monkeypatch, tmp_path, same_each_run())
    assert result is None and fake.calls == [] and not list(tmp_path.iterdir())
    assert "over LLM_MAX_COST_USD $0.00; nothing was sent" in said[-1]


def test_unknown_model_price_stops_before_any_call(monkeypatch, tmp_path):
    fake = FakeLLM(same_each_run())
    monkeypatch.setattr(g, "complete_json", fake)
    monkeypatch.setattr(g, "enabled", lambda: True)
    monkeypatch.setattr(g, "model_name", lambda: "claude-unknown")
    said: list[str] = []
    assert g.build_glossary(project_map(), "shop", out_dir=tmp_path, say=said.append) is None
    assert fake.calls == [] and "no price for model 'claude-unknown'" in said[-1]


def test_actual_cost_is_stored(monkeypatch, tmp_path):
    def answer(n, prompt):
        answer.meter.add("claude-haiku-5-5", {"input_tokens": 100, "output_tokens": 200,
                                              "cache_creation_input_tokens": 1000 if n == 1 else 0,
                                              "cache_read_input_tokens": 0 if n == 1 else 1000})
        return {"terms": [term("SOH", "Stock on hand", ["Total SOH"])]}
    fake = FakeLLM(answer)

    def complete_json(system, prompt, schema, **kw):
        answer.meter = kw["meter"]
        return fake(system, prompt, schema, **kw)
    monkeypatch.setattr(g, "complete_json", complete_json)
    monkeypatch.setattr(g, "enabled", lambda: True)
    said: list[str] = []
    result = g.build_glossary(project_map(), "shop", out_dir=tmp_path, say=said.append)
    cost = result["cost"]
    assert cost["calls"] == 2 and cost["input_tokens"] == 200 and cost["output_tokens"] == 400
    assert cost["cost_usd"] == pytest.approx((200 * 0.10 + 400 * 0.50 + 1000 * 0.125 + 1000 * 0.01) / 1e6, abs=1e-6)
    assert result["estimated_cost_usd"] >= cost["cost_usd"]
    assert said[-1].startswith("glossary: actual cost $")
    assert json.loads((tmp_path / "shop_glossary.json").read_text(encoding="utf-8"))["cost"] == cost


def test_ordinary_words_need_only_term_and_kind(monkeypatch, tmp_path):
    result, _, _ = ask(monkeypatch, tmp_path, same_each_run(
        {"term": "Total", "kind": "ordinary_word"},
        term("SOH", "Stock on hand", ["Total SOH", "Stock[SOH Qty]", "KPIs", "Stock"], note="x" * 500)))
    assert result["ordinary_words"] == ["Total"]
    soh = by_term(result)["SOH"]
    assert soh["evidence"] == ["Total SOH", "Stock[SOH Qty]", "KPIs"]          # at most 3 names per answer
    assert soh["notes"] == ["x" * g.NOTE_LIMIT] * 2


def test_llm_off_sends_nothing(monkeypatch, tmp_path):
    monkeypatch.setattr(g, "enabled", lambda: False)
    monkeypatch.setattr(g, "complete_json", lambda *a, **k: pytest.fail("called while off"))
    said: list[str] = []
    assert g.build_glossary(project_map(), "shop", out_dir=tmp_path, say=said.append) is None
    assert "LLM is off" in said[-1] and not list(tmp_path.iterdir())


# ------------------------------------------------------------------------------------------------ with dump_context
def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def pbit(tmp_path_factory) -> Path:
    model = _load("dump_context_test_model", ROOT / "tests" / "test_dump_context.py")
    path = tmp_path_factory.mktemp("gloss") / "shop.pbit"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("DataModelSchema", json.dumps(model.tmsl()).encode("utf-16-le"))
        z.writestr("Report/Layout", json.dumps(model.layout()).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    return path


def test_places_written_by_dump_context_are_understood(pbit):
    dump = _load("dump_context_for_glossary", ROOT / "tools" / "dump_context.py")
    pm = dump.project_map(pbit)
    [view] = g.glossary_view(pm)
    kpi = next(c for c in view["candidates"] if c["term"] == "KPI")
    assert "measure: Orders[Price KPI]" in kpi["places"]
    assert "Price KPI" in {m["name"] for m in view["measures"]}
    assert "Branch[Channel]" in g.used_columns(pm)                     # the test page's slicer field


def test_cli_dry_run(pbit, capsys):
    cli = _load("build_glossary_cli", ROOT / "tools" / "build_glossary.py")
    assert cli.main([str(pbit), "--dry-run"]) == 0
    default = capsys.readouterr().out
    assert cli.main([str(pbit), "--dry-run", "--all-candidates"]) == 0
    every = capsys.readouterr().out
    assert "batch(es)" in default and "0 not sent" in every
