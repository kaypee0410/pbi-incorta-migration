"""pbi_insights/llm/meanings.py with complete_json replaced by a fake (no API, no key): scope, level order and
batching, dependency meanings passed to the parent, the prompts, the terms check, the confidence rule, failed
batches, the dry run and the CLI."""
from __future__ import annotations

import importlib.util
import json
import zipfile
from pathlib import Path

import pytest

from pbi_insights.llm import meanings as mn
from pbi_insights.llm.client import LLMRefused, schema_problem

ROOT = Path(__file__).resolve().parents[1]


def measure(name, table="Inv", dax="1", uses=(), columns=(), visuals=()):
    return {"name": name, "table": table, "folder": "", "format_string": "#,0", "dax": dax,
            "measures_used": list(uses), "measures_used_all": list(uses), "columns_used": list(columns),
            "base_columns": list(columns), "visuals": list(visuals)}


def project_map() -> dict:
    """Stock Value + GIT Value (level 0) -> Combined Stock (1) -> Inventory KPI (2, on a visual); Orphan unused."""
    return {
        "tables": [{"name": "Inv", "power_query": None}, {"name": "Region", "power_query": None}],
        "columns": [{"table": "Inv", "name": c, "type": "Double", "description": "", "folder": ""}
                    for c in ("Value", "Transit", "Status")]
                   + [{"table": "Region", "name": c, "type": "String", "description": "", "folder": ""}
                      for c in ("Area", "Channel")],
        "measures": [
            measure("Stock Value", dax="SUM(Inv[Value]) -- stock on hand", columns=["Inv[Value]"]),
            measure("GIT Value", dax="SUM(Inv[Transit])", columns=["Inv[Transit]"]),
            measure("Combined Stock", dax="[Stock Value] + [GIT Value]", uses=["Stock Value", "GIT Value"]),
            measure("Inventory KPI", dax="[Combined Stock] * 1", uses=["Combined Stock"], visuals=["OV-01"]),
            measure("Orphan", dax="2"),
        ],
        "measure_order": {"order": [
            {"name": "GIT Value", "level": 0, "uses": []}, {"name": "Orphan", "level": 0, "uses": []},
            {"name": "Stock Value", "level": 0, "uses": []},
            {"name": "Combined Stock", "level": 1, "uses": ["Stock Value", "GIT Value"]},
            {"name": "Inventory KPI", "level": 2, "uses": ["Combined Stock"]}], "cycles": []},
        "pages": [{"name": "Overview",
                   "filters": [{"level": "Page", "field": "Region[Area]", "field_kind": "Column",
                                "condition": "Region[Area] IN ('North')"}],
                   "slicers": [{"id": "OV-02", "field": "Region[Channel]", "fields": ["Region[Channel]"]}],
                   "visuals": [{"id": "OV-01", "title": "Inventory by Area", "decorative": False,
                                "measures": ["Inventory KPI"], "columns": ["Region[Area]"],
                                "filters": [{"level": "Visual", "field": "Inv[Status]", "field_kind": "Column",
                                             "condition": "Inv[Status] = 'Active'"}]}]},
                  {"name": "Other", "filters": [{"level": "Page", "field": "Region[Channel]",
                                                 "field_kind": "Column", "condition": "Region[Channel] = 'Web'"}],
                   "slicers": [], "visuals": []}],
        "report_filters": [], "rls_roles": [],
    }


GLOSSARY = {
    "prompt_version": "glossary-4",
    "terms": [
        {"term": "SOH", "status": "confirmed", "meaning": "Stock on hand", "confidence": "high"},
        {"term": "GIT", "status": "confirmed", "meaning": "Goods in transit", "confidence": "medium"},
        {"term": "AMB", "status": "ambiguous", "meanings": ["Ambient goods", "Ambassador sales"],
         "confidence": "high"},
        {"term": "ONE", "status": "single_run", "meaning": "One run only", "confidence": "medium"},
    ],
    "ordinary_words": ["Total", "Value"],
}


