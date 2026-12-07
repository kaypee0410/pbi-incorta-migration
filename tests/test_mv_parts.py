"""Insight MVs store additive parts, never finished non-additive values.

A ratio is <m>_num / <m>_den, an average <m>_sum / <m>_cnt, MIN / MAX stay, a distinct count puts its key in the MV
grain (+ <m>_has with the measure's conditions). The insight formula combines the parts: sum() of a part the MV's
extra grain columns split, max() of a part they repeat. Then a slicer column carried by the MV gives Power BI's
numbers with one value, several values or none selected. A measure with no additive form keeps finished values and
its dashboard filters become single-select (High Manual Check).

Date tables are dimensions: a calendar is never the base of an insight. An insight whose measures aggregate several
facts gets a Base Field per measure (the fact each one aggregates), or the tab MV when a measure spans facts.
"""
from __future__ import annotations

import json
import zipfile

import pytest

from pbi_insights.incorta.plan import build_plan
from pbi_insights.pipeline import Options, analyze

MEASURES = {"Total": "SUM(Sales[Amount])",
            "Per Area": "DIVIDE([Total], SUM(Store[Area]))",
            "Customers per Store": "DIVIDE(DISTINCTCOUNT(Sales[CustomerID]), COUNTROWS(Store))",
            "Avg Ratio": "DIVIDE(AVERAGE(Sales[Amount]), AVERAGE(Store[Area]))",
            "Net": "SUM(Sales[Amount]) - SUM(Returns[Amount])",
            "Returned": "SUM(Returns[Amount])",
            "Per Month Area": "DIVIDE(SUM(Sales[Amount]), DISTINCTCOUNT(Calendar[MonthKey]) * SUM(Store[Area]))"}
COLS = {"Sales": [("StoreID", "int64"), ("CustomerID", "int64"), ("Sales Channel", "string"), ("Day", "dateTime"),
                  ("Amount", "double")],
        "Store": [("StoreID", "int64"), ("Region", "string"), ("Type", "string"), ("Size", "string"),
                  ("Area", "double")],
        "Returns": [("StoreID", "int64"), ("Sales Channel", "string"), ("Amount", "double")],
        "Calendar": [("Day", "dateTime"), ("MonthKey", "int64")],
        "Axis": [("MonthKey", "int64"), ("Label", "string")]}
RELS = [("Sales", "StoreID", "Store", "StoreID"), ("Returns", "StoreID", "Store", "StoreID"), ("Sales", "Day", "Calendar", "Day"),
        ("Calendar", "MonthKey", "Axis", "MonthKey")]       # a calendar snowflaked to a lookup (DateTable -> Axis)


def _m(table):
    return ["let", f'    Source = Sql.Database("srv", "db", [Query="select * from dbo.{table}"])', "in", "    Source"]


def tmsl() -> dict:
    tables = []
    for t, cs in COLS.items():
        tb = {"name": t, "columns": [{"name": c, "dataType": d, "sourceColumn": c} for c, d in cs],
              "partitions": [{"name": "p", "source": {"type": "m", "expression": _m(t)}}],
              "measures": [{"name": k, "expression": v} for k, v in MEASURES.items()] if t == "Sales" else []}
        tables.append(tb)
    return {"model": {"tables": tables, "relationships": [
        {"name": f"r{i}", "fromTable": a, "fromColumn": b, "toTable": c, "toColumn": d}
        for i, (a, b, c, d) in enumerate(RELS)]}}


def _visual(i, vtype, items, y=0):
    selects = [{kind: {"Expression": {"SourceRef": {"Source": ent.lower()}}, "Property": prop},
                "Name": f"{ent}.{prop}"} for ent, prop, kind in items]
    cfg = {"name": f"v{i}", "layouts": [{"position": {"x": 0, "y": y, "width": 400, "height": 300}}],
           "singleVisual": {"visualType": vtype,
                            "projections": {"Values": [{"queryRef": f"{e}.{p}"} for e, p, _ in items]},
                            "prototypeQuery": {"Version": 2, "Select": selects,
                                               "From": [{"Name": t.lower(), "Entity": t, "Type": 0} for t in COLS]}}}
    return {"x": 0, "y": y, "z": i, "width": 400, "height": 300, "config": json.dumps(cfg), "filters": "[]"}


