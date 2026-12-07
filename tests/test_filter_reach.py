"""Filter reach: every dashboard filter (slicer) must reach every insight of its tab in Incorta: the filter's object
is the insight's base object or a parent of it through the joins (child -> parent).

- An insight on a mixed-grain MV: the MV carries the filter column and joins to a column it shares with the filter
  (the filter table's key, or <table>_<column>_Filter_MV, the list of values the table and the MV join to).
- An insight whose base the filter does not reach, while a table the visual aggregates does: that table is the base.
- Otherwise a Manual Check ("filter <col> does not reach <insight>: in Incorta it would ignore this slicer").
"""
from __future__ import annotations

import json
import zipfile

import pytest

from pbi_insights.incorta.plan import build_plan
from pbi_insights.pipeline import Options, analyze

MEASURES = {"Total": "SUM(Sales[Amount])",
            "Per Area": "DIVIDE([Total], SUM(Store[Area]))",
            "Stores": "COUNTROWS(Store)"}
COLS = {"Sales": [("StoreID", "int64"), ("Channel", "string"), ("Day", "dateTime"), ("Amount", "double")],
        "Store": [("StoreID", "int64"), ("Region", "string"), ("Area", "double")],
        "Calendar": [("Day", "dateTime"), ("MonthKey", "int64")],
        "Axis": [("MonthKey", "int64"), ("Label", "string")]}
RELS = [("Sales", "StoreID", "Store", "StoreID"), ("Sales", "Day", "Calendar", "Day"),
        ("Calendar", "MonthKey", "Axis", "MonthKey")]          # Calendar is on a many side too (a "fact" by name order)


def _m(table):
    return ["let", f'    Source = Sql.Database("srv", "db", [Query="select * from dbo.{table}"])', "in", "    Source"]


def tmsl() -> dict:
    tables = [{"name": t, "columns": [{"name": c, "dataType": d, "sourceColumn": c} for c, d in cs],
               "partitions": [{"name": "p", "source": {"type": "m", "expression": _m(t)}}],
               "measures": [{"name": k, "expression": v} for k, v in MEASURES.items()] if t == "Sales" else []}
              for t, cs in COLS.items()]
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
    page = {"name": "s0", "displayName": "Main", "ordinal": 0, "width": 1280, "height": 720, "filters": "[]",
            "config": "{}", "visualContainers": [
                _visual(1, "slicer", [("Sales", "Channel", C)]),
                _visual(2, "tableEx", [("Store", "Region", C), ("Sales", "Per Area", M)], 310),     # on an MV
                _visual(3, "tableEx", [("Calendar", "MonthKey", C), ("Sales", "Total", M)], 620),     # base by name
                _visual(4, "card", [("Sales", "Stores", M)], 930),                                  # counts Store
                _visual(5, "tableEx", [("Store", "Region", C), ("Sales", "Total", M)], 1240)]}     # reaches
    return {"sections": [page]}