def answer(name, meaning=None, terms=(), confidence="high", assumptions=(), context=(), shown_with=()):
    return {"measure": name, "business_meaning": meaning or f"meaning of {name}", "calculation": f"calc of {name}",
            "calculation_terms": list(terms), "context_terms": list(context), "shown_with": list(shown_with),
            "assumptions": list(assumptions), "confidence": confidence}


class FakeLLM:
    """Stands in for complete_json: answers every measure of the prompt (or per a custom function)."""

    def __init__(self, respond=None):
        self.calls, self.respond = [], respond

    def __call__(self, system, prompt, schema, **kwargs):
        self.calls.append({"system": system, "prompt": prompt, "schema": schema, **kwargs})
        names = [m["name"] for m in contexts(prompt)]
        result = self.respond(len(self.calls), names) if self.respond else {"measures": [answer(n) for n in names]}
        if isinstance(result, Exception):
            raise result
        return result


def contexts(prompt: str) -> list[dict]:
    return json.loads(prompt.split("\n", 1)[1])


def run(monkeypatch, tmp_path, respond=None, pm=None, glossary=GLOSSARY, **kwargs):
    if glossary is not None:
        (tmp_path / "shop_glossary.json").write_text(json.dumps(glossary), encoding="utf-8")
    fake = FakeLLM(respond)
    monkeypatch.setattr(mn, "complete_json", fake)
    monkeypatch.setattr(mn, "enabled", lambda: True)
    monkeypatch.setattr(mn, "model_name", lambda: "claude-sonnet-5-5")
    said: list[str] = []
    result = mn.build_meanings(pm or project_map(), "shop", out_dir=tmp_path, say=said.append, **kwargs)
    return result, fake, said


# ------------------------------------------------------------------------------------------------ scope and order
def test_scope_is_the_report_chain_unless_all_measures():
    assert mn.measures_in_scope(project_map()) == (
        ["Stock Value", "GIT Value", "Combined Stock", "Inventory KPI"], ["Orphan"])
    assert mn.measures_in_scope(project_map(), all_measures=True)[1] == []


def test_levels_lowest_first_and_at_most_25_per_batch():
    pm = project_map()
    extra = [measure(f"Base {i:02d}") for i in range(30)]
    pm["measures"] += extra
    pm["measure_order"]["order"] += [{"name": m["name"], "level": 0, "uses": []} for m in extra]
    pm["measures"].append(measure("Loop", uses=["Loop2"]))
    pm["measure_order"]["cycles"] = ["Loop"]
    plan = mn.plan_batches(pm, [m["name"] for m in pm["measures"]])
    assert [b["level"] for b in plan] == [0, 0, 1, 2, None]           # cycles last
    assert [len(b["measures"]) for b in plan] == [25, 8, 1, 1, 1]       # 3 + 30 = 33 measures at level 0
    assert all(len(b["measures"]) <= mn.BATCH_SIZE == 25 for b in plan)
    assert [mn.max_tokens_for(b) for b in plan[:2]] == [mn.THINKING_TOKENS + 25 * mn.TOKENS_PER_MEASURE,
                                                        mn.THINKING_TOKENS + 8 * mn.TOKENS_PER_MEASURE]


