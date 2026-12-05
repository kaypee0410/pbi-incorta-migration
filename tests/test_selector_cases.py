"""Selector cases end to end (pbi_insights.analyze.incorta_homes selector_*, incorta/plan.py presentation variables).

Model: Sales -> Product; Limit and Metric are disconnected tables (no relationship).
One tab: a table grouped by Product[Category] with
   Cat Label  SELECTEDVALUE(Product[Category], "All")                   (i)   the row's value, no prompt
   Big        IF([Total] > SELECTEDVALUE(Limit[Value], 100), 1, 0)      (ii)  presentation variable, default 100
   Pick       SWITCH(SELECTEDVALUE(Metric[Name]), "Amount", [Total], ...) (iii) presentation variable with a list
and slicers on Limit[Value] and Metric[Name].
A second tab, Months: a chart grouped by the Month level of Sales[Date] (an automatic date level) with
   Month Label  SELECTEDVALUE(Sales[Date].[Month], "-")                 (i)   the row's month name
   Scoped       IF(ISINSCOPE(Product[Category]), [Total], 0)            known per insight: not grouped, so 0
and a slicer on Tags[Tag]: Tags[Category] *-* Product[Category] (Tags filters Product), so the slicer crosses the
many-to-many to reach Sales through Product: m2m_slicer on [Total], one High Manual Check.
"""
from __future__ import annotations

import json
import zipfile

import pytest

from pbi_insights.pipeline import Options, run

TABLES = {"Sales": [("ProductID", "int64"), ("Amount", "double"), ("Date", "dateTime")],
          "Product": [("ProductID", "int64"), ("Category", "string")],
          "Limit": [("Value", "int64")], "Metric": [("Name", "string")],
          "Tags": [("Category", "string"), ("Tag", "string")]}
MEASURES = {"Total": "SUM(Sales[Amount])", "Cat Label": 'SELECTEDVALUE(Product[Category], "All")',
            "Big": "IF([Total] > SELECTEDVALUE(Limit[Value], 100), 1, 0)",
            "Pick": 'SWITCH(SELECTEDVALUE(Metric[Name]), "Amount", [Total], "Rows", COUNTROWS(Sales))',
            "Month Label": 'SELECTEDVALUE(Sales[Date].[Month], "-")',
            "Scoped": "IF(ISINSCOPE(Product[Category]), [Total], 0)"}


def tmsl() -> dict:
    tables = []
    for name, cols in TABLES.items():
        m = ["let", f'    Source = Sql.Database("srv", "db", [Query="select * from dbo.{name}"])', "in", "    Source"]
        tables.append({"name": name, "columns": [{"name": c, "dataType": t, "sourceColumn": c} for c, t in cols],
                       "partitions": [{"name": "p", "source": {"type": "m", "expression": m}}],
                       "measures": [{"name": k, "expression": v} for k, v in MEASURES.items()] if name == "Sales" else []})
    return {"model": {"tables": tables, "relationships": [
        {"name": "r1", "fromTable": "Sales", "fromColumn": "ProductID", "toTable": "Product", "toColumn": "ProductID"},
        {"name": "r2", "fromTable": "Product", "fromColumn": "Category", "toTable": "Tags", "toColumn": "Category",
         "fromCardinality": "many", "toCardinality": "many"}]}}


def _visual(i, vtype, items, y=0):
    selects, proj = [], {}
    for role, ent, prop, kind in items:
        if kind == "Month":                       # the Month level of the automatic date hierarchy of ent[prop]
            var = {"PropertyVariationSource": {"Expression": {"SourceRef": {"Source": ent.lower()}},
                                               "Name": "Variation", "Property": prop}}
            selects.append({"HierarchyLevel": {"Expression": {"Hierarchy": {"Expression": var,
                                                                             "Hierarchy": "Date Hierarchy"}},
                                               "Level": "Month"}, "Name": f"{ent}.{prop}.Month"})
            proj.setdefault(role, []).append({"queryRef": f"{ent}.{prop}.Month", "active": True})
            continue
        selects.append({kind: {"Expression": {"SourceRef": {"Source": ent.lower()}}, "Property": prop},
                        "Name": f"{ent}.{prop}"})
        proj.setdefault(role, []).append({"queryRef": f"{ent}.{prop}", "active": True})
    cfg = {"name": f"v{i}", "layouts": [{"position": {"x": 10, "y": y, "width": 300, "height": 200}}],
           "singleVisual": {"visualType": vtype, "projections": proj,
                            "prototypeQuery": {"Version": 2, "Select": selects,
                                               "From": [{"Name": t.lower(), "Entity": t, "Type": 0} for t in TABLES]}}}
    return {"x": 10, "y": y, "z": i, "width": 300, "height": 200, "config": json.dumps(cfg), "filters": "[]"}


