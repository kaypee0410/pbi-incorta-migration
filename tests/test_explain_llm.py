"""--explain-llm: business meanings in the Measures sheet and a Glossary sheet, with the LLM mocked (complete_json
replaced in the glossary and meanings modules: no API, no key). Without the option, and whenever the LLM step is
off or fails, the workbook must be the one written today."""
from __future__ import annotations

import json

import openpyxl
import pytest

from pbi_insights import cli
from pbi_insights.llm import client, explain as ex, glossary as gl, meanings as mn
from pbi_insights.llm.client import LLMRefused
from pbi_insights.pipeline import Options, run

OLD_MEASURE_HEADERS = ["Measure", "Table", "Scope", "Used by insights", "DAX", "Plain-English logic",
                       "Generic SQL (on target views)", "Pattern", "Complexity", "Translation status",
                       "Depends on measures", "Base columns", "Format string", "Incorta formula", "Joins used", "Notes"]
NEW_MEASURE_HEADERS = ["Measure", "Table", "Scope", "Used by insights", "DAX", "Business meaning",
                       "How it's calculated", "Assumptions", "Confidence", "Logic steps",
                       "Generic SQL (on target views)", "Pattern", "Complexity", "Translation status",
                       "Depends on measures", "Base columns", "Format string", "Incorta formula", "Joins used", "Notes"]
SHEETS = ["Plan", "Tabs", "Insights", "Insight Lineage", "Sources", "Columns", "Relationships", "Measures",
          "Build Plan", "Target Views", "Insight SQL"]


# ------------------------------------------------------------------------------------------------ fakes
class Calls:
    def __init__(self):
        self.glossary, self.meanings = 0, 0


USAGE = {"input_tokens": 1000, "output_tokens": 100}           # what every faked call reports
CALL_COST = (1000 * 0.10 + 100 * 0.50) / 1e6                   # its price on claude-haiku-5-5


def fake_glossary(calls, fail=False):
    def complete_json(system, prompt, schema, **kw):
        calls.glossary += 1
        if fail:
            raise AssertionError("the glossary must be reused, not asked for again")
        kw["meter"].add("claude-haiku-5-5", USAGE)
        terms = json.loads(prompt.split("Candidates (in this order):\n", 1)[1])
        out = []
        for t in terms:
            if t in ("TY", "LY"):
                out.append({"term": t, "kind": "abbreviation", "meaning": "This year" if t == "TY" else "Last year",
                            "note": "", "evidence": [t], "confidence": "high"})
            else:
                out.append({"term": t, "kind": "ordinary_word"})
        return {"terms": out}
    return complete_json


def fake_meanings(calls, fail=False, refuse=()):
    def complete_json(system, prompt, schema, **kw):
        calls.meanings += 1
        if fail:
            raise AssertionError("the meanings must be reused, not asked for again")
        kw["meter"].add("claude-haiku-5-5", USAGE)
        names = [m["name"] for m in json.loads(prompt.split("\n", 1)[1])]
        if set(names) & set(refuse):
            raise LLMRefused("LLM refused (category: cyber)")
        return {"measures": [{"measure": n, "business_meaning": f"meaning of {n}", "calculation": f"calc of {n}",
                              "calculation_terms": ["TY"] if n == "TY" else [], "context_terms": [],
                              "shown_with": [], "assumptions": [f"assumption for {n}"], "confidence": "high"}
                             for n in names]}
    return complete_json


@pytest.fixture()
def llm(monkeypatch):
    """LLM on, never reading the developer's .env, with both passes answered by fakes."""
    monkeypatch.setattr(client, "_load_env", lambda: None)
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    calls = Calls()

    def install(glossary_fail=False, meanings_fail=False, refuse=()):
        calls.glossary = calls.meanings = 0                  # count the calls of the next run only
        monkeypatch.setattr(gl, "complete_json", fake_glossary(calls, glossary_fail))
        monkeypatch.setattr(mn, "complete_json", fake_meanings(calls, meanings_fail, refuse))
        return calls
    install()
    return install


