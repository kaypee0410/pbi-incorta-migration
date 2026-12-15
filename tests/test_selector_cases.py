"""Selector cases end to end (pbi_insights.analyze.incorta_homes selector_*, incorta/plan.py presentation variables).

Model: Sales -> Product; Limit and Metric are disconnected tables (no relationship).
One tab: a table grouped by Product[Category] with
   Cat Label  SELECTEDVALUE(Product[Category], "All")                   (i)   the row's value, no prompt
   Big        IF([Total] > SELECTEDVALUE(Limit[Value], 100), 1, 0)      (ii)  presentation variable, default 100
   Pick       SWITCH(SELECTEDVALUE(Metric[Name]), "Amount", [Total], ...) (iii) presentation variable with a list
and slicers on Limit[Value] and Metric[Name].
Main also has Big Twice ([Big] * 2: Big would be a business-view formula, it stays per insight) and Over Label
(Limit[Label] is text, compared with a whole number: long(double($pv_limit_label))); the Limit[Value] slicer is saved single-select.
A fourth tab, Asof: a card with As Of = SELECTEDVALUE(Sales[Date]) and Cat Label, slicers on Sales[Date] (a date:
option a) and Product[Category] (connected, not a period: option b).
Limit and Metric have no relationship (parameter tables): their slicers are prompts only (parameter_prompt).
A third tab, Run: Run Big ignores the Sales[Region] slicer (a result set) and reads $pv_limit_value.
A second tab, Months: a chart grouped by the Month level of Sales[Date] (an automatic date level) with
   Month Label  SELECTEDVALUE(Sales[Date].[Month], "-")                 (i)   the row's month name
   Scoped       IF(ISINSCOPE(Product[Category]), [Total], 0)            known per insight: not grouped, so 0
and a slicer on Tags[Tag]: Tags[Category] *-* Product[Category] (Tags filters Product), so the slicer crosses the
many-to-many to reach Sales through Product: m2m_slicer on [Total], one High Manual Check.
"""
from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from pbi_insights.pipeline import Options, run

TABLES = {"Sales": [("ProductID", "int64"), ("Amount", "double"), ("Date", "dateTime"), ("Region", "string")],
          "Product": [("ProductID", "int64"), ("Category", "string")],
          "Limit": [("Value", "int64"), ("Label", "string")], "Metric": [("Name", "string")],
          "Tags": [("Category", "string"), ("Tag", "string")]}
MEASURES = {"Total": "SUM(Sales[Amount])", "Cat Label": 'SELECTEDVALUE(Product[Category], "All")',
            "Big": "IF([Total] > SELECTEDVALUE(Limit[Value], 100), 1, 0)",
            "Pick": 'SWITCH(SELECTEDVALUE(Metric[Name]), "Amount", [Total], "Rows", COUNTROWS(Sales))',
            "Month Label": 'SELECTEDVALUE(Sales[Date].[Month], "-")',
            "Scoped": "IF(ISINSCOPE(Product[Category]), [Total], 0)",
            "Big Twice": "[Big] * 2",
            "Over Label": "IF([Total] > SELECTEDVALUE(Limit[Label], 50), 1, 0)",
            "Run Big": "DIVIDE([Total], CALCULATE([Total], REMOVEFILTERS(Sales[Region]))) * SELECTEDVALUE(Limit[Value], 1)",
            "As Of": "SELECTEDVALUE(Sales[Date])"}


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


def _visual(i, vtype, items, y=0, single=None):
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
    objects = {} if single is None else {"selection": [{"properties": {"singleSelect": {"expr": {"Literal": {
        "Value": "true" if single else "false"}}}}}]}
    cfg = {"name": f"v{i}", "layouts": [{"position": {"x": 10, "y": y, "width": 300, "height": 200}}],
           "singleVisual": {"visualType": vtype, "projections": proj, "objects": objects,
                            "prototypeQuery": {"Version": 2, "Select": selects,
                                               "From": [{"Name": t.lower(), "Entity": t, "Type": 0} for t in TABLES]}}}
    return {"x": 10, "y": y, "z": i, "width": 300, "height": 200, "config": json.dumps(cfg), "filters": "[]"}


