"""pbi_insights/llm/glossary.py with complete_json replaced by a fake (no API, no key): the view, the batching, the
evidence check, confirmed vs ambiguous vs assumed, the two shuffled runs, the dry run and the CLI."""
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
                    {"table": "Branch", "name": "Region", "type": "String", "description": "Sales area", "folder": ""}],
        "measures": [
            {"name": "Total SOH", "table": "Stock", "folder": "KPIs", "format_string": "#,0",
             "dax": "SUM(Stock[SOH Qty]) -- stock on hand, units", "measures_used": []},
            {"name": "GIT Value", "table": "Stock", "folder": "", "format_string": "", "dax": "1 + " * 600},
            {"name": "Other Measure", "table": "Stock", "folder": "", "format_string": "", "dax": "2"},
        ],
        "pages": [{"name": "Overview", "slicers": [{"id": "OV-03", "field": "Branch[Region]"}], "visuals": [
            {"id": "OV-01", "title": "Total SOH by Region", "decorative": False, "measures": ["Total SOH"],
             "columns": ["Branch[Region]"], "filters": [], "slicers_on_page": ["Branch[Region]"]},
            {"id": "OV-02", "title": "", "decorative": True},
        ]}],
        "relationships": [{"from": "Stock[BranchID]", "to": "Branch[BranchID]"}],
        "rls_roles": ["Managers"],
        "candidates": {
            "uppercase_tokens": [
                {"token": "SOH", "count": 3, "places": ["column: Stock[SOH Qty]", "measure: Stock[Total SOH]",
                                                        "visual: OV-01"]},
                {"token": "GIT", "count": 1, "places": ["measure: Stock[GIT Value]"]}],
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


def term(name, meaning, evidence=(), confidence="medium", note=""):
    return {"term": name, "meaning": meaning, "note": note, "evidence": list(evidence), "confidence": confidence}


def prompt_terms(prompt: str) -> list[str]:
    return json.loads(prompt.split("Candidates (in this order):\n", 1)[1])


# ------------------------------------------------------------------------------------------------ the view
def test_view_keeps_only_what_the_glossary_needs():
    [view] = g.glossary_view(project_map())
    assert set(view) == {"candidates", "measures", "columns", "tables", "pages", "visuals"}
    assert [c["term"] for c in view["candidates"]] == ["SOH", "GIT", "Total"]          # SOH merged once
    assert view["candidates"][0]["places"] == ["column: Stock[SOH Qty]", "measure: Stock[Total SOH]",
                                               "visual: OV-01"]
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
    for left_out in ("Unused Col", "Sales area", "Other Measure", "relationships", "slicers", "BranchID"):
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
    small = g.glossary_view({**pm, "measures": pm["measures"][1:],
                             "candidates": {"uppercase_tokens": pm["candidates"]["uppercase_tokens"][1:]}})[0]
    limit = len(g._dumps(small)) + 10                    # room for T1-T3 together, never for T0's long DAX
    batches = g.glossary_view(pm, max_chars=limit)
    assert [[c["term"] for c in b["candidates"]] for b in batches] == [["T0"], ["T1", "T2", "T3"]]
    assert len(g._dumps(batches[0])) > limit and len(g._dumps(batches[1])) <= limit


def test_known_names_cover_every_kind_of_name():
    known = g.known_names(project_map())
    for name in ("Stock", "dbo.StockOnHand", "SOH Qty", "Stock[SOH Qty]", "Total SOH", "Stock[Total SOH]", "KPIs",
                 "Overview", "OV-01", "Total SOH by Region", "Managers"):
        assert name in known
    assert "" not in known


# ------------------------------------------------------------------------------------------------ the pass
def test_two_runs_per_batch_same_context_shuffled_candidates(monkeypatch, tmp_path):
    pm = big_map(12)
    _, fake, _ = ask(monkeypatch, tmp_path, lambda n, p: {"terms": []}, pm=pm)
    assert len(fake.calls) == 2
    first, second = fake.calls
    assert first["system"] == second["system"]                              # cached prefix for the second run
    assert sorted(prompt_terms(first["prompt"])) == sorted(prompt_terms(second["prompt"]))
    assert prompt_terms(first["prompt"]) != prompt_terms(second["prompt"])
    assert first["prompt"].startswith(g.PROMPT_FILE.read_text(encoding="utf-8").strip())
    assert first["effort"] == "medium" and first["prompt_version"] == g.PROMPT_VERSION
    assert first["schema"] == g.SCHEMA and schema_problem(g.SCHEMA) is None
    assert ("meaning: the shortest expansion or definition (at most 8 words), no explanation; put any explanation "
            "in a separate field note") in first["prompt"]
    item = g.SCHEMA["properties"]["terms"]["items"]
    assert item["properties"]["note"] == {"type": "string"} and "note" in item["required"]
    _, again, _ = ask(monkeypatch, tmp_path, lambda n, p: {"terms": []}, pm=pm)
    assert [c["prompt"] for c in again.calls] == [c["prompt"] for c in fake.calls]   # repeatable: disk cache hits


def test_confirmed_and_ambiguous(monkeypatch, tmp_path):
    def answer(n, prompt):
        if n == 1:
            return {"terms": [term("SOH", "Stock on hand", ["Total SOH", "Stock[SOH Qty]"], "high"),
                              term("GIT", "Goods in transit", ["GIT Value"]),
                              term("Total", "Sum of values", ["Total SOH"])]}
        return {"terms": [term("soh", "  stock ON hand ", ["Total SOH"], "high"),
                          term("GIT", "General inventory total", ["GIT Value"], "low")]}
    result, _, said = ask(monkeypatch, tmp_path, answer)
    by = {t["term"]: t for t in result["terms"]}
    assert by["SOH"]["status"] == "confirmed" and by["SOH"]["meaning"] == "Stock on hand"
    assert by["SOH"]["confidence"] == "high" and by["SOH"]["evidence"] == ["Total SOH", "Stock[SOH Qty]"]
    assert by["GIT"]["status"] == "ambiguous" and by["GIT"]["meanings"] == ["Goods in transit", "General inventory total"]
    assert "meaning" not in by["GIT"] and by["GIT"]["model_confidence"] == ["medium", "low"]
    assert by["Total"]["status"] == "ambiguous" and by["Total"]["found_in_runs"] == 1     # answered in one run only
    assert result["counts"] == {"confirmed": 1, "assumed": 0, "ambiguous": 2}
    saved = json.loads((tmp_path / "shop_glossary.json").read_text(encoding="utf-8"))
    assert saved["terms"] == result["terms"] and saved["model"] == "claude-sonnet-5-5"
    assert any("1 confirmed" in s for s in said)


@pytest.mark.parametrize("a, b, agree", [
    ("Stock on hand", "Stock on hand quantity", True),        # one word set inside the other
    ("Goods in transit", "Gift item tax", False),             # nothing in common
    ("Stock on hand", "  stock ON hand ", True),              # case and spaces
    ("Stock-on-hand.", "stock on hand", True),                # punctuation
    ("The value of the stock", "stock value", True),          # stop words
    ("Goods in transit stock value", "Goods in transit stock cost", True),  # Jaccard 3/5 = 0.6: the boundary
    ("Goods in transit value", "Goods in transit cost", False),  # Jaccard 2/4 = 0.5
    ("Goods in transit value", "Goods transit cost price", False),  # Jaccard 2/5 = 0.4, neither inside the other
    ("", "", False), ("of the", "of the", False),             # no words left: never agreement
])
def test_same_meaning(a, b, agree):
    assert g.same_meaning(a, b) is agree


def test_meaning_overlap_decides_confirmed_or_ambiguous(monkeypatch, tmp_path):
    def answer(n, prompt):
        if n == 1:
            return {"terms": [term("SOH", "Stock on hand", ["Total SOH"], note="units in the warehouse"),
                              term("GIT", "Goods in transit", ["GIT Value"])]}
        return {"terms": [term("SOH", "Stock on hand quantity", ["Total SOH"]),
                          term("GIT", "Gift item tax", ["GIT Value"])]}
    result, _, _ = ask(monkeypatch, tmp_path, answer)
    by = {t["term"]: t for t in result["terms"]}
    assert by["SOH"]["status"] == "confirmed" and by["SOH"]["meaning"] == "Stock on hand"    # first run's wording
    assert by["SOH"]["agreement"] == round(2 / 3, 2) and by["SOH"]["notes"] == ["units in the warehouse"]
    assert by["GIT"]["status"] == "ambiguous" and by["GIT"]["meanings"] == ["Goods in transit", "Gift item tax"]
    assert by["GIT"]["agreement"] == 0.0


def test_evidence_matches_ignoring_case_and_spaces(monkeypatch, tmp_path):
    def answer(n, prompt):
        return {"terms": [term("SOH", "Stock on hand", [" total soh ", "STOCK[SOH  QTY]", "kpis", "TotalSOH"])]}
    result, _, _ = ask(monkeypatch, tmp_path, answer)
    soh = result["terms"][0]
    assert soh["status"] == "confirmed" and soh["missing_evidence"] == []
    assert soh["evidence"] == ["Total SOH", "Stock[SOH Qty]", "KPIs"]          # the map's spelling, once each
    assert soh["confidence"] == "high"


def test_evidence_must_exist_in_the_map(monkeypatch, tmp_path):
    def answer(n, prompt):
        return {"terms": [term("GIT", "Goods in transit", ["GIT Value", "Transit Table"]),
                          term("SOH", "Stock on hand", ["Nowhere"]),
                          term("Total", "Sum", [])]}
    result, _, _ = ask(monkeypatch, tmp_path, answer)
    by = {t["term"]: t for t in result["terms"]}
    assert by["GIT"]["status"] == "assumed" and by["GIT"]["missing_evidence"] == ["Transit Table"]
    assert by["GIT"]["evidence"] == ["GIT Value"] and by["GIT"]["confidence"] == "medium"
    assert by["SOH"]["status"] == "assumed" and by["SOH"]["confidence"] == "low"
    assert by["Total"]["status"] == "confirmed" and by["Total"]["confidence"] == "low"     # no evidence, none false


def test_skipped_unexpected_and_failed_runs(monkeypatch, tmp_path):
    def answer(n, prompt):
        if n == 2:
            return LLMRefused("LLM refused (category: cyber)")
        return {"terms": [term("SOH", "Stock on hand", ["Total SOH"]), term("XYZ", "Not a candidate")]}
    result, _, said = ask(monkeypatch, tmp_path, answer)
    assert result["errors"] == [{"batch": 1, "run": 2, "error": "LLM refused (category: cyber)"}]
    assert result["terms"][0]["term"] == "SOH" and result["terms"][0]["status"] == "ambiguous"
    assert result["not_returned"] == ["GIT", "Total"] and result["unexpected_terms"] == ["XYZ"]
    assert any("LLM refused" in s for s in said)


def test_dry_run_makes_no_api_call(monkeypatch, tmp_path):
    def boom(*a, **k):
        raise AssertionError("the API must not be called in a dry run")
    monkeypatch.setattr(g, "complete_json", boom)
    monkeypatch.setattr(g, "enabled", boom)
    said: list[str] = []
    assert g.build_glossary(project_map(), "shop", dry_run=True, out_dir=tmp_path, say=said.append) is None
    [line] = said
    chars = len(g._dumps(g.glossary_view(project_map())[0]))
    assert f"{chars:,} characters" in line and f"about {chars // 4:,} tokens" in line and "1 batch(es)" in line
    assert not list(tmp_path.iterdir())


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
    assert all(not k.startswith("_") for k in view)


def test_cli_dry_run(pbit, capsys):
    cli = _load("build_glossary_cli", ROOT / "tools" / "build_glossary.py")
    assert cli.main([str(pbit), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "characters" in out and "tokens" in out and "batch(es)" in out