@pytest.fixture()
def llm_off(monkeypatch):
    monkeypatch.setattr(client, "_load_env", lambda: None)
    monkeypatch.setenv("LLM_PROVIDER", "none")
    for module in (gl, mn):
        monkeypatch.setattr(module, "complete_json", lambda *a, **k: pytest.fail("called while the LLM is off"))


# ------------------------------------------------------------------------------------------------ helpers
def cells(path) -> dict[str, list[list]]:
    wb = openpyxl.load_workbook(path)
    return {ws.title: [[c.value for c in row] for row in ws.iter_rows()] for ws in wb.worksheets}


def table(sheet: list[list]) -> dict[str, dict]:
    head = sheet[0]
    return {row[0]: dict(zip(head, row)) for row in sheet[1:]}


def baseline(pbit, tmp_path):
    res = run(pbit, tmp_path / "off", Options())
    return res, cells(res.workbook)


def assert_same_as_today(res, base_res, base):
    got = cells(res.workbook)
    assert list(got) == list(base) == SHEETS
    for name in SHEETS[1:]:                         # the Plan sheet shows the run time and the warnings
        assert got[name] == base[name], name
    assert "llm" not in res.data and "llm" not in res.summary
    assert "llm" not in json.loads(res.json_path.read_text(encoding="utf-8"))


# ------------------------------------------------------------------------------------------------ without the option
def test_without_the_option_the_workbook_is_as_before(pbit, tmp_path, monkeypatch):
    monkeypatch.setattr(gl, "complete_json", lambda *a, **k: pytest.fail("no LLM call without --explain-llm"))
    res, base = baseline(pbit, tmp_path)
    assert list(base) == SHEETS and base["Measures"][0] == OLD_MEASURE_HEADERS
    assert not list((tmp_path / "off").glob("*_glossary.json")) and "llm" not in res.summary


def test_llm_off_writes_todays_workbook_with_a_warning(pbit, tmp_path, llm_off):
    base_res, base = baseline(pbit, tmp_path)
    res = run(pbit, tmp_path / "on", Options(explain_llm=True))
    assert_same_as_today(res, base_res, base)
    warning = next(w for w in res.warnings if w.startswith("Business meanings not added"))
    assert "LLM is off" in warning
    assert any(warning in str(v) for row in cells(res.workbook)["Plan"] for v in row)


def test_the_cost_limit_refuses_before_any_call(pbit, tmp_path, llm, monkeypatch):
    base_res, base = baseline(pbit, tmp_path)
    monkeypatch.setenv("LLM_MAX_COST_USD", "0.000001")
    calls = llm(glossary_fail=True, meanings_fail=True)
    res = run(pbit, tmp_path / "on", Options(explain_llm=True))
    assert_same_as_today(res, base_res, base)                        # today's workbook, nothing sent
    assert calls.glossary == 0 and calls.meanings == 0
    warning = next(w for w in res.warnings if w.startswith("Business meanings not added"))
    assert "over LLM_MAX_COST_USD $0.00; nothing was sent" in warning and "claude-haiku-5-5" in warning
    assert not list((tmp_path / "on").glob("*_glossary.json")) and not list((tmp_path / "on").glob("*_meanings.json"))


def test_a_model_without_a_price_is_refused(pbit, tmp_path, llm, monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "claude-unknown")
    calls = llm(glossary_fail=True, meanings_fail=True)
    res = run(pbit, tmp_path, Options(explain_llm=True))
    assert "llm" not in res.summary and calls.glossary == 0
    assert any("no price for model 'claude-unknown'" in w for w in res.warnings)


