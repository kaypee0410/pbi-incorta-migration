"""Tab closure (pbi_insights.analyze.tabs, tools/build_tabs.py) on a synthetic six-tab report.

Model: Sales -> Product, Sales -> Region, Budget -> Product (Budget has no path to Region). Budget's Power Query
adds a column (Table.AddColumn): a source_mv prerequisite of the tabs that use Budget, never a home or a tab MV.
Tabs:  Overview        one fact, plain aggregates                          -> direct
       Plan vs Actual  Sales and Budget by Product[Category]                -> direct + check multi-fact (stitch)
       Mix             REMOVEFILTERS(Product) share (level-based)          -> direct; the matrix grouped
                       Category, Region needs a check (groupBy order)
       Totals          Sales and Budget in one card, slicer on Region only  -> tab-mv (no shared dimension)
       Per Category    AVERAGEX(VALUES(Product[Category]), [Total Sales])   -> result-set
       Cover           a text box                                           -> static (0 measures, 0 TODOs)
"""
from __future__ import annotations

import json
import zipfile

import pytest

from pbi_insights.analyze.incorta_homes import IncortaSettings
from pbi_insights.analyze.tabs import ordered_closure, slugify, tab_closure
from pbi_insights.pipeline import analyze

MEASURES = {
    "Sales": {"Total Sales": "SUM(Sales[Amount])",
              "Attainment": "DIVIDE([Total Sales], [Total Budget])",
              "Share": "DIVIDE([Total Sales], CALCULATE([Total Sales], REMOVEFILTERS(Product)))",
              "Avg per Category": "AVERAGEX(VALUES(Product[Category]), [Total Sales])"},
    "Budget": {"Total Budget": "SUM(Budget[Target])"},
}
TABLES = {"Sales": [("ProductID", "int64"), ("RegionID", "int64"), ("Amount", "double")],
          "Budget": [("ProductID", "int64"), ("Target", "double")],
          "Product": [("ProductID", "int64"), ("Category", "string")],
          "Region": [("RegionID", "int64"), ("Name", "string")]}


def tmsl() -> dict:
    tables = []
    for name, cols in TABLES.items():
        m = ["let", f'    Source = Sql.Database("srv", "db", [Query="select * from dbo.{name}"])', "in", "    Source"]
        if name == "Budget":
            m = m[:2] + ['    , Added = Table.AddColumn(Source, "Flag", each 1)'] + ["in", "    Added"]
        tables.append({"name": name, "columns": [{"name": c, "dataType": t, "sourceColumn": c} for c, t in cols],
                       "partitions": [{"name": "p", "source": {"type": "m", "expression": m}}],
                       "measures": [{"name": k, "expression": v} for k, v in MEASURES.get(name, {}).items()]})
    rel = lambda n, f, fc, t, tc: {"name": n, "fromTable": f, "fromColumn": fc, "toTable": t, "toColumn": tc}  # noqa: E731
    return {"model": {"tables": tables, "relationships": [
        rel("r1", "Sales", "ProductID", "Product", "ProductID"), rel("r2", "Sales", "RegionID", "Region", "RegionID"),
        rel("r3", "Budget", "ProductID", "Product", "ProductID")]}}


def _ref(entity, prop, kind="Column"):
    return {kind: {"Expression": {"SourceRef": {"Source": entity[0].lower()}}, "Property": prop},
            "Name": f"{entity}.{prop}"}


def _visual(i, vtype, projections: dict, y=0):
    """projections: role -> [(entity, prop, kind)]."""
    selects, proj = [], {}
    for role, items in projections.items():
        for ent, prop, kind in items:
            selects.append(_ref(ent, prop, kind))
            proj.setdefault(role, []).append({"queryRef": f"{ent}.{prop}", "active": True})
    froms = [{"Name": t[0].lower(), "Entity": t, "Type": 0} for t in TABLES]
    cfg = {"name": f"v{i}", "layouts": [{"position": {"x": 10, "y": y, "width": 300, "height": 200}}],
           "singleVisual": {"visualType": vtype, "projections": proj,
                            "prototypeQuery": {"Version": 2, "From": froms, "Select": selects}}}
    return {"x": 10, "y": y, "z": i, "width": 300, "height": 200, "config": json.dumps(cfg), "filters": "[]"}