def layout() -> dict:
    vals = [("Values", "Product", "Category", "Column")] + \
        [("Values", "Sales", m, "Measure") for m in ("Cat Label", "Big", "Pick", "Big Twice", "Over Label")]
    vcs = [_visual(1, "tableEx", vals), _visual(2, "slicer", [("Values", "Limit", "Value", "Column")], 220, True),
           _visual(3, "slicer", [("Values", "Metric", "Name", "Column")], 440),
           _visual(4, "slicer", [("Values", "Limit", "Label", "Column")], 660)]
    run_tab = [_visual(1, "lineChart", [("Category", "Sales", "Date", "Column"), ("Y", "Sales", "Run Big", "Measure")]),
               _visual(2, "slicer", [("Values", "Limit", "Value", "Column")], 220, True),
               _visual(3, "slicer", [("Values", "Sales", "Region", "Column")], 440)]
    months = [_visual(1, "clusteredColumnChart", [("Category", "Sales", "Date", "Month"),
                                                  ("Y", "Sales", "Month Label", "Measure"),
                                                  ("Y", "Sales", "Scoped", "Measure")]),
              _visual(2, "slicer", [("Values", "Tags", "Tag", "Column")], 220)]
    asof = [_visual(1, "card", [("Values", "Sales", "As Of", "Measure"), ("Values", "Sales", "Cat Label", "Measure")]),
            _visual(2, "slicer", [("Values", "Sales", "Date", "Column")], 220),
            _visual(3, "slicer", [("Values", "Product", "Category", "Column")], 440)]
    return {"sections": [{"name": f"s{i}", "displayName": n, "ordinal": i, "width": 1280, "height": 720,
                          "filters": "[]", "config": "{}", "visualContainers": v}
                         for i, (n, v) in enumerate((("Main", vcs), ("Months", months), ("Run", run_tab),
                                                     ("Asof", asof)))],
            "config": "{}", "filters": "[]"}