def layout() -> dict:
    C, M = "Column", "Measure"

    def page(i, name, visuals):
        return {"name": f"s{i}", "displayName": name, "ordinal": i, "width": 1280, "height": 720, "filters": "[]",
                "config": "{}", "visualContainers": visuals}
    return {"sections": [
        page(0, "Parts", [
            _visual(1, "slicer", [("Sales", "Sales Channel", C)]),
            _visual(2, "tableEx", [("Store", "Region", C), ("Sales", "Per Area", M), ("Sales", "Customers per Store", M),
                                   ("Sales", "Avg Ratio", M)], 310)]),
        page(1, "Two slicers", [
            _visual(1, "slicer", [("Sales", "Sales Channel", C)]),
            _visual(2, "slicer", [("Store", "Size", C)], 310),
            _visual(3, "tableEx", [("Store", "Type", C), ("Sales", "Per Area", M)], 620)]),
        page(2, "Calendar", [
            _visual(1, "tableEx", [("Calendar", "MonthKey", C), ("Sales", "Total", M)])]),
        page(3, "Two facts", [
            _visual(1, "slicer", [("Sales", "Sales Channel", C)]),
            _visual(2, "tableEx", [("Store", "Region", C), ("Sales", "Total", M), ("Sales", "Returned", M)], 310),
            _visual(3, "tableEx", [("Sales", "Sales Channel", C), ("Sales", "Total", M), ("Sales", "Returned", M)],
                    620)]),
        page(5, "Net", [
            _visual(1, "tableEx", [("Store", "Region", C), ("Sales", "Net", M)])]),
        page(4, "Months", [
            _visual(1, "slicer", [("Sales", "Sales Channel", C)]),
            _visual(2, "tableEx", [("Store", "Size", C), ("Sales", "Per Month Area", M)], 310)]),
    ]}