def test_calls_follow_levels_and_pass_dependency_meanings(monkeypatch, tmp_path):
    result, fake, _ = run(monkeypatch, tmp_path)
    assert [[m["name"] for m in contexts(c["prompt"])] for c in fake.calls] == [
        ["GIT Value", "Stock Value"], ["Combined Stock"], ["Inventory KPI"]]
    total = contexts(fake.calls[1]["prompt"])[0]
    assert total["measures_used"] == [{"name": "Stock Value", "business_meaning": "meaning of Stock Value"},
                                      {"name": "GIT Value", "business_meaning": "meaning of GIT Value"}]
    kpi = contexts(fake.calls[2]["prompt"])[0]
    assert kpi["measures_used"] == [{"name": "Combined Stock", "business_meaning": "meaning of Combined Stock"}]
    assert len({c["system"] for c in fake.calls}) == 1                  # one cached system prompt
    assert all(c["effort"] == "low" and c["prompt_version"] == "meanings-3" for c in fake.calls)
    assert [c["max_tokens"] for c in fake.calls] == [mn.THINKING_TOKENS + n * mn.TOKENS_PER_MEASURE for n in (2, 1, 1)]
    assert all(c["meter"] is fake.calls[0]["meter"] for c in fake.calls)     # one meter for the pass
    assert [e["measure"] for e in result["measures"]] == ["GIT Value", "Stock Value", "Combined Stock",
                                                          "Inventory KPI"]
    assert result["out_of_scope"] == ["Orphan"] and result["counts"]["written"] == 4
    saved = json.loads((tmp_path / "shop_meanings.json").read_text(encoding="utf-8"))
    assert saved["measures"] == result["measures"] and saved["glossary_prompt_version"] == "glossary-4"


def test_all_measures_sends_the_unused_ones_too(monkeypatch, tmp_path):
    result, fake, _ = run(monkeypatch, tmp_path, all_measures=True)
    assert "Orphan" in [m["name"] for c in fake.calls for m in contexts(c["prompt"])]
    assert result["out_of_scope"] == []


# ------------------------------------------------------------------------------------------------ prompts
def test_system_prompt_has_the_instructions_and_the_glossary():
    system = mn.system_prompt(GLOSSARY)
    assert system.startswith(mn.PROMPT_FILE.read_text(encoding="utf-8").strip())
    for line in ("business_meaning: 1-2 sentences", "no DAX function names", "say what is unknown instead of guessing",
                 "Do not say the measure follows slicers or filters; only mention filters when the measure ignores, "
                 "removes or overrides them, or adds its own.",
                 "calculation_terms:", "context_terms:", "shown_with:", "never put these in assumptions"):
        assert line in system
    assert "terms_used" not in system
    item = mn.SCHEMA["properties"]["measures"]["items"]
    assert {"calculation_terms", "context_terms", "shown_with"} <= set(item["required"])
    assert "terms_used" not in item["properties"]
    assert mn.glossary_context(GLOSSARY) == {
        "confirmed": [{"term": "SOH", "meaning": "Stock on hand"}, {"term": "GIT", "meaning": "Goods in transit"}],
        "uncertain": [{"term": "AMB", "meanings": ["Ambient goods", "Ambassador sales"]},
                      {"term": "ONE", "meanings": ["One run only"]}]}
    assert '"Total"' not in system and "ordinary" not in system.split("Glossary of this report")[1]
    assert schema_problem(mn.SCHEMA) is None


def test_fingerprint_follows_the_report_and_the_glossary(monkeypatch, tmp_path):
    base = mn.fingerprint(project_map(), GLOSSARY)
    assert mn.fingerprint(project_map(), GLOSSARY) == base and len(base) == 64
    pm = project_map()
    pm["pages"][0]["filters"][0]["condition"] = "Region[Area] IN ('South')"   # a filter the measure is shown with
    assert mn.fingerprint(pm, GLOSSARY) != base
    pm = project_map()
    pm["measures"][0]["dax"] += " + 0"
    assert mn.fingerprint(pm, GLOSSARY) != base
    lower = json.loads(json.dumps(GLOSSARY))
    lower["terms"][0]["confidence"] = "low"                                    # the checks read glossary confidence
    assert mn.fingerprint(project_map(), lower) != base
    assert mn.fingerprint(project_map(), {**GLOSSARY, "ordinary_words": ["Total"]}) != base
    result, _, _ = run(monkeypatch, tmp_path)
    assert result["fingerprint"] == base


