"""Calendar period counts (analyze/periods.py calendar_spec; library: calendar_period_count; incorta/plan.py:
_calendar_columns, _calendar_route, check_calendar).

Model: Sales[Day] -> Calendar[Date] (Calendar[Date] is the one side: a date key).
   WD Month    CALCULATE(COUNTROWS(Calendar), FILTER(ALL(Calendar), IsWorkday = TRUE() && YEAR / MONTH(Date) = of A))
   WD Elapsed  CALCULATE(COUNTROWS(Calendar), DATESMTD(Calendar[Date]), Calendar[IsWorkday] = TRUE())
   Prorated    DIVIDE([Total] * [WD Elapsed], [WD Month])
   Days Year   COUNTROWS(FILTER(ALL(Calendar), YEAR(Date) = YEAR(A)))
   Days QTD    CALCULATE(COUNTROWS(Calendar), FILTER(ALL(Calendar), Date <= A && YEAR / QUARTER(Date) = of A))
   Sales Year  CALCULATE(COUNTROWS(Sales), FILTER(ALL(Calendar), YEAR(Date) = YEAR(A))): a fact count, not this rule
Tabs: ByMonth (grouped by Calendar[Month]), ByYear (Calendar[Year]), Card (no date grouping, a slicer on
Calendar[Date]), CardMonth (no date grouping, a slicer on Calendar[Month] that Month Pick reads: option (a)).
"""
from __future__ import annotations

import copy
import json
import zipfile

import pandas as pd
import pytest

from pbi_insights.analyze.dax_parser import parse_dax, walk
from pbi_insights.analyze.incorta_homes import _resolve, _vars
from pbi_insights.analyze.periods import calendar_spec
from pbi_insights.incorta.plan import calendar_check, flag_sql

CAL = "'Calendar'"
D = f"{CAL}[Date]"
A = f"MAX({D})"
MEASURES = {
    "Total": "SUM(Sales[Amount])",
    "WD Month": f"CALCULATE(COUNTROWS({CAL}), FILTER(ALL({CAL}), {CAL}[IsWorkday] = TRUE() && YEAR({D}) = YEAR({A})"
                f" && MONTH({D}) = MONTH({A})))",
    "WD Elapsed": f"CALCULATE(COUNTROWS({CAL}), DATESMTD({D}), {CAL}[IsWorkday] = TRUE())",
    "Prorated": "VAR Full = [Total] VAR E = [WD Elapsed] VAR M = [WD Month] RETURN DIVIDE(Full * E, M)",
    "Days Year": f"COUNTROWS(FILTER(ALL({CAL}), YEAR({D}) = YEAR({A})))",
    "Days QTD": f"CALCULATE(COUNTROWS({CAL}), FILTER(ALL({CAL}), {D} <= {A} && YEAR({D}) = YEAR({A}) && "
                f"QUARTER({D}) = QUARTER({A})))",
    "Sales Year": f"CALCULATE(COUNTROWS(Sales), FILTER(ALL({CAL}), YEAR({D}) = YEAR({A})))",
    "Month Pick": f"SELECTEDVALUE({CAL}[Month], \"-\")",
}
TABLES = {"Sales": [("Day", "dateTime"), ("Amount", "double")],
          "Calendar": [("Date", "dateTime"), ("Month", "string"), ("Year", "int64"), ("IsWorkday", "boolean")]}
KEY = {("Calendar", "Date")}


# ---- the detector ---------------------------------------------------------------------------------------------------
def spec(dax: str):
    ast = parse_dax(dax)
    v = _vars(ast)
    for n in walk(ast):
        if n[0] == "func" and n[1] in ("CALCULATE", "COUNTROWS", "SUMX"):
            s = calendar_spec(n, lambda x: _resolve(x, v), lambda n: (n[1], n[2]) if n[0] == "col" else None,
                              lambda n: n[1] if n[0] in ("table", "name") else None, lambda c: c in KEY)
            if s is not None:
                return s.table, s.part, s.todate, s.func, len(s.conds), s.anchor
    return None


W = f"{CAL}[IsWorkday] = TRUE()"
Y, M, Q = f"YEAR({D}) = YEAR({A})", f"MONTH({D}) = MONTH({A})", f"QUARTER({D}) = QUARTER({A})"