def test_the_cost_is_in_the_summary_the_files_and_the_plan_sheet(pbit, tmp_path, llm):
    res = run(pbit, tmp_path, Options(explain_llm=True))
    cost = res.summary["llm"]["cost"]
    saved = {k: json.loads((tmp_path / f"synthetic_{k}.json").read_text(encoding="utf-8")) for k in ("glossary", "meanings")}
    glossary_cost = saved["glossary"]["cost"]["cost_usd"]
    meanings_cost = saved["meanings"]["cost"]["cost_usd"]
    assert glossary_cost == pytest.approx(2 * CALL_COST, abs=1e-6)              # two runs, one batch
    assert meanings_cost == pytest.approx(saved["meanings"]["cost"]["calls"] * CALL_COST, abs=1e-6)
    assert cost["model"] == "claude-haiku-5-5" and cost["limit_usd"] == 0.10
    assert cost["this_run_usd"] == pytest.approx(glossary_cost + meanings_cost, abs=1e-6)
    assert 0 < cost["this_run_usd"] <= cost["estimated_usd"] <= 0.10
    plan = "\n".join(str(v) for row in cells(res.workbook)["Plan"] for v in row if v)
    assert ("Business meanings" in plan and f"AI cost: ${cost['this_run_usd']:.4f} this run (glossary built "
            f"${glossary_cost:.4f}, meanings built ${meanings_cost:.4f}) · model claude-haiku-5-5" in plan)

    again = run(pbit, tmp_path, Options(explain_llm=True))                    # both reused: nothing spent
    cost2 = again.summary["llm"]["cost"]
    assert cost2["this_run_usd"] == 0 and cost2["estimated_usd"] == 0
    plan2 = "\n".join(str(v) for row in cells(again.workbook)["Plan"] for v in row if v)
    assert f"$0.0000 this run (glossary reused, built for ${glossary_cost:.4f}, meanings reused" in plan2


def test_a_failing_llm_step_writes_todays_workbook_with_a_warning(pbit, tmp_path, llm, monkeypatch):
    base_res, base = baseline(pbit, tmp_path)

    def broken(*a, **k):
        raise RuntimeError("glossary exploded")
    monkeypatch.setattr(ex.gl, "build_glossary", broken)
    res = run(pbit, tmp_path / "on", Options(explain_llm=True))
    assert_same_as_today(res, base_res, base)
    assert any("RuntimeError: glossary exploded" in w for w in res.warnings)


# ------------------------------------------------------------------------------------------------ with the option
def test_business_meanings_and_the_glossary_sheet(pbit, tmp_path, llm):
    _, base = baseline(pbit, tmp_path)
    res = run(pbit, tmp_path / "on", Options(explain_llm=True))
    got = cells(res.workbook)
    assert list(got) == SHEETS[:8] + ["Glossary"] + SHEETS[8:]
    for name in SHEETS[1:]:
        if name != "Measures":
            assert got[name] == base[name], name                     # only Measures changes
    assert got["Measures"][0] == NEW_MEASURE_HEADERS
    old, new = table(base["Measures"]), table(got["Measures"])
    assert list(new) == list(old)                                    # same measures, same order
    ty = new["TY"]
    assert ty["Business meaning"] == "meaning of TY" and ty["How it's calculated"] == "calc of TY"
    assert ty["Assumptions"] == "assumption for TY"
    assert ty["Confidence"] == "medium"          # model high; the TY glossary term is medium (one evidence name)
    assert new["Total"]["Confidence"] == "high"  # no glossary term in its calculation
    for name, row in new.items():
        assert row["Logic steps"] == old[name]["Plain-English logic"]               # today's rule text, moved
        for col in OLD_MEASURE_HEADERS:
            if col != "Plain-English logic":
                assert row[col] == old[name][col], (name, col)
    unused = new["Unused"]                                           # out of scope: rule text, no confidence
    assert unused["Business meaning"] == old["Unused"]["Plain-English logic"] and unused["Confidence"] == "-"
    assert unused["How it's calculated"] is None and unused["Assumptions"] is None
    glossary = got["Glossary"]
    assert glossary[0] == ["Term", "Meaning", "Kind", "Status", "Confidence", "Evidence"]
    assert [r[:4] for r in glossary[1:]] == [["LY", "Last year", "abbreviation", "confirmed"],
                                             ["TY", "This year", "abbreviation", "confirmed"]]   # no ordinary words
    s = res.summary["llm"]
    assert s["measures_explained"] == 7 and s["reused"] == {"glossary": False, "meanings": False}
    assert (tmp_path / "on" / "synthetic_glossary.json").exists() and (tmp_path / "on" / "synthetic_meanings.json").exists()