def _page_filter_region_north() -> list:
    col = {"Column": {"Expression": {"SourceRef": {"Source": "r"}}, "Property": "Name"}}
    return [{"name": "f1", "type": "Categorical",
             "expression": {"Column": {"Expression": {"SourceRef": {"Entity": "Region"}}, "Property": "Name"}},
             "filter": {"Version": 2, "From": [{"Name": "r", "Entity": "Region", "Type": 0}],
                        "Where": [{"Condition": {"In": {"Expressions": [col],
                                                        "Values": [[{"Literal": {"Value": "'North'"}}]]}}}]}}]


def layout() -> dict:
    M, C = "Measure", "Column"
    cat, region = ("Product", "Category", C), ("Region", "Name", C)
    sales, budget = ("Sales", "Total Sales", M), ("Budget", "Total Budget", M)
    sections = [
        ("Overview", [_visual(1, "clusteredColumnChart", {"Category": [cat], "Y": [sales]}),
                      _visual(2, "card", {"Values": [sales]}, 220),
                      _visual(3, "slicer", {"Values": [region]}, 440)], []),
        ("Plan vs Actual", [_visual(1, "tableEx", {"Values": [cat, sales, budget, ("Sales", "Attainment", M)]}),
                            _visual(2, "slicer", {"Values": [region]}, 220)], []),
        ("Mix", [_visual(1, "barChart", {"Category": [cat], "Y": [("Sales", "Share", M)]}),
                 _visual(2, "pivotTable", {"Rows": [cat, region], "Values": [("Sales", "Share", M)]}, 220)],
         _page_filter_region_north()),
        ("Totals", [_visual(1, "multiRowCard", {"Values": [sales, budget]}),
                    _visual(2, "slicer", {"Values": [region]}, 220)], []),
        ("Per Category", [_visual(1, "card", {"Values": [("Sales", "Avg per Category", M)]})], []),
        ("Cover", [_visual(1, "textbox", {})], []),
    ]
    return {"sections": [{"name": f"s{i}", "displayName": name, "ordinal": i, "width": 1280, "height": 720,
                          "filters": json.dumps(filters), "config": "{}", "visualContainers": vcs}
                         for i, (name, vcs, filters) in enumerate(sections)],
            "config": "{}", "filters": "[]"}