@pytest.mark.parametrize("dax, want", [
    (MEASURES["WD Month"], ("Calendar", "Month", False, "COUNT", 1, "MAX")),
    (MEASURES["WD Elapsed"], ("Calendar", "Month", True, "COUNT", 1, "MAX")),
    (MEASURES["Days Year"], ("Calendar", "Year", False, "COUNT", 0, "MAX")),
    (MEASURES["Days QTD"], ("Calendar", "Quarter", True, "COUNT", 0, "MAX")),
    (f"CALCULATE(COUNTROWS({CAL}), REMOVEFILTERS({CAL}), {Y}, {Q}, {W})", ("Calendar", "Quarter", False, "COUNT", 1, "MAX")),
    (f"SUMX(FILTER(ALL({CAL}), {Y} && {M}), {CAL}[Year] * 2)", ("Calendar", "Month", False, "SUM", 0, "MAX")),
    (f"CALCULATE(SUM({CAL}[Year]), DATESYTD({D}))", ("Calendar", "Year", True, "SUM", 0, "MAX")),
    (f"CALCULATE(COUNTROWS({CAL}), FILTER(ALL({CAL}), YEAR({D}) = YEAR(SELECTEDVALUE({D}))))",
     ("Calendar", "Year", False, "COUNT", 0, "SELECTEDVALUE")),
    (f"CALCULATE(COUNTROWS({CAL}), FILTER(ALL({D}), {Y} && {M}))", ("Calendar", "Month", False, "COUNT", 0, "MAX")),
    (f"CALCULATE(COUNTROWS({CAL}), FILTER(ALL({CAL}), {D} <= EOMONTH({A}, 0) && {Y} && {M}))",
     ("Calendar", "Month", False, "COUNT", 0, "MAX")),                                      # through the month-end
    (MEASURES["Sales Year"], None),                                                           # a fact table
    (f"CALCULATE(COUNTROWS({CAL}), FILTER(ALL({CAL}), {M}))", None),                           # MONTH without YEAR
    (f"CALCULATE(COUNTROWS({CAL}), FILTER(ALL({CAL}), {Y} && Sales[Amount] > 0))", None),       # another table
    (f"CALCULATE(COUNTROWS({CAL}), FILTER(ALL({CAL}), {Y} && {CAL}[Year] > [Total]))", None),   # a measure
    (f"CALCULATE(COUNTROWS({CAL}), FILTER({CAL}, {Y}))", None),                                # keeps the filters
    (f"CALCULATE(COUNTROWS({CAL}), DATESMTD({CAL}[Month]))", None),                          # not the date key
    (f"CALCULATE(COUNTROWS({CAL}), FILTER(ALL({CAL}), {D} <= {A}))", None),                   # a cumulative count
    (f"CALCULATE(COUNTROWS({CAL}), FILTER(ALL({CAL}), YEAR({D}) = YEAR({A}) - 1))", None),     # a year back
])
def test_the_detector_reads_each_form(dax, want):
    assert spec(dax) == want


# ---- the plan, end to end -------------------------------------------------------------------------------------------
def tmsl() -> dict:
    tables = []
    for name, cols in TABLES.items():
        m = ["let", f'    Source = Sql.Database("srv", "db", [Query="select * from dbo.{name}"])', "in", "    Source"]
        tables.append({"name": name, "columns": [{"name": c, "dataType": t, "sourceColumn": c} for c, t in cols],
                       "partitions": [{"name": "p", "source": {"type": "m", "expression": m}}],
                       "measures": [{"name": k, "expression": v} for k, v in MEASURES.items()] if name == "Sales" else []})
    return {"model": {"tables": tables, "relationships": [
        {"name": "r1", "fromTable": "Sales", "fromColumn": "Day", "toTable": "Calendar", "toColumn": "Date"}]}}