def test_measure_context_carries_visuals_filters_and_slicers():
    kpi = mn.measure_context(project_map(), "Inventory KPI", {"Combined Stock": "all stock"})
    assert kpi["shown_on"] == [{"page": "Overview", "visual": "Inventory by Area"}]
    assert {(f["field"], f["condition"]) for f in kpi["filters"]} == {
        ("Region[Area]", "Region[Area] IN ('North')"), ("Inv[Status]", "Inv[Status] = 'Active'")}   # not page Other
    assert kpi["slicer_fields"] == ["Region[Channel]"]
    assert kpi["measures_used"] == [{"name": "Combined Stock", "business_meaning": "all stock"}]
    stock = mn.measure_context(project_map(), "Stock Value", {})
    assert stock["dax"] == "SUM(Inv[Value]) -- stock on hand"                                    # comments kept
    assert stock["columns_used"] == ["Inv[Value]"] and stock["shown_on"] == [] and stock["filters"] == []


# ------------------------------------------------------------------------------------------------ checks
MAP_KEYS = {mn.name_key(n) for n in mn.known_names(project_map())}


@pytest.mark.parametrize("model, terms, context, expected", [
    ("high", ["SOH"], [], "high"),
    ("high", ["GIT"], [], "medium"),                 # a medium-confidence calculation term pulls it down
    ("high", ["SOH", "GIT"], [], "medium"),          # the lowest calculation term counts
    ("high", ["AMB"], [], "medium"),                 # an uncertain calculation term caps at medium
    ("high", ["ONE"], [], "medium"),
    ("low", ["SOH"], [], "low"),                     # the model's own rating can be lower
    ("medium", [], [], "medium"),
    ("high", ["SOH"], ["AMB", "ONE"], "high"),       # uncertain context terms do not cap
    ("high", ["SOH"], ["GIT"], "high"),              # nor do medium context terms
    ("high", ["SOH", "AMB"], ["AMB"], "medium"),     # a term in both lists counts as a calculation term
])
def test_confidence_comes_from_the_model_and_calculation_terms_only(model, terms, context, expected):
    checked = mn.judge(answer("X", terms=terms, confidence=model, context=context), GLOSSARY, MAP_KEYS)
    assert checked["confidence"] == expected
    assert checked["uncertain_terms"] == [t for t in terms if t in ("AMB", "ONE")]
    assert checked["context_terms"] == [t for t in context if t not in terms]


def test_context_terms_are_kept_apart():
    checked = mn.judge(answer("X", terms=["SOH"], context=["AMB", "Region[Area]"]), GLOSSARY, MAP_KEYS)
    assert checked["calculation_terms"] == ["SOH"] and checked["context_terms"] == ["AMB", "Region[Area]"]
    assert checked["uncertain_context_terms"] == ["AMB"] and checked["uncertain_terms"] == []
    assert [(t["term"], t["role"]) for t in checked["glossary_terms"]] == [("SOH", "calculation"), ("AMB", "context")]


def test_unknown_terms_go_to_assumptions():
    checked = mn.judge(answer("X", terms=["soh", "Inv[Value]", "EBITDA"], context=["region", "Total", "O/S"],
                              assumptions=["values are in CAD"]), GLOSSARY, MAP_KEYS)
    assert checked["unknown_terms"] == ["EBITDA", "O/S"]   # glossary, map names and ordinary words are known
    assert checked["assumptions"] == ["values are in CAD", "'EBITDA' is not in the glossary or the report",
                                      "'O/S' is not in the glossary or the report"]
    assert [t["term"] for t in checked["glossary_terms"]] == ["SOH"]


def test_table_names_with_underscores_or_emoji_are_not_unknown():
    pm = project_map()
    pm["tables"] += [{"name": "Prior_Year", "power_query": None}, {"name": "📊 KPI_Measures", "power_query": None}]
    keys = {mn.name_key(n) for n in mn.known_names(pm)}
    checked = mn.judge(answer("X", terms=["KPI Measures"], context=["Prior Year", "Prior Yr"]), GLOSSARY, keys)
    assert checked["unknown_terms"] == ["Prior Yr"]                 # only the name that really is not in the map


