"""The prior-period MV: ago() measures (DATEADD ...) in an insight with no date grouping read <fact>_PM_MV, the fact's
rows UNION ALL the rows with the date moved forward, with <col>_PM columns. Insights with a date grouping keep ago().
"""
from __future__ import annotations

import json
import zipfile

import pytest

from pbi_insights.incorta.plan import build_plan, pm_sql
from pbi_insights.pipeline import Options, analyze

MEASURES = {"Total": "SUM(Sales[Amount])",
            "Sales PM": "CALCULATE([Total], DATEADD('Date'[Date], -1, MONTH))",
            "Sales YTD": "TOTALYTD([Total], 'Date'[Date])"}


def _m(table):
    return ["let", f'    Source = Sql.Database("srv", "db", [Query="select * from dbo.{table}"])', "in", "    Source"]


def tmsl() -> dict:
    cols = {"Sales": [("Day", "dateTime"), ("Region", "string"), ("Amount", "double")],
            "Date": [("Date", "dateTime"), ("Month", "string")]}
    tables = [{"name": t, "columns": [{"name": c, "dataType": d, "sourceColumn": c} for c, d in cs],
               "partitions": [{"name": "p", "source": {"type": "m", "expression": _m(t)}}],
               "measures": [{"name": k, "expression": v} for k, v in MEASURES.items()] if t == "Sales" else []}
              for t, cs in cols.items()]
    return {"model": {"tables": tables, "relationships": [
        {"name": "r1", "fromTable": "Sales", "fromColumn": "Day", "toTable": "Date", "toColumn": "Date"}]}}


def _visual(i, vtype, items, y=0):
    selects = [{kind: {"Expression": {"SourceRef": {"Source": ent[0].lower()}}, "Property": prop},
                "Name": f"{ent}.{prop}"} for ent, prop, kind in items]
    cfg = {"name": f"v{i}", "layouts": [{"position": {"x": 0, "y": y, "width": 400, "height": 300}}],
           "singleVisual": {"visualType": vtype,
                            "projections": {"Values": [{"queryRef": f"{e}.{p}"} for e, p, _ in items]},
                            "prototypeQuery": {"Version": 2, "Select": selects,
                                               "From": [{"Name": "s", "Entity": "Sales", "Type": 0},
                                                        {"Name": "d", "Entity": "Date", "Type": 0}]}}}
    return {"x": 0, "y": y, "z": i, "width": 400, "height": 300, "config": json.dumps(cfg), "filters": "[]"}


def layout() -> dict:
    C, M = "Column", "Measure"
    page = {"name": "s0", "displayName": "Trend", "ordinal": 0, "width": 1280, "height": 720, "filters": "[]",
            "config": "{}", "visualContainers": [
                _visual(1, "card", [("Sales", "Sales PM", M)]),
                _visual(2, "tableEx", [("Sales", "Region", C), ("Sales", "Total", M), ("Sales", "Sales PM", M)], 310),
                _visual(3, "tableEx", [("Date", "Month", C), ("Sales", "Sales PM", M)], 620),
                _visual(4, "card", [("Sales", "Sales YTD", M)], 930)]}
    return {"sections": [page]}


@pytest.fixture(scope="module")
def plan(tmp_path_factory):
    path = tmp_path_factory.mktemp("pm") / "pm.pbit"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("DataModelSchema", json.dumps(tmsl()).encode("utf-16-le"))
        z.writestr("Report/Layout", json.dumps(layout()).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    return build_plan(analyze(path, Options()), report_name="PM Demo", check_data=False)


def _ins(plan, vtype, n):
    return [i for i in plan["insights"] if i["pbi_visual"] == vtype][n]


def test_insights_without_a_date_grouping_read_the_pm_mv(plan):
    mv = next(m for m in plan["mvs"] if m["kind"] == "Prior-period MV")
    assert mv["name"] == "Sales_PM_MV"
    assert "CAST(add_months(Day, 1) AS TIMESTAMP) AS Day" in mv["sql"] and "Amount AS Amount_PM" in mv["sql"]
    assert "UNION ALL" in mv["sql"] and "1 AS pm_row" in mv["sql"]
    card, table = _ins(plan, "card", 0), _ins(plan, "tableEx", 0)
    assert card["base_table"] == table["base_table"] == "PM_DEMO.Sales_PM_MV"
    f = {x["measure"]: x["formula"] for x in table["formulas"]}
    assert f["Sales PM"] == "sum(PM_DEMO.Sales_PM_MV.Amount_PM)"
    assert f["Total"] == "sum(PM_DEMO.Sales_PM_MV.Amount)"
    joins = [j for j in plan["joins"] if j["child"] == "PM_DEMO.Sales_PM_MV"]
    assert len(joins) == 1 and joins[0]["child_columns"] == ["Day"]


def test_a_date_grouping_keeps_ago_and_ytd_stays_a_manual_check(plan):
    by_month = _ins(plan, "tableEx", 1)
    assert "Sales_PM_MV" not in by_month["base_table"]
    ytd = _ins(plan, "card", 1)
    assert "Sales_PM_MV" not in ytd["base_table"]
    mc = [c for c in plan["manual_checks"] if "time-series measures" in str(c)]
    assert len(mc) == 1 and ytd["id"] in str(mc[0]) and _ins(plan, "card", 0)["id"] not in str(mc[0])


def test_pm_columns_hold_the_previous_month(tmp_path):
    """DuckDB on a few rows: sum(Amount_PM) per month = the previous month's sum(Amount); the current rows keep the
    totals; Jan 31 moves to Feb 28."""
    duckdb = pytest.importorskip("duckdb")
    pd = pytest.importorskip("pandas")
    f = pd.DataFrame({"Day": pd.to_datetime(["2024-01-10", "2024-01-31", "2024-02-15", "2024-03-01"]).date,
                      "Region": ["N", "S", "N", "N"], "Amount": [10.0, 5.0, 7.0, 1.0]})
    con = duckdb.connect()
    con.register("f", f)
    sql = pm_sql("f", ["Day", "Region", "Amount"], "Day", ["Amount"], [(1, "Month")], dialect="duckdb")
    got = dict(con.execute(f"SELECT strftime(Day, '%Y-%m'), sum(Amount_PM) FROM ({sql}) GROUP BY 1 "
                           f"HAVING sum(Amount_PM) <> 0").fetchall())
    assert got == {"2024-02": 15.0, "2024-03": 7.0, "2024-04": 1.0}
    assert con.execute(f"SELECT sum(Amount) FROM ({sql})").fetchone()[0] == 23.0
    assert str(con.execute(f"SELECT max(Day) FROM ({sql}) WHERE pm_row = 1 AND Region = 'S'").fetchone()[0]) \
        == "2024-02-29"