@pytest.fixture()
def report_file(tmp_path):
    path = tmp_path / "six_tabs.pbit"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("DataModelSchema", json.dumps(tmsl()).encode("utf-16-le"))
        z.writestr("Report/Layout", json.dumps(layout()).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    return path


@pytest.fixture()
def data(report_file):
    return analyze(report_file)


def run(data, **settings) -> dict:
    return {t["name"]: t for t in tab_closure(data, IncortaSettings(**settings))["tabs"]}


def homes(tab) -> dict:
    return {m["name"]: m["home"] for m in tab["measures"]}


def test_direct_tab(data):
    t = run(data)["Overview"]
    assert t["class"] == "direct" and t["why_mv"] == [] and t["todos"] == []
    assert (t["facts"], t["dims"]) == (["Sales"], ["Product", "Region"])
    assert homes(t) == {"Total Sales": "insight_formula"}
    assert {(g["table"], g["column"]): g["sources"] for g in t["grain"]} == {
        ("Product", "Category"): ["grouping"], ("Region", "Name"): ["slicer"]}
    p = next(p for p in t["paths"] if p["field"] == ["Region", "Name"])
    assert p["status"] == "reaches" and p["hops"] == ["Sales[RegionID] -> Region[RegionID]"]


def test_power_query_table_is_a_prereq_not_a_tab_mv(data):
    tabs = run(data)
    pva = tabs["Plan vs Actual"]
    assert pva["class"] == "direct" and pva["why_mv"] == []
    (p,) = pva["schema_prereqs"]
    assert (p["type"], p["tables"], p["columns"]) == ("source_mv", ["Budget"], [])
    assert "Table.AddColumn" in p["reason"] and set(p["measures"]) == {"Total Budget", "Attainment"}
    assert {m["name"]: m["home"] for m in pva["measures"]}["Total Budget"] == "insight_formula"
    assert tabs["Overview"]["schema_prereqs"] == []                          # Overview does not use Budget


def test_two_facts_sharing_a_dimension(data):
    t = run(data)["Plan vs Actual"]
    assert t["class"] == "direct" and sorted(t["facts"]) == ["Budget", "Sales"]
    assert any(c.startswith("check: multi-fact") and "Product" in c for c in t["checks"])
    assert any("does not filter Budget" in c for c in t["checks"])           # slicer on Region misses Budget
    order = t["closure_order"]
    assert order.index("Total Sales") < order.index("Attainment") > order.index("Total Budget")
    mv = run(data, multi_fact="mv")["Plan vs Actual"]
    assert mv["class"] == "tab-mv" and mv["why_mv"][0]["rule"] == "multi_fact" and "Attainment" in mv["why_mv"][0]["measures"]


def test_level_based_tab(data):
    t = run(data)["Mix"]
    assert t["class"] == "direct"
    share = next(m for m in t["measures"] if m["name"] == "Share")
    assert (share["home"], share["incorta_function"]) == ("level_based", "sum(x, groupBy(...))")
    assert share["needs_check"] and len(share["checks"]) == 1 and share["checks"][0].startswith("MI-02:")
    assert "not the leading grouping columns" in share["checks"][0]          # the bar chart (MI-01) is fine
    assert t["filters"][0]["level"] == "Page" and "North" in t["filters"][0]["condition"]
    assert t["todos"] == ["[Share] " + share["checks"][0]]


def test_facts_with_no_shared_dimension(data):
    t = run(data)["Totals"]
    assert t["class"] == "tab-mv"
    (w,) = t["why_mv"]
    assert w["rule"] == "no_shared_dimension" and set(w["measures"]) == {"Total Sales", "Total Budget"}


def test_result_set_tab(data):
    t = run(data)["Per Category"]
    assert t["class"] == "result-set" and homes(t)["Avg per Category"] == "result_set"
    reuse = run(data, reuse_min=1)["Per Category"]
    assert reuse["class"] == "tab-mv" and reuse["why_mv"][0]["rule"] == "result_set_reuse"
    off = run(data, result_sets=False)["Per Category"]
    assert off["class"] == "tab-mv" and homes(off)["Avg per Category"] == "mv"
    assert off["why_mv"][0]["rule"] == "per_entity" and "INCORTA_RESULT_SETS=off" in off["why_mv"][0]["reason"]


def test_static_tab_and_todo_counts(data):
    tabs = run(data)
    cover = tabs["Cover"]
    assert (cover["class"], len(cover["measures"]), len(cover["todos"])) == ("static", 0, 0)
    for settings in ({}, {"result_sets": False}, {"multi_fact": "mv"}, {"reuse_min": 1}):
        for t in run(data, **settings).values():
            assert len(t["todos"]) <= len(t["measures"]), (t["name"], t["todos"])


def test_files_and_summary(report_file, tmp_path):
    import tools.build_tabs as bt

    r = bt.build_tabs(report_file, tmp_path / "out", IncortaSettings())
    root = tmp_path / "out" / "six_tabs_tabs"
    doc = json.loads((root / "tab-closure.json").read_text(encoding="utf-8"))
    c = doc["counts"]
    assert (c["static"], c["direct"], c["result-set"], c["tab-mv"]) == (1, 3, 1, 1)
    assert c["measures_by_home"] == {"insight_formula": 3, "level_based": 1, "result_set": 1} and c["needs_check"] == 1
    assert c["prereqs_by_type"] == {"source_mv": 1}                          # Budget: two tabs, counted once
    assert "**source_mv** Budget" in (root / "plan-vs-actual" / "brief.md").read_text(encoding="utf-8")
    assert [t["slug"] for t in doc["tabs"]] == ["overview", "plan-vs-actual", "mix", "totals", "per-category", "cover"]
    m = doc["tabs"][2]["measures"][-1]
    assert {"home", "incorta_function", "rule", "reason", "needs_check"} <= set(m)
    assert {"class", "facts", "dims", "checks", "why_mv"} <= set(doc["tabs"][0])
    brief = (root / "totals" / "brief.md").read_text(encoding="utf-8")
    assert "**Class: tab-mv**" in brief and "**Why this tab needs an MV:**" in brief and "## Incorta home" in brief
    assert "| [Total Budget] | insight_formula | sum() / count()" in brief
    lines = bt.summary_lines(doc)
    assert lines[0] == "6 tabs: 1 static, 3 direct, 1 result-set, 1 tab-mv" and not r["warnings"]
    assert lines[3] == "schema prereqs (report-wide, deduplicated): source_mv 1"


def test_ordered_closure_and_slug():
    deps = {"A": ["B", "C"], "B": ["C"], "C": [], "D": ["D"]}
    assert ordered_closure(["A"], deps) == ["C", "B", "A"]
    assert ordered_closure(["D"], deps) == ["D"]                     # a self-reference does not loop
    used = set()
    assert [slugify(n, used) for n in ("Plan vs Actual", "plan vs actual", "")] == ["plan-vs-actual", "plan-vs-actual-2", "tab"]