def test_visual_filters_go_to_shown_with_not_assumptions(monkeypatch, tmp_path):
    def respond(n, names):
        return {"measures": [answer(x, shown_with=["one visual shows only month 9"] if x == "Inventory KPI" else [])
                             for x in names]}
    result, _, _ = run(monkeypatch, tmp_path, respond)
    kpi = next(m for m in result["measures"] if m["measure"] == "Inventory KPI")
    assert kpi["shown_with"] == ["one visual shows only month 9"] and kpi["assumptions"] == []


def test_a_failed_batch_leaves_the_parents_without_that_meaning(monkeypatch, tmp_path):
    def respond(n, names):
        if n == 1:
            return LLMRefused("LLM refused (category: cyber)")
        return {"measures": [answer(x) for x in names] + [answer("Not Asked")]}
    result, fake, said = run(monkeypatch, tmp_path, respond)
    total = contexts(fake.calls[1]["prompt"])[0]
    assert [u["business_meaning"] for u in total["measures_used"]] == [None, None]
    assert result["errors"][0]["error"] == "LLM refused (category: cyber)"
    assert result["not_returned"] == ["GIT Value", "Stock Value"]
    assert result["unexpected_measures"] == ["Not Asked"] and any("LLM refused" in s for s in said)


# ------------------------------------------------------------------------------------------------ dry run and guards
def test_dry_run_makes_no_api_call(monkeypatch, tmp_path):
    (tmp_path / "shop_glossary.json").write_text(json.dumps(GLOSSARY), encoding="utf-8")

    def boom(*a, **k):
        raise AssertionError("the API must not be called in a dry run")
    monkeypatch.setattr(mn, "complete_json", boom)
    monkeypatch.setattr(mn, "enabled", boom)
    said: list[str] = []
    assert mn.build_meanings(project_map(), "shop", dry_run=True, out_dir=tmp_path, say=said.append) is None
    line, cost = said
    assert "4 measures in scope, 1 not" in line and "3 batch(es) over 3 level(s)" in line and "tokens" in line
    assert cost == (f"meanings: estimated cost at most ${mn.estimate_cost(project_map(), GLOSSARY):.4f} with "
                    f"claude-haiku-5-5 (limit LLM_MAX_COST_USD $0.10)")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["shop_glossary.json"]


def test_missing_glossary(monkeypatch, tmp_path):
    result, fake, said = run(monkeypatch, tmp_path, glossary=None)
    assert result is None and fake.calls == [] and "run tools/build_glossary.py first" in said[0]
    said.clear()
    assert mn.build_meanings(project_map(), "shop", dry_run=True, out_dir=tmp_path, say=said.append) is None
    assert len(said) == 3 and "measures in scope" in said[1] and "estimated cost" in said[2]   # still the size


# ------------------------------------------------------------------------------------------------ cost
def test_estimate_and_the_placeholder_glossary():
    from pbi_insights.llm import prices
    with_glossary = mn.estimate_cost(project_map(), GLOSSARY)
    assert with_glossary > 0 and mn.estimate_cost(project_map(), GLOSSARY, model="claude-sonnet-5-5") > 10 * with_glossary
    placeholder = mn.placeholder_glossary(project_map())
    assert mn.estimate_cost(project_map(), None) == pytest.approx(mn.estimate_cost(project_map(), placeholder))
    plan = mn.plan_batches(project_map(), mn.measures_in_scope(project_map())[0])
    system = len(mn.system_prompt(GLOSSARY))
    first = (system, len(mn.user_prompt(project_map(), plan[0], {})), mn.max_tokens_for(plan[0]))
    assert with_glossary > prices.estimate("claude-haiku-5-5", [first])     # more calls, dependency allowance