def _visual(i, vtype, items, y=0):
    selects, proj = [], {}
    for role, ent, prop, kind in items:
        selects.append({kind: {"Expression": {"SourceRef": {"Source": ent.lower()}}, "Property": prop},
                        "Name": f"{ent}.{prop}"})
        proj.setdefault(role, []).append({"queryRef": f"{ent}.{prop}", "active": True})
    cfg = {"name": f"v{i}", "layouts": [{"position": {"x": 10, "y": y, "width": 300, "height": 200}}],
           "singleVisual": {"visualType": vtype, "projections": proj,
                            "prototypeQuery": {"Version": 2, "Select": selects,
                                               "From": [{"Name": t.lower(), "Entity": t, "Type": 0} for t in TABLES]}}}
    return {"x": 10, "y": y, "z": i, "width": 300, "height": 200, "config": json.dumps(cfg), "filters": "[]"}


def layout() -> dict:
    C, Me = "Column", "Measure"

    def table(col, *ms):
        return _visual(1, "tableEx", [("Values", "Calendar", col, C)] + [("Values", "Sales", m, Me) for m in ms])

    tabs = {"ByMonth": [table("Month", "Prorated", "Days Year", "Days QTD")],
            "ByYear": [table("Year", "WD Month", "Days Year")],
            "Card": [_visual(1, "card", [("Values", "Sales", "Prorated", Me)]),
                     _visual(2, "slicer", [("Values", "Calendar", "Date", C)], 220)],
            "CardMonth": [_visual(1, "card", [("Values", "Sales", "Prorated", Me), ("Values", "Sales", "Month Pick", Me)]),
                          _visual(2, "slicer", [("Values", "Calendar", "Month", C)], 220)]}
    return {"sections": [{"name": f"s{i}", "displayName": n, "ordinal": i, "width": 1280, "height": 720,
                          "filters": "[]", "config": "{}", "visualContainers": v} for i, (n, v) in enumerate(tabs.items())],
            "config": "{}", "filters": "[]"}