@pytest.fixture(scope="module")
def plan(tmp_path_factory):
    path = tmp_path_factory.mktemp("parts") / "parts.pbit"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("DataModelSchema", json.dumps(tmsl()).encode("utf-16-le"))
        z.writestr("Report/Layout", json.dumps(layout()).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    return build_plan(analyze(path, Options()), report_name="Parts Demo", check_data=False)


def _mv(plan, tab):
    ins = next(i for i in plan["insights"] if i["tab"] == tab and i["pbi_visual"] == "tableEx")
    return ins, next(m for m in plan["mvs"] if ins["base_table"] == f"PARTS_DEMO.{m['name']}")


def test_the_mv_stores_additive_parts(plan):
    ins, mv = _mv(plan, "Parts")
    obj = f"PARTS_DEMO.{mv['name']}"
    assert mv["columns"] == ["Region", "Sales_Channel", "CustomerID", "Per_Area_num", "Per_Area_den",
                             "Customers_per_Store_has", "Customers_per_Store_den", "Avg_Ratio_sum", "Avg_Ratio_cnt",
                             "Avg_Ratio_sum_2", "Avg_Ratio_cnt_2"]
    assert "Sales Channel (dashboard filter)" in mv["grain"] and "CustomerID (distinct count key)" in mv["grain"]
    f = mv["formulas"]
    den = f"max({obj}.Per_Area_den)"
    assert f["Per Area"] == f"if(or(isNull({den}), {den} = 0), null, sum({obj}.Per_Area_num) / {den})"
    den = f"max({obj}.Customers_per_Store_den)"
    assert f["Customers per Store"] == (f"if(or(isNull({den}), {den} = 0), null, distinct(if("
                                        f"{obj}.Customers_per_Store_has > 0, {obj}.CustomerID, null)) / {den})")
    assert "sum(" + obj + ".Avg_Ratio_sum)" in f["Avg Ratio"] and "max(" + obj + ".Avg_Ratio_cnt_2)" in f["Avg Ratio"]
    assert {x["measure"]: x["formula"] for x in ins["formulas"]} == f
    assert not any("adds up" in r for r in mv["reviews"]) and not [
        c for c in plan["manual_checks"] if mv["name"] in c["object"]]


SALES = {"StoreID": [1, 1, 1, 2, 3, 3, 4], "CustomerID": [10, 10, 11, 10, 12, 13, 13],
         "Sales Channel": ["Web", "Shop", "Web", "Shop", "Web", "Mail", None],
         "Amount": [10.0, 5.0, 3.0, 8.0, 7.0, 2.0, 4.0]}
STORE = {"StoreID": [1, 2, 3, 4, 5], "Region": ["E", "E", "W", "W", "W"], "Type": ["A", "B", "A", "B", "B"],
         "Size": ["Big", "Small", "Big", "Small", "Big"], "Area": [100.0, 60.0, 50.0, 30.0, 20.0]}


def _power_bi(pd, selected):
    """Power BI per Region with the slicer on Sales[Sales Channel] (it does not filter Store: one-way)."""
    sales, store = pd.DataFrame(SALES), pd.DataFrame(STORE)
    s = sales if selected is None else sales[sales["Sales Channel"].isin(selected)]
    s = s.merge(store, on="StoreID")
    out = {}
    for r, g in s.groupby("Region"):
        st = store[store["Region"] == r]
        out[r] = (g["Amount"].sum() / st["Area"].sum(), g["CustomerID"].nunique() / len(st),
                  g["Amount"].mean() / st["Area"].mean())
    return out


@pytest.mark.parametrize("selected", [["Web"], ["Web", "Shop"], None], ids=["one", "two", "none"])
def test_the_insight_over_the_parts_gives_power_bi_numbers(plan, selected):
    duckdb = pytest.importorskip("duckdb")
    pd = pytest.importorskip("pandas")
    sqlglot = pytest.importorskip("sqlglot")
    _, mv = _mv(plan, "Parts")
    con = duckdb.connect()
    con.execute("CREATE SCHEMA PARTS_DEMO")
    sales = pd.DataFrame(SALES).rename(columns={"Sales Channel": "Sales_Channel"})
    sales["Day"] = pd.to_datetime("2024-01-01")
    for name, df in (("Sales", sales), ("Store", pd.DataFrame(STORE))):
        con.register(f"_{name}", df)
        con.execute(f"CREATE TABLE PARTS_DEMO.{name} AS SELECT * FROM _{name}")
    sql = sqlglot.transpile(mv["sql"], read="spark", write="duckdb")[0]

    from pbi_insights.reconcile.formula import Compiler, parse

    def duck(formula):                     # Incorta formula -> DuckDB over the MV rows (the reconcile compiler)
        return Compiler(lambda ref: ref[-1] if isinstance(ref, (list, tuple)) else ref.split(".")[-1], [])(parse(formula))
    cols = ", ".join(duck(mv["formulas"][m]) for m in ("Per Area", "Customers per Store", "Avg Ratio"))
    where = "" if selected is None else "WHERE Sales_Channel IN (" + ", ".join(f"'{v}'" for v in selected) + ")"
    got = {r[0]: r[1:] for r in con.execute(f"SELECT Region, {cols} FROM ({sql}) {where} GROUP BY 1").fetchall()}
    want = _power_bi(pd, selected)
    assert set(got) == set(want)
    for r in want:
        assert got[r] == pytest.approx(want[r])


def test_a_part_split_only_partly_keeps_finished_values_and_a_single_select_filter(plan):
    """Store[Size] splits the Store area, Sales[Sales Channel] does not: neither sum() nor max() of the area part is
    right with both slicers, so the MV keeps finished values and the two filters of the tab become single-select."""
    ins, mv = _mv(plan, "Two slicers")
    assert mv["formulas"] == {} and mv["notes"][0].startswith("stores the finished measure values")
    flt = [f for f in plan["dashboard_filters"] if f["tab"] == "Two slicers"]
    assert len(flt) == 2 and all(f["type"] == "Dashboard filter (prompt, single-select)" for f in flt)
    assert all(f["type"] == "Dashboard filter (prompt)" for f in plan["dashboard_filters"] if f["tab"] == "Parts")
    (mc,) = [c for c in plan["manual_checks"] if c["object"] == mv["name"]]
    assert mc["risk"] == "High" and "single-select" in mc["action"]


def test_a_snowflaked_calendar_is_a_dimension(plan):
    """Calendar is on the many side of Calendar -> Axis (a lookup), but one row per date: a dimension, so the
    insight Calendar[MonthKey] x Total is based on Sales, and no Decision Log entry is needed."""
    ins = next(i for i in plan["insights"] if i["tab"] == "Calendar")
    assert ins["base_table"] == "PARTS_DEMO.Sales"
    assert not [d for d in plan["decisions"] if d["topic"] == "Base table" and d["decision"].startswith(ins["id"])]


def test_multi_fact_insight_has_a_base_field_per_measure(plan):
    """Sales and Returns both aggregated, joined only through Store: neither reaches the other, so each measure's
    Base Field is the fact it aggregates (never a base picked by name, never a Decision Log entry)."""
    ins = next(i for i in plan["insights"] if i["tab"] == "Two facts" and i["dimensions"].endswith(".Region"))
    assert ins["base_table"] == ""
    assert ins["base_fields"] == [{"measure": "Total", "fact": "PARTS_DEMO.Sales", "table": "Sales"},
                                  {"measure": "Returned", "fact": "PARTS_DEMO.Returns", "table": "Returns"}]
    assert ins["base_text"] == "Base Field per measure: Total -> PARTS_DEMO.Sales; Returned -> PARTS_DEMO.Returns"
    assert "Check: multi-fact insight (stitched): compare one number with Power BI" in ins["notes"]
    assert not [d for d in plan["decisions"] if d["topic"] == "Base table"]
    (mc,) = [c for c in plan["manual_checks"] if c["issue"].startswith("multi-fact insight (stitched)")]
    assert mc["object"] == ins["id"]


def test_a_column_power_bi_does_not_propagate_is_not_joined(plan):
    """Sales[Sales Channel] does not filter Returns in Power BI (Sales -> Store is one-way): the slicer leaves Returned
    alone (a note, no join), and an insight grouped by it repeats Returned's total on every row in Power BI, which a
    join would split: that insight is based on the tab MV."""
    ins = next(i for i in plan["insights"] if i["tab"] == "Two facts" and i["dimensions"].endswith(".Region"))
    assert ("slicer Sales[Sales Channel] does not filter Returned (Returns), in Power BI either: no join added"
            in ins["notes"])
    assert not [j for j in plan["joins"] if j["child"] == "PARTS_DEMO.Returns" and "Filter_MV" in j["parent"]]
    assert not [x for x in plan["filter_reach"]["after"] if x["tab"] == "Two facts"]
    by_channel = next(i for i in plan["insights"] if i["tab"] == "Two facts" and i["pbi_visual"] != "slicer"
                      and "Channel" in i["dimensions"])
    assert by_channel["base_table"] == "PARTS_DEMO.TWO_FACTS_TAB_MV" and by_channel["tab_class"] == "tab-mv"
    assert any("repeats its total on every Sales Channel row" in n for n in by_channel["notes"])


def test_one_measure_over_two_facts_is_based_on_the_stacked_fact_mv(plan):
    """Net = SUM(Sales) - SUM(Returns): one measure pill has one Base Field, so the facts' rows are stacked
    (Returns_Sales_STACK_MV) and the measure reads each fact's part."""
    ins = next(i for i in plan["insights"] if i["tab"] == "Net")
    obj = "PARTS_DEMO.Returns_Sales_STACK_MV"
    assert ins["base_table"] == obj and not ins["base_fields"] and ins["tab_class"] != "tab-mv"
    (f,) = [f["formula"] for f in ins["formulas"] if f["measure"] == "Net"]
    s, r = f"sum({obj}.Sales_Amount)", f"sum({obj}.Returns_Amount)"
    assert f == f"(if(isNull({s}), 0, {s}) - if(isNull({r}), 0, {r}))"          # + / - between measures: blank as 0
    mv = next(m for m in plan["mvs"] if m["name"] == "Returns_Sales_STACK_MV")
    assert mv["serves"] == [ins["id"]] and mv["measures"] == ["Net"] and mv["status"] == "Proposed"


def test_every_data_insight_has_a_base(plan):
    """No insight ends with no base: a base table, or a Base Field for every measure that reads a table."""
    for i in plan["insights"]:
        if i["pbi_visual"] == "slicer" or not (i["measures"] or i["dimensions"]):
            continue
        assert i["base_table"] or (i["base_fields"] and all(b["fact"] for b in i["base_fields"])), i["id"]


def test_a_distinct_count_that_cannot_keep_its_rows_keeps_finished_values(plan):
    """DISTINCTCOUNT(Calendar[MonthKey]) counts every month (Calendar is not filtered by Store), but the MV rows come
    from the Sales rows: months with no sales would drop out, so the MV keeps finished values (single-select)."""
    ins, mv = _mv(plan, "Months")
    assert mv["formulas"] == {} and mv["parts"] == []
    (f,) = [f for f in plan["dashboard_filters"] if f["tab"] == "Months"]
    assert f["type"] == "Dashboard filter (prompt, single-select)"