def test_cost_limit_stops_before_any_call(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_MAX_COST_USD", "0.000001")
    result, fake, said = run(monkeypatch, tmp_path)
    assert result is None and fake.calls == [] and not (tmp_path / "shop_meanings.json").exists()
    assert "meanings not built" in said[-1] and "nothing was sent" in said[-1]


def test_assumptions_are_capped():
    checked = mn.judge(answer("X", assumptions=["one", "two", "three", "y" * 500]), GLOSSARY, MAP_KEYS)
    assert checked["assumptions"] == ["one", "two"]
    checked = mn.judge(answer("X", assumptions=["z" * 500], terms=["EBITDA"]), GLOSSARY, MAP_KEYS)
    assert checked["assumptions"] == ["z" * mn.ASSUMPTION_CHARS, "'EBITDA' is not in the glossary or the report"]


def test_actual_cost_is_stored(monkeypatch, tmp_path):
    (tmp_path / "shop_glossary.json").write_text(json.dumps(GLOSSARY), encoding="utf-8")
    fake = FakeLLM()

    def complete_json(system, prompt, schema, **kw):          # each call reports 1,000 in and 300 out
        kw["meter"].add("claude-haiku-5-5", {"input_tokens": 1000, "output_tokens": 300})
        return fake(system, prompt, schema, **kw)
    monkeypatch.setattr(mn, "complete_json", complete_json)
    monkeypatch.setattr(mn, "enabled", lambda: True)
    said: list[str] = []
    result = mn.build_meanings(project_map(), "shop", out_dir=tmp_path, say=said.append)
    cost = result["cost"]
    assert (cost["calls"], cost["input_tokens"], cost["output_tokens"]) == (3, 3000, 900)
    assert cost["cost_usd"] == pytest.approx((3000 * 0.10 + 900 * 0.50) / 1e6, abs=1e-6)
    assert result["estimated_cost_usd"] == pytest.approx(mn.estimate_cost(project_map(), GLOSSARY), abs=1e-6)
    assert said[-1].startswith("meanings: actual cost $")
    assert json.loads((tmp_path / "shop_meanings.json").read_text(encoding="utf-8"))["cost"] == cost


def test_llm_off_sends_nothing(monkeypatch, tmp_path):
    (tmp_path / "shop_glossary.json").write_text(json.dumps(GLOSSARY), encoding="utf-8")
    monkeypatch.setattr(mn, "enabled", lambda: False)
    monkeypatch.setattr(mn, "complete_json", lambda *a, **k: pytest.fail("called while off"))
    said: list[str] = []
    assert mn.build_meanings(project_map(), "shop", out_dir=tmp_path, say=said.append) is None
    assert "LLM is off" in said[-1] and not (tmp_path / "shop_meanings.json").exists()


# ------------------------------------------------------------------------------------------------ with dump_context
def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_cli_dry_run_on_a_real_project_map(tmp_path, capsys):
    model = _load("dump_context_test_model_meanings", ROOT / "tests" / "test_dump_context.py")
    pbit = tmp_path / "shop.pbit"
    with zipfile.ZipFile(pbit, "w") as z:
        z.writestr("DataModelSchema", json.dumps(model.tmsl()).encode("utf-16-le"))
        z.writestr("Report/Layout", json.dumps(model.layout()).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    cli = _load("build_meanings_cli", ROOT / "tools" / "build_meanings.py")
    assert cli.main([str(pbit), "--dry-run", "--out", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "run tools/build_glossary.py first" in out
    assert "3 measures in scope, 2 not" in out          # Price KPI -> Avg Price -> Total Amount; Loop A/B unused
    assert cli.main([str(pbit), "--dry-run", "--all-measures", "--out", str(tmp_path)]) == 0
    assert "5 measures in scope, 0 not" in capsys.readouterr().out