@pytest.fixture(scope="module")
def plan(tmp_path_factory):
    path = tmp_path_factory.mktemp("reach") / "reach.pbit"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("DataModelSchema", json.dumps(tmsl()).encode("utf-16-le"))
        z.writestr("Report/Layout", json.dumps(layout()).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    return build_plan(analyze(path, Options()), report_name="Reach Demo", check_data=False)


def _ins(plan, n):
    return next(i for i in plan["insights"] if i["id"].endswith(f"-0{n}"))


def test_before_the_fix_the_slicer_misses_the_mv(plan):
    before = {x["insight"]: x for x in plan["filter_reach"]["before"]}
    mv_ins, cal_ins, card, ok = _ins(plan, 2), _ins(plan, 3), _ins(plan, 4), _ins(plan, 5)
    assert before[mv_ins["id"]]["filter"] == "Sales[Channel]" and before[mv_ins["id"]]["mv"]
    assert card["id"] in before and ok["id"] not in before
    # Calendar[MonthKey] x Total: Calendar is a date table (a dimension), never the base in name order
    assert cal_ins["id"] not in before and cal_ins["base_table"] == "REACH_DEMO.Sales"
    assert plan["summary"]["filter_reach_fails_before"] == 2


def test_the_mv_carries_the_fact_column_and_shares_it_with_the_filter(plan):
    mv_ins = _ins(plan, 2)
    mv = next(m for m in plan["mvs"] if mv_ins["base_table"].endswith(m["name"]))
    assert mv["columns"] == ["Region", "Channel", "Per_Area_num", "Per_Area_den"]
    assert "Channel (dashboard filter)" in mv["grain"]
    assert "Channel" in mv["sql"].split("GROUP BY", 1)[1]
    assert not any("adds up" in r for r in mv["reviews"])                    # additive parts: no review left
    obj = f"REACH_DEMO.{mv['name']}"
    den = f"max({obj}.Per_Area_den)"                                         # DIVIDE: blank or 0 -> blank
    assert mv["formulas"]["Per Area"] == f"if(or(isNull({den}), {den} = 0), null, sum({obj}.Per_Area_num) / {den})"
    fmv = next(m for m in plan["mvs"] if m["kind"] == "Filter values MV")
    assert fmv["name"] == "Sales_Channel_Filter_MV" and fmv["key"] == "Channel"
    assert "SELECT DISTINCT Channel" in fmv["sql"] and "Channel IS NOT NULL" in fmv["sql"]
    joins = {(j["child"], j["parent"]): j["child_columns"] for j in plan["joins"] if j["status"] != "Not needed"}
    assert joins[("REACH_DEMO.Sales", "REACH_DEMO.Sales_Channel_Filter_MV")] == ["Channel"]
    assert joins[(f"REACH_DEMO.{mv['name']}", "REACH_DEMO.Sales_Channel_Filter_MV")] == ["Channel"]
    (f,) = plan["dashboard_filters"]
    assert f["field"] == "REACH_DEMO.Sales_Channel_Filter_MV.Channel"


def test_after_the_fix_only_the_power_bi_gap_is_a_manual_check(plan):
    after = plan["filter_reach"]["after"]
    card = _ins(plan, 4)
    assert [x["insight"] for x in after] == [card["id"]]
    (mc,) = [c for c in plan["manual_checks"] if "does not reach" in c["issue"]]
    assert mc["issue"] == (f"filter Sales[Channel] does not reach {card['id']}: in Incorta it would ignore this "
                           f"slicer")
    assert mc["risk"] == "Low" and "Power BI ignores this slicer" in mc["impact"]   # COUNTROWS(Store): one-way


def test_the_mv_filtered_on_the_carried_column_gives_power_bi_numbers(plan):
    """DuckDB on a few rows: the MV's rows for Channel = 'Web' are Power BI's Per Area with the slicer on Web
    (the store area is not filtered by the slicer: Sales -> Store is one-way)."""
    duckdb = pytest.importorskip("duckdb")
    pd = pytest.importorskip("pandas")
    sqlglot = pytest.importorskip("sqlglot")
    mv = next(m for m in plan["mvs"] if m["kind"].startswith("Insight-grain"))
    sales = pd.DataFrame({"StoreID": [1, 1, 2, 3, 3], "Channel": ["Web", "Shop", "Web", "Shop", None],
                          "Day": pd.to_datetime(["2024-01-01"] * 5), "Amount": [10.0, 5.0, 8.0, 7.0, 1.0]})
    store = pd.DataFrame({"StoreID": [1, 2, 3, 4], "Region": ["E", "E", "W", "W"], "Area": [100.0, 60.0, 50.0, 30.0]})
    con = duckdb.connect()
    con.execute("CREATE SCHEMA REACH_DEMO")
    for name, df in (("Sales", sales), ("Store", store)):
        con.register(f"_{name}", df)
        con.execute(f"CREATE TABLE REACH_DEMO.{name} AS SELECT * FROM _{name}")
    sql = sqlglot.transpile(mv["sql"], read="spark", write="duckdb")[0]
    from pbi_insights.reconcile.formula import Compiler, parse            # Incorta formula -> DuckDB over the MV rows
    f = Compiler(lambda ref: ref[-1] if isinstance(ref, (list, tuple)) else ref.split(".")[-1], [])(
        parse(mv["formulas"]["Per Area"]))
    got = dict(con.execute(f"SELECT Region, {f} FROM ({sql}) WHERE Channel = 'Web' GROUP BY 1").fetchall())
    area = store.groupby("Region")["Area"].sum()
    web = sales[sales["Channel"] == "Web"].merge(store, on="StoreID").groupby("Region")["Amount"].sum()
    assert got == pytest.approx({r: web[r] / area[r] for r in web.index})
    fmv = next(m for m in plan["mvs"] if m["kind"] == "Filter values MV")
    values = {r[0] for r in con.execute(sqlglot.transpile(fmv["sql"], read="spark", write="duckdb")[0]).fetchall()}
    assert values == {"Web", "Shop"}