@pytest.fixture(scope="module")
def plan(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("selector")
    path = tmp / "selector.pbit"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("DataModelSchema", json.dumps(tmsl()).encode("utf-16-le"))
        z.writestr("Report/Layout", json.dumps(layout()).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    res = run(path, tmp / "out", Options(incorta=True, incorta_check=False))
    return {**res.data["incorta"], "_workbook": str(next(Path(res.incorta_zip).parent.rglob("*_incorta_workbook.xlsx")))}


def rows(plan) -> dict:
    return {m["measure"]: m for m in plan["measures"]}


def test_each_case_is_an_insight_formula(plan):
    r = rows(plan)
    assert {n: r[n]["home"] for n in ("Cat Label", "Big", "Pick")} == dict.fromkeys(("Cat Label", "Big", "Pick"),
                                                                                    "insight_formula")
    assert r["Cat Label"]["rule"] == "selector_row_value"         # grouped on Main (i), filtered on Asof (ii)
    assert r["Big"]["needs_check"] and r["Pick"]["needs_check"]


def test_formulas_read_the_row_value_or_the_presentation_variable(plan):
    r = rows(plan)
    main = next(i for i in plan["insights"] if i["tab"] == "Main" and "Cat Label" in i["measures"])
    assert {f["measure"]: f["formula"] for f in main["formulas"]}["Cat Label"] == \
        'if(distinct(SELECTOR.Product.Category) = 1, max(SELECTOR.Product.Category), "All")'    # the row's value (i)
    asof = next(i for i in plan["insights"] if i["tab"] == "Asof" and "Cat Label" in i["measures"])
    assert {f["measure"]: f["formula"] for f in asof["formulas"]}["Cat Label"] == "$pv_product_category"   # (ii)
    assert "> $pv_limit_value, 1, 0)" in r["Big"]["formula"] and "Limit.Value" not in r["Big"]["formula"]
    assert r["Pick"]["formula_expanded"].startswith('case($pv_metric_name = "Amount", sum(SELECTOR.Sales.Amount), '
                                                    '$pv_metric_name = "Rows", ')


def test_presentation_variables_are_typed_with_values_and_default(plan):
    """1. $<name> syntax, no syntax Manual Check; 3. typed from the column, the column's values, the default."""
    pvs = {p["name"]: p for p in plan["presentation_variables"]}
    assert sorted(pvs) == ["pv_limit_label", "pv_limit_value", "pv_metric_name", "pv_product_category", "pv_sales_date"]
    v = pvs["pv_limit_value"]
    assert (v["bound_to"], v["type"], v["default"], v["reference"]) == ("Limit[Value]", "long", "100, 1", "$pv_limit_value")
    assert v["values"] == "the distinct values of SELECTOR.Limit.Value"
    assert (pvs["pv_metric_name"]["kind"], pvs["pv_metric_name"]["type"], pvs["pv_metric_name"]["default"]) == \
        ("parameter switch, prompt only (parameter table)", "string", "blank")
    assert pvs["pv_sales_date"]["type"] == "date"
    assert not [c for c in plan["manual_checks"] if "syntax" in c["issue"]]


def test_parameter_tables_are_prompts_only(plan):
    """0. A slicer on a table with no relationship filters no data: a presentation variable prompt only, no dashboard
    filter, not in the decision, no filter-reach check."""
    pvs = {p["name"]: p for p in plan["presentation_variables"]}
    for name in ("pv_limit_value", "pv_limit_label", "pv_metric_name"):
        assert pvs[name]["prompt_only"] and pvs[name]["filters"] and "prompt only" in pvs[name]["filters"][0], name
        assert any("filters no data" in n for n in pvs[name]["notes"])
    assert not pvs["pv_sales_date"].get("prompt_only")
    assert not [f for f in plan["dashboard_filters"] if f["table"] in ("Limit", "Metric")]
    assert not [c for c in plan["manual_checks"] if "Limit[" in c["issue"] or "Metric[" in c["issue"]]
    assert plan["summary"]["pv_prompts"] == 3
    assert {(x["table"], x["column"]) for x in plan["parameter_prompts"]} == {
        ("Limit", "Value"), ("Limit", "Label"), ("Metric", "Name")}


def test_one_decision_per_report_lists_connected_columns_only(plan):
    """Slicers read by SELECTEDVALUE: one Decision Log entry over connected columns; default (a) for a date / period
    column, (b) otherwise."""
    (d,) = [x for x in plan["decisions"] if x["topic"] == "Slicers read by SELECTEDVALUE: one selection or two"]
    assert d["pv_defaults"] == {"Product[Category]": "b", "Sales[Date]": "a"}
    assert d["status"] == "Proposed" and "(a) the presentation variable drives the dashboard filter" in d["options"]
    assert plan["summary"]["pv_filters"] == {"a": 1, "b": 1}


def test_the_dashboard_filter_follows_its_option(plan):
    """(a) the variable drives the filter: `column = $<name>`, single-select, noted where Power BI allowed several;
    (b) a normal multi-select filter, the variable its own prompt."""
    f = {(x["tab"], x["pbi_field"]): x for x in plan["dashboard_filters"]}
    date, cat = f[("Asof", "Sales[Date]")], f[("Asof", "Product[Category]")]
    assert date["pv_option"] == "a" and date["condition"].endswith(" = $pv_sales_date")
    assert "presentation variable, single value" in date["type"]
    assert [n for n in date["notes"] if "allows several values" in n]              # Power BI allowed several
    assert cat["pv_option"] == "b" and cat["condition"] == "" and "multi-select" in cat["type"]
    assert any(n.startswith("two selections (option b)") for n in cat["notes"])
    card = next(i for i in plan["insights"] if i["tab"] == "Asof" and "Cat Label" in i["measures"])
    assert any("$pv_product_category" in n and n.startswith("two selections") for n in card["notes"])


def test_a_recorded_choice_overrides_the_default(plan, tmp_path):
    """decisions/<report>.json: a choice for every filter, and per column."""
    import copy

    from pbi_insights.incorta.decisions import apply
    p = copy.deepcopy(plan)
    rec = tmp_path / "selector.json"
    rec.write_text(json.dumps({"Slicers read by SELECTEDVALUE: one selection or two": {
        "choice": "a", "columns": {"Sales[Date]": "b"}, "owner": "owner", "date": "2026-12-06"}}), encoding="utf-8")
    assert apply(p, rec) == 1
    f = {(x["tab"], x["pbi_field"]): x for x in p["dashboard_filters"]}
    assert f[("Asof", "Product[Category]")]["condition"].endswith(" = $pv_product_category")    # (a) for all ...
    assert f[("Asof", "Sales[Date]")]["pv_option"] == "b"                                       # ... but this one
    assert any(n.startswith("(a) chosen in the Decision Log") for n in f[("Asof", "Product[Category]")]["notes"])
    assert p["summary"]["pv_filters"] == {"a": 1, "b": 1}
    card = next(i for i in p["insights"] if i["tab"] == "Asof" and "Cat Label" in i["measures"])
    assert any("$pv_product_category" in n and "one selection drives both" in n for n in card["notes"])


@pytest.mark.parametrize("typ, alt, want, used", [
    ("string", 50, "long(double($p))", "pv_convert:long(double())"),    # text read as a whole number
    ("string", 0.5, "double($p)", "pv_convert:double()"),               # text read as a decimal
    ("long", "All", "string($p)", "pv_convert:string()"),               # whole number read as text: string(int)
    ("double", "All", "$p", "pv_convert_missing"),                       # no documented double -> string
    ("date", 1, "$p", "pv_convert_missing"),
    ("long", 5, "$p", None)])                                            # same type: as is
def test_documented_conversions_only(typ, alt, want, used):
    """2. Incorta's conversion functions: long(double), int(double), double(string), string(int)."""
    from pbi_insights.targets.incorta.formula import IncortaFormula
    from pbi_insights.analyze.ir import Col, Lit
    f = IncortaFormula(typer=lambda t, c: typ, pv={("T", "c"): "$p"})
    assert f._pv_typed("$p", Col("T", "c"), Lit(alt)) == want
    assert (used in f.used) if used else not [u for u in f.used if u.startswith("pv_convert")]


def test_a_measure_reading_a_variable_stays_out_of_the_business_view(plan):
    """2. Insight formula pills only: Big would be a business-view formula (Big Twice uses it), it stays per insight."""
    r = rows(plan)
    for n in ("Big", "Big Twice", "Pick", "Over Label"):
        assert r[n]["per_insight"] and r[n]["placement"].startswith("Insight formula"), n
    assert not [b for b in plan["business_schema"] if b["label"] in ("Big", "Big Twice", "Pick", "Over Label")]
    main = next(i for i in plan["insights"] if i["tab"] == "Main" and "Big" in i["measures"])
    got = {f["measure"]: f["formula"] for f in main["formulas"]}
    assert "$pv_limit_value" in got["Big"] and "$pv_limit_value" in got["Big Twice"]


def test_one_typed_variable_converted_in_the_formula(plan):
    """6. Limit[Label] is text (the filter's type); the formula compares it with a whole number: Incorta's conversion
    functions take long(double) and double(string), so long(double($pv_limit_label))."""
    r = rows(plan)
    assert "> long(double($pv_limit_label)), 1, 0)" in r["Over Label"]["formula"]
    assert {p["name"]: p for p in plan["presentation_variables"]}["pv_limit_label"]["type"] == "string"
    assert any("long(double())" in n and "keeps its column's type" in n for n in r["Over Label"]["notes"])


def test_a_variable_inside_a_result_set_is_a_manual_check(plan):
    """5. Presentation variables in result sets are not covered by the docs: a High check per insight."""
    rs = [c for c in plan["manual_checks"] if c["cause"].startswith("presentation variables in result sets")]
    run_ins = [i for i in plan["insights"] if i["tab"] == "Run" and "Run Big" in i["measures"]]
    assert run_ins and run_ins[0].get("result_set_spec"), "ignoring the Region slicer is a result set"
    assert len(rs) == 1 and rs[0]["risk"] == "High" and rs[0]["insights"] == [run_ins[0]["id"]]
    assert rs[0]["measures"] == ["Run Big"]


def test_date_level_isinscope_and_many_to_many(plan):
    r = rows(plan)
    assert r["Month Label"]["rule"] == "selector_row_value" and r["Month Label"]["home"] == "insight_formula"
    months = next(i for i in plan["insights"] if i["tab"] == "Months")
    assert {f["measure"]: f["formula"] for f in months["formulas"]}["Month Label"] == (
        'if(distinct(formatDate(SELECTOR.Sales.Date, "MMMM")) = 1, '
                                           'max(formatDate(SELECTOR.Sales.Date, "MMMM")), "-")')
    assert r["Scoped"]["home"] == "insight_formula" and r["Scoped"]["per_insight"]
    months = next(i for i in plan["insights"] if i["tab"] == "Months")
    assert {f["measure"]: f["formula"] for f in months["formulas"]}["Scoped"] == "0"   # not grouped by Category
    mc = [c for c in plan["manual_checks"] if "crosses many-to-many" in c["issue"]]
    assert len(mc) == 1 and mc[0]["risk"] == "High" and mc[0]["object"] == "Tags[Tag]"
    assert "Product[Category] - Tags[Category]" in mc[0]["issue"] and "Total" in mc[0]["impact"]
    assert r["Total"]["home"] == "insight_formula"


def test_the_workbook_specs_the_filters_and_variables(plan):
    """3. Spec'd in the workbook: the dashboard filter's condition and the variable's type, values and default."""
    import openpyxl
    wb = openpyxl.load_workbook(plan["_workbook"])
    flt = [[c.value for c in r] for r in wb["Incorta Dashboard Filters"].iter_rows(min_row=2)]
    assert any(r[5] and r[5].endswith(" = $pv_sales_date") and r[6] == "pv_sales_date" for r in flt)
    assert not [r for r in flt if r[2] and r[2].startswith(("Limit[", "Metric["))]            # prompts only
    pv = {r[0].value: [c.value for c in r] for r in wb["Presentation Variables"].iter_rows(min_row=2)}
    assert pv["pv_limit_value"][1:4] == ["$pv_limit_value", "long", "Limit[Value]"]