def test_uncertain_terms_come_after_the_confirmed_ones(pbit, tmp_path, llm, monkeypatch):
    def answers(system, prompt, schema, **kw):
        terms = json.loads(prompt.split("Candidates (in this order):\n", 1)[1])
        run_no = answers.n = getattr(answers, "n", 0) + 1
        ty = "This year" if run_no == 1 else "Tax yield"                     # nothing in common: ambiguous
        return {"terms": [{"term": t, "kind": "abbreviation", "evidence": [t], "note": "", "confidence": "high",
                           "meaning": "Last year" if t == "LY" else ty}
                          for t in terms if t in ("TY", "LY")]}
    monkeypatch.setattr(gl, "complete_json", answers)
    rows = cells(run(pbit, tmp_path, Options(explain_llm=True)).workbook)["Glossary"][1:]
    assert [(r[0], r[3]) for r in rows] == [("LY", "confirmed"), ("TY", "ambiguous")]
    assert rows[1][1] == "1) This year\n2) Tax yield"


def test_current_files_are_reused(pbit, tmp_path, llm):
    run(pbit, tmp_path, Options(explain_llm=True))
    calls = llm(glossary_fail=True, meanings_fail=True)
    res = run(pbit, tmp_path, Options(explain_llm=True))
    assert calls.glossary == 0 and calls.meanings == 0
    assert res.summary["llm"]["reused"] == {"glossary": True, "meanings": True}
    assert table(cells(res.workbook)["Measures"])["TY"]["Business meaning"] == "meaning of TY"


def variant(folder, ty_dax=None, region_filter=None):
    """The synthetic report under the same file name, with TY's DAX or a report filter changed."""
    import zipfile

    from tests.conftest import layout, tmsl
    model, lay = tmsl(), layout()
    if ty_dax:
        for t in model["model"]["tables"]:
            for m in t.get("measures", []):
                if m["name"] == "TY":
                    m["expression"] = ty_dax
    if region_filter:
        lay["filters"] = json.dumps([{
            "name": "rf", "type": "Categorical",
            "expression": {"Column": {"Expression": {"SourceRef": {"Entity": "Store"}}, "Property": "Region"}},
            "filter": {"Version": 2, "From": [{"Name": "s", "Entity": "Store", "Type": 0}],
                       "Where": [{"Condition": {"In": {
                           "Expressions": [{"Column": {"Expression": {"SourceRef": {"Source": "s"}},
                                                       "Property": "Region"}}],
                           "Values": [[{"Literal": {"Value": f"'{region_filter}'"}}]]}}}]}}])
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "synthetic.pbit"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("DataModelSchema", json.dumps(model).encode("utf-16-le"))
        z.writestr("Report/Layout", json.dumps(lay).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    return path


def test_a_changed_report_is_rebuilt(pbit, tmp_path, llm):
    run(pbit, tmp_path, Options(explain_llm=True))
    changed = variant(tmp_path / "v2", ty_dax="CALCULATE([Total], Sales[Scenario] = 3)")   # same file name
    calls = llm()
    res = run(changed, tmp_path, Options(explain_llm=True))
    assert calls.glossary > 0 and calls.meanings > 0
    assert res.summary["llm"]["reused"] == {"glossary": False, "meanings": False}


def test_a_changed_filter_rebuilds_only_the_meanings(tmp_path, llm):
    run(variant(tmp_path / "v1", region_filter="East"), tmp_path, Options(explain_llm=True))
    calls = llm(glossary_fail=True)
    res = run(variant(tmp_path / "v2", region_filter="West"), tmp_path, Options(explain_llm=True))
    assert calls.glossary == 0 and calls.meanings > 0      # the glossary does not read filter conditions
    assert res.summary["llm"]["reused"] == {"glossary": True, "meanings": False}


def test_files_without_a_fingerprint_are_rebuilt(pbit, tmp_path, llm):
    run(pbit, tmp_path, Options(explain_llm=True))
    for kind in ("glossary", "meanings"):
        path = tmp_path / f"synthetic_{kind}.json"
        saved = json.loads(path.read_text(encoding="utf-8"))
        assert len(saved.pop("fingerprint")) == 64
        path.write_text(json.dumps(saved), encoding="utf-8")
    calls = llm()
    res = run(pbit, tmp_path, Options(explain_llm=True))
    assert calls.glossary > 0 and calls.meanings > 0
    assert res.summary["llm"]["reused"] == {"glossary": False, "meanings": False}


def test_an_old_glossary_is_rebuilt_and_the_meanings_follow_its_content(pbit, tmp_path, llm, monkeypatch):
    run(pbit, tmp_path, Options(explain_llm=True))
    path = tmp_path / "synthetic_glossary.json"

    def make_old():
        path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "prompt_version": "glossary-1"}),
                        encoding="utf-8")
    make_old()
    calls = llm(meanings_fail=True)
    res = run(pbit, tmp_path, Options(explain_llm=True))        # same answers: same glossary content
    assert calls.glossary > 0 and calls.meanings == 0
    assert res.summary["llm"]["reused"] == {"glossary": False, "meanings": True}

    make_old()
    calls = llm()
    renamed = fake_glossary(calls)
    monkeypatch.setattr(gl, "complete_json", lambda *a, **k: {"terms": [
        {**t, "meaning": "Twelve months to date"} if t["term"] == "TY" else t for t in renamed(*a, **k)["terms"]]})
    res = run(pbit, tmp_path, Options(explain_llm=True))        # TY now means something else
    assert calls.meanings > 0
    assert res.summary["llm"]["reused"] == {"glossary": False, "meanings": False}


