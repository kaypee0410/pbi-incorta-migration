"""The prior-period MV: ago() measures (DATEADD ...) in an insight with no date grouping need <fact>_PM_MV, the fact's
rows (Row_Type 'current') UNION ALL a copy with the date moved forward (Row_Type 'prior_copy'), with <col>_PM columns.
It is then the fact's one Incorta object: every insight, join and business view on the fact reads it, so a slicer on
the fact's own columns reaches all of them. Insights with a date grouping keep ago(); counts keep the current rows.
"""
from __future__ import annotations

import json
import zipfile

import pytest

from pbi_insights.incorta.plan import build_plan, pm_sql
from pbi_insights.pipeline import Options, analyze

MEASURES = {"Total": "SUM(Sales[Amount])",
            "Sales PM": "CALCULATE([Total], DATEADD('Date'[Date], -1, MONTH))",
            "Sales YTD": "TOTALYTD([Total], 'Date'[Date])",
            "Rows": "COUNTROWS(Sales)",
            "Regions": "DISTINCTCOUNT(Sales[Region])"}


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
                _visual(4, "card", [("Sales", "Sales YTD", M)], 930),
                _visual(5, "tableEx", [("Sales", "Region", C), ("Sales", "Rows", M), ("Sales", "Regions", M)], 1240)]}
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


def test_one_fact_object_with_prior_period_copies(plan):
    mv = next(m for m in plan["mvs"] if m["name"] == "Sales_PM_MV")
    assert mv["kind"] == "Period MV"                                 # prior-period and period-to-date copies
    assert "CAST(add_months(Day, 1) AS TIMESTAMP) AS Day" in mv["sql"] and "Amount AS Amount_PM" in mv["sql"]
    assert "'current' AS Row_Type" in mv["sql"] and "'prior_copy' AS Row_Type" in mv["sql"]
    assert "UNION ALL" in mv["sql"] and "pm_row" not in mv["sql"]
    data = [i for i in plan["insights"] if i["pbi_visual"] in ("card", "tableEx")]
    assert {i["base_table"] for i in data} == {"PM_DEMO.Sales_PM_MV"}          # every insight on the fact
    assert sorted(mv["serves"]) == sorted(i["id"] for i in data)
    table = _ins(plan, "tableEx", 0)
    f = {x["measure"]: x["formula"] for x in table["formulas"]}
    assert f["Sales PM"] == "sum(PM_DEMO.Sales_PM_MV.Amount_PM)"
    assert f["Total"] == "sum(PM_DEMO.Sales_PM_MV.Amount)"
    (join,) = [j for j in plan["joins"] if j["child_table"] == "Sales" and j["status"] != "Not needed"]
    assert join["child"] == "PM_DEMO.Sales_PM_MV" and join["child_columns"] == ["Day"]
    assert not [j for j in plan["joins"] if "(for Sales_PM_MV)" in j["pbi_relationship"]]   # no copied joins
    src = next(r for r in plan["source_map"] if r["pbi_table"] == "Sales")
    assert src["incorta_table"] == "Sales" and src["reads_as"] == "Sales_PM_MV"     # loaded once, read as the MV
    cols = [r for r in plan["business_schema"] if r["view"] == "Sales" and r["kind"] == "Column"]
    assert cols and all(r["source"].startswith("PM_DEMO.Sales_PM_MV.") for r in cols)


def test_a_date_grouping_keeps_ago_and_ytd_reads_the_period_copies(plan):
    by_month = _ins(plan, "tableEx", 1)
    assert by_month["base_table"] == "PM_DEMO.Sales_PM_MV"
    m = next(r for r in plan["measures"] if r["measure"] == "Sales PM")
    assert "ago(" in m["formula"] and "Sales_PM_MV.Amount," in m["formula"]      # the copies hold 0 in Amount
    ytd = _ins(plan, "card", 1)                                                  # no date grouping: period copies
    assert {f["measure"]: f["formula"] for f in ytd["formulas"]}["Sales YTD"] == "sum(PM_DEMO.Sales_PM_MV.Amount_YTD)"
    assert not [c for c in plan["manual_checks"] if "time-series measures" in str(c)]
    (mc,) = [c for c in plan["manual_checks"] if c.get("period_one")]           # no date filter: the check stays
    assert mc["risk"] == "Medium" and mc["insights"] == [ytd["id"]] and "exact when the dashboard selects one month" \
        in mc["issue"]


def test_counts_keep_the_current_rows(plan):
    f = {r["measure"]: r["formula"] for r in plan["measures"]}
    assert 'PM_DEMO.Sales_PM_MV.Row_Type = "current"' in f["Rows"]
    assert 'PM_DEMO.Sales_PM_MV.Row_Type = "current"' in f["Regions"]
    assert "Row_Type" not in f["Total"]                                         # sums stay as they are


def test_countrows_and_distinct_count_match_on_the_pm_mv():
    """DuckDB: COUNTROWS and DISTINCTCOUNT with Row_Type = 'current' on the PM MV give the fact's result (and the
    copies would change them without it)."""
    duckdb = pytest.importorskip("duckdb")
    pd = pytest.importorskip("pandas")
    f = pd.DataFrame({"Day": pd.to_datetime(["2024-01-10", "2024-01-31", "2024-02-15", "2024-12-20"]).date,
                      "Region": ["N", "S", "N", None], "Amount": [10.0, 5.0, 7.0, 1.0]})
    con = duckdb.connect()
    con.register("f", f)
    sql = pm_sql("f", ["Day", "Region", "Amount"], "Day", ["Amount"], [(1, "Month"), (1, "Year")], dialect="duckdb")
    fact = con.execute("SELECT count(*), count(DISTINCT Region) FROM f").fetchone()
    cur = con.execute(f"SELECT sum(CASE WHEN Row_Type = 'current' THEN 1 ELSE 0 END), "
                      f"count(DISTINCT CASE WHEN Row_Type = 'current' THEN Region END) FROM ({sql})").fetchone()
    assert cur == fact == (4, 2)
    assert con.execute(f"SELECT count(*) FROM ({sql})").fetchone()[0] == 12      # without the filter: 3x the rows
    for month in ("2024-02", "2025-01"):                                     # a slicer on the moved month
        got = con.execute(f"SELECT sum(CASE WHEN Row_Type = 'current' THEN 1 ELSE 0 END), sum(Amount) FROM ({sql}) "
                          f"WHERE strftime(Day, '%Y-%m') = '{month}'").fetchone()
        want = con.execute(f"SELECT count(*), coalesce(sum(Amount), 0) FROM f "
                           f"WHERE strftime(Day, '%Y-%m') = '{month}'").fetchone()
        assert (got[0] or 0, got[1] or 0) == want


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
    assert str(con.execute(f"SELECT max(Day) FROM ({sql}) WHERE Row_Type = 'prior_copy' AND Region = 'S'").fetchone()[0]) \
        == "2024-02-29"