def _pbit(tmp) -> str:
    path = tmp / "calendar.pbit"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("DataModelSchema", json.dumps(tmsl()).encode("utf-16-le"))
        z.writestr("Report/Layout", json.dumps(layout()).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    return path


@pytest.fixture(scope="module")
def plan(tmp_path_factory):
    from pbi_insights.incorta.plan import build_plan
    from pbi_insights.pipeline import Options, analyze
    return build_plan(analyze(_pbit(tmp_path_factory.mktemp("calendar")), Options()), report_name="Cal")


def rows(plan) -> dict:
    return {m["measure"]: m for m in plan["measures"]}


def ins(plan, tab) -> dict:
    return next(i for i in plan["insights"] if i["tab"] == tab and i["pbi_visual"] != "slicer")


def checks(plan, insight) -> list:
    return [c for c in plan["manual_checks"] if insight in c.get("insights", []) and c["rule"] == "calendar_period_count"]


def matched(plan, name) -> set:
    return {r for t in plan["tab_closure"]["tabs"] for m in t["measures"] if m["name"] == name
            for r in m.get("rules_matched") or []}


def test_homes_are_insight_formulas_not_ignore_filter_or_running_total(plan):
    r = rows(plan)
    for n in ("WD Month", "WD Elapsed", "Days Year", "Days QTD"):
        assert (r[n]["home"], r[n]["rule"]) == ("insight_formula", "calendar_period_count"), n
        assert not matched(plan, n) & {"ignore_filter", "filter_removal", "running_total", "period_to_date",
                                       "manual_period_to_date"}, n
    assert r["Prorated"]["home"] == "insight_formula"           # its own home back: no result set inherited
    assert "calendar_period_count" not in matched(plan, "Sales Year")


def test_the_date_table_mv_holds_one_column_per_count(plan):
    mv = next(m for m in plan["mvs"] if m["pbi_table"] == "Calendar")
    assert mv["name"] == "Calendar_CALENDAR_MV" and mv["calendar"] == [
        "Days_IsWorkday_In_Month", "Days_IsWorkday_MTD", "Days_In_Year", "Days_QTD"]
    assert "OVER (PARTITION BY year(Date), month(Date)) AS Days_IsWorkday_In_Month" in mv["sql"]
    assert ("OVER (PARTITION BY year(Date), month(Date) ORDER BY Date RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT "
            "ROW) AS Days_IsWorkday_MTD") in mv["sql"]
    assert plan["names"]["objects"]["Calendar"] == "Calendar_CALENDAR_MV"


def test_measures_read_max_of_the_column(plan):
    r = rows(plan)
    c = "CAL.Calendar_CALENDAR_MV"
    assert r["WD Month"]["formula_expanded"] == f"max({c}.Days_IsWorkday_In_Month)"
    f = r["Prorated"]["formula_expanded"]
    assert f"max({c}.Days_IsWorkday_MTD)" in f and f"max({c}.Days_IsWorkday_In_Month)" in f and "sum(" in f


def test_exact_where_the_insight_groups_inside_the_period(plan):
    assert not checks(plan, ins(plan, "ByMonth")["id"])          # month inside month / quarter / year counts
    (c,) = checks(plan, ins(plan, "ByYear")["id"])               # a year row: the largest month's count
    assert (c["risk"], c["measures"], c["period_one"]["grain"]) == ("Medium", ["WD Month"], "Month")


def test_one_period_check_on_a_card_skipped_by_a_single_select_month(plan, tmp_path):
    """Card: a plain slicer on Calendar[Date] (no presentation variable): several dates may be selected -> the check.
    CardMonth: Calendar[Month] read by SELECTEDVALUE is option (a), one month: skipped; a recorded (b) brings it back."""
    from pbi_insights.incorta.decisions import apply
    (c,) = checks(plan, ins(plan, "Card")["id"])
    assert c["risk"] == "Medium" and c["measures"] == ["Prorated"]
    card = ins(plan, "CardMonth")
    assert not checks(plan, card["id"])
    p = copy.deepcopy(plan)
    rec = tmp_path / "cal.json"
    rec.write_text(json.dumps({"Slicers read by SELECTEDVALUE: one selection or two": {
        "columns": {"Calendar[Month]": "b"}, "owner": "owner", "date": "2026-12-06"}}), encoding="utf-8")
    apply(p, rec)
    assert len(checks(p, card["id"])) == 1


def _calendar_frame() -> pd.DataFrame:
    d = pd.date_range("2023-11-01", "2025-02-28", freq="D")
    return pd.DataFrame({"Date": d, "Month": d.strftime("%b"), "Year": d.year, "IsWorkday": d.day_of_week < 5})


def _dax(f: pd.DataFrame, part: str, todate: bool, cond) -> list:
    """The DAX count of each row's period (through the row's date when todate), row by row."""
    out = []
    for x in f["Date"]:
        same = f["Date"].dt.year == x.year
        if part == "Month":
            same &= f["Date"].dt.month == x.month
        if part == "Quarter":
            same &= f["Date"].dt.quarter == x.quarter
        if todate:
            same &= f["Date"] <= x
        n = int((same & cond(f)).sum())
        out.append(n if n else None)
    return out


def test_columns_equal_the_dax_count_per_period_in_duckdb(plan):
    import duckdb
    mv = next(m for m in plan["mvs"] if m["pbi_table"] == "Calendar")
    f = _calendar_frame()
    con = duckdb.connect()
    con.register("_df", f)
    con.execute("CREATE TABLE _y AS SELECT * FROM _df")
    con.execute(f"CREATE TABLE _w AS {flag_sql('SELECT * FROM _y', mv['calendar_cases'])}")
    got = con.execute("SELECT * FROM _w ORDER BY Date").df()
    wd = lambda x: x["IsWorkday"]                                        # noqa: E731
    every = lambda x: x["IsWorkday"] | ~x["IsWorkday"]                   # noqa: E731
    for col, part, todate, cond in [("Days_IsWorkday_In_Month", "Month", False, wd),
                                    ("Days_IsWorkday_MTD", "Month", True, wd),
                                    ("Days_In_Year", "Year", False, every), ("Days_QTD", "Quarter", True, every)]:
        want = _dax(f, part, todate, cond)
        assert [None if pd.isna(v) else int(v) for v in got[col]] == want, col
    for c in plan["calendar_columns"]:                                   # the planner's own check agrees
        assert calendar_check(con, c) == 0, c["column"]
    broken = dict(plan["calendar_columns"][0], part="Year")              # a month count checked as a year: caught
    assert calendar_check(con, broken) > 0