def test_old_meanings_rebuild_only_the_meanings(pbit, tmp_path, llm):
    run(pbit, tmp_path, Options(explain_llm=True))
    path = tmp_path / "synthetic_meanings.json"
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "prompt_version": "meanings-1"}),
                    encoding="utf-8")
    calls = llm(glossary_fail=True)
    before = calls.meanings
    res = run(pbit, tmp_path, Options(explain_llm=True))
    assert calls.glossary == 0 and calls.meanings > before
    assert res.summary["llm"]["reused"] == {"glossary": True, "meanings": False}


def test_a_failed_meanings_batch_keeps_the_rule_text_for_its_measures(pbit, tmp_path, llm):
    llm(refuse=("Total",))
    res = run(pbit, tmp_path, Options(explain_llm=True))
    new = table(cells(res.workbook)["Measures"])
    assert new["Total"]["Confidence"] == "-" and new["Total"]["Business meaning"] == new["Total"]["Logic steps"]
    assert any(w.startswith("Business meanings: 1 batch(es) failed") for w in res.warnings)


def test_cli_flag(pbit, tmp_path, llm, capsys):
    assert cli.main([str(pbit), "--out", str(tmp_path), "--explain-llm", "--quiet"]) == 0
    out = capsys.readouterr().out
    assert "Business meanings: 7 measures" in out
    assert "AI cost:  $" in out and "this run (glossary built $" in out
    assert "Glossary" in openpyxl.load_workbook(tmp_path / "synthetic_migration_inventory.xlsx").sheetnames


def test_web_app_passes_the_checkbox(pbit, tmp_path, monkeypatch, llm_off):
    import app as webapp
    from tests.test_app import _run

    monkeypatch.setattr(webapp, "UPLOADS", tmp_path / "uploads")
    monkeypatch.setattr(webapp, "OUTPUTS", tmp_path / "outputs")
    webapp.app.config["TESTING"] = True
    web = webapp.app.test_client()
    page = web.get("/").data.decode()
    assert 'id="opt-llm" name="explain_llm">' in page                                     # unticked by default
    assert "Business meaning (AI: sends table, column and measure names and DAX — no data rows)" in page
    job = _run(web, pbit, explain_llm="on")
    assert job["status"] == "done" and job["options"]["explain_llm"] is True
    assert any("Business meanings not added" in w for w in job["view"]["warnings"])
    assert _run(web, pbit)["options"]["explain_llm"] is False