def layout() -> dict:
    vals = [("Values", "Product", "Category", "Column")] + \
        [("Values", "Sales", m, "Measure") for m in ("Cat Label", "Big", "Pick")]
    vcs = [_visual(1, "tableEx", vals), _visual(2, "slicer", [("Values", "Limit", "Value", "Column")], 220),
           _visual(3, "slicer", [("Values", "Metric", "Name", "Column")], 440)]
    months = [_visual(1, "clusteredColumnChart", [("Category", "Sales", "Date", "Month"),
                                                  ("Y", "Sales", "Month Label", "Measure"),
                                                  ("Y", "Sales", "Scoped", "Measure")]),
              _visual(2, "slicer", [("Values", "Tags", "Tag", "Column")], 220)]
    return {"sections": [{"name": f"s{i}", "displayName": n, "ordinal": i, "width": 1280, "height": 720,
                          "filters": "[]", "config": "{}", "visualContainers": v}
                         for i, (n, v) in enumerate((("Main", vcs), ("Months", months)))],
            "config": "{}", "filters": "[]"}


@pytest.fixture(scope="module")
def plan(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("selector")
    path = tmp / "selector.pbit"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("DataModelSchema", json.dumps(tmsl()).encode("utf-16-le"))
        z.writestr("Report/Layout", json.dumps(layout()).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    return run(path, tmp / "out", Options(incorta=True, incorta_check=False)).data["incorta"]


def rows(plan) -> dict:
    return {m["measure"]: m for m in plan["measures"]}


def test_each_case_is_an_insight_formula(plan):
    r = rows(plan)
    assert {n: r[n]["home"] for n in ("Cat Label", "Big", "Pick")} == dict.fromkeys(("Cat Label", "Big", "Pick"),
                                                                                    "insight_formula")
    assert r["Cat Label"]["rule"] == "selector_row_value" and not r["Cat Label"]["needs_check"]
    assert r["Big"]["needs_check"] and r["Pick"]["needs_check"]


def test_formulas_read_the_row_value_or_the_presentation_variable(plan):
    r = rows(plan)
    assert r["Cat Label"]["formula"] == 'if(distinct(SELECTOR.Product.Category) = 1, max(SELECTOR.Product.Category), "All")'
    assert "> <PV_REF:pv_limit_value>, 1, 0)" in r["Big"]["formula"] and "Limit.Value" not in r["Big"]["formula"]
    assert r["Pick"]["formula_expanded"].startswith('case(<PV_REF:pv_metric_name> = "Amount", sum(SELECTOR.Sales.Amount), '
                                                    '<PV_REF:pv_metric_name> = "Rows", ')


def test_presentation_variables_and_their_manual_check(plan):
    pvs = {p["name"]: p for p in plan["presentation_variables"]}
    assert sorted(pvs) == ["pv_limit_value", "pv_metric_name"]
    assert (pvs["pv_limit_value"]["bound_to"], pvs["pv_limit_value"]["default"]) == ("Limit[Value]", "100")
    assert (pvs["pv_metric_name"]["kind"], pvs["pv_metric_name"]["default"]) == ("parameter switch", "blank")
    mc = [c for c in plan["manual_checks"] if "presentation variable syntax" in c["issue"]]
    assert len(mc) == 1 and mc[0]["risk"] == "High" and mc[0]["impact"] == "Big, Pick"


def test_date_level_isinscope_and_many_to_many(plan):
    r = rows(plan)
    assert r["Month Label"]["rule"] == "selector_row_value" and r["Month Label"]["home"] == "insight_formula"
    assert r["Month Label"]["formula"] == ('if(distinct(formatDate(SELECTOR.Sales.Date, "MMMM")) = 1, '
                                           'max(formatDate(SELECTOR.Sales.Date, "MMMM")), "-")')
    assert r["Scoped"]["home"] == "insight_formula" and r["Scoped"]["per_insight"]
    months = next(i for i in plan["insights"] if i["tab"] == "Months")
    assert {f["measure"]: f["formula"] for f in months["formulas"]}["Scoped"] == "0"   # not grouped by Category
    mc = [c for c in plan["manual_checks"] if "crosses many-to-many" in c["issue"]]
    assert len(mc) == 1 and mc[0]["risk"] == "High" and mc[0]["object"] == "Tags[Tag]"
    assert "Product[Category] - Tags[Category]" in mc[0]["issue"] and "Total" in mc[0]["impact"]
    assert r["Total"]["home"] == "insight_formula"
