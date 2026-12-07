"""Hand-written period filters and parameter prompts (analyze/periods.py; library: manual_period_to_date,
date_filter_shift, parameter_prompt; incorta/plan.py: the period MV, _period_route, pv_filters / _period_checks).

Model: Sales[Day] -> Calendar[Date]; Param has no relationship (a parameter table).
   YTD        CALCULATE([Total], FILTER(ALL(Calendar), Date <= MAX(Date) && YEAR(Date) = YEAR(MAX(Date))))
   YTD Prev   the same through EOMONTH(MAX(Date), -1) (YTD through the previous month-end)
   PY Full    CALCULATE([Total], REMOVEFILTERS(Calendar), YEAR(Date) = YEAR(MAX(Date)) - 1) (the whole year back)
   PM Whole   FILTER(ALL(Calendar), Date >= DATE(YEAR(A), MONTH(A) - 1, 1) && Date <= EOMONTH(A, -1)) (month back)
   Running    FILTER(ALL(Calendar), Date <= MAX(Date)): no period condition, a running total (unchanged)
Tabs: ByMonth (grouped by Calendar[Month]), ByDay (Calendar[Date]), ByYear (Calendar[Year]), Card (no date grouping,
a slicer on Calendar[Date]), CardMonth (no date grouping, a slicer on Calendar[Month] that Month Pick reads), Param
(a slicer on Param[Choice] that Choice Pick reads), Log (Log has no relationship either, but the tab's table groups by
Log[Kind] and sums Log[Qty]: its slicer filters data, so it stays a dashboard filter).
"""
from __future__ import annotations

import copy
import json
import zipfile

import pytest

from pbi_insights.analyze.dax_parser import parse_dax, walk
from pbi_insights.analyze.incorta_homes import _resolve, _vars
from pbi_insights.analyze.periods import calculate_spec
from pbi_insights.incorta.plan import period_check_sql, period_copies, period_suffix, pm_sql

CAL = "'Calendar'"
A = f"MAX({CAL}[Date])"
MEASURES = {
    "Total": "SUM(Sales[Amount])",
    "YTD": f"CALCULATE([Total], FILTER(ALL({CAL}), {CAL}[Date] <= {A} && YEAR({CAL}[Date]) = YEAR({A})))",
    "YTD Prev": f"VAR A = {A} VAR E = EOMONTH(A, -1) RETURN "
                f"CALCULATE([Total], FILTER(ALL({CAL}), {CAL}[Date] <= E && YEAR({CAL}[Date]) = YEAR(A)))",
    "PY Full": f"VAR C = {A} RETURN CALCULATE([Total], REMOVEFILTERS({CAL}), YEAR({CAL}[Date]) = YEAR(C) - 1)",
    "PM Whole": f"VAR C = {A} RETURN CALCULATE([Total], FILTER(ALL({CAL}), {CAL}[Date] >= DATE(YEAR(C), MONTH(C) - 1, 1)"
                f" && {CAL}[Date] <= EOMONTH(C, -1)))",
    "Running": f"CALCULATE([Total], FILTER(ALL({CAL}), {CAL}[Date] <= {A}))",
    "Month Pick": "SELECTEDVALUE('Calendar'[Month], \"-\")",
    "Choice Pick": "SELECTEDVALUE(Param[Choice], \"x\")",
    "Log Qty": "SUM(Log[Qty])",
}
TABLES = {"Sales": [("Day", "dateTime"), ("Region", "string"), ("Amount", "double")],
          "Calendar": [("Date", "dateTime"), ("Month", "string"), ("Year", "int64")],
          "Param": [("Choice", "string")], "Log": [("Kind", "string"), ("Qty", "double")]}


# ---- the detector ---------------------------------------------------------------------------------------------------
def spec(dax: str):
    ast = parse_dax(dax)
    v = _vars(ast)
    out = [calculate_spec(n[2], lambda x: _resolve(x, v), lambda n: (n[1], n[2]) if n[0] == "col" else None,
                          lambda n: n[1] if n[0] == "table" else None)
           for n in walk(ast) if n[0] == "func" and n[1] == "CALCULATE"]
    s = out[0]
    return None if s is None else (s.kind, s.part, s.n, s.move, s.whole, s.anchor)


SV = f"SELECTEDVALUE({CAL}[Date])"


@pytest.mark.parametrize("dax, want", [
    (MEASURES["YTD"], ("todate", "Year", 0, 0, False, "MAX")),
    (MEASURES["YTD Prev"], ("todate", "Year", 1, 0, True, "MAX")),                      # through the previous month-end
    (f"VAR A = {A} VAR P = EDATE(A, -12) RETURN CALCULATE([Total], FILTER(ALL({CAL}), {CAL}[Date] <= EOMONTH(P, -1) "
     f"&& YEAR({CAL}[Date]) = YEAR(P)))", ("todate", "Year", 1, 12, True, "MAX")),       # the previous year's
    (f"CALCULATE([Total], FILTER(ALL({CAL}[Date]), {CAL}[Date] <= EOMONTH({A}, 0) && YEAR({CAL}[Date]) = YEAR({A}) "
     f"&& QUARTER({CAL}[Date]) = QUARTER({A})))", ("todate", "Quarter", 0, 0, True, "MAX")),
    (f"CALCULATE([Total], FILTER(ALL({CAL}), {CAL}[Date] <= {SV} && YEAR({CAL}[Date]) = YEAR({SV}) "
     f"&& MONTH({CAL}[Date]) = MONTH({SV})))", ("todate", "Month", 0, 0, False, "SELECTEDVALUE")),
    (MEASURES["PY Full"], ("ago", "Year", 1, 0, True, "MAX")),
    (f"CALCULATE([Total], FILTER(ALL({CAL}), YEAR({CAL}[Date]) = YEAR({A}) - 2))", ("ago", "Year", 2, 0, True, "MAX")),
    (MEASURES["PM Whole"], ("ago", "Month", 1, 0, True, "MAX")),
    (f"CALCULATE([Total], FILTER(ALL({CAL}), {CAL}[Date] > EOMONTH({A}, -3) && {CAL}[Date] <= EOMONTH({A}, -2)))",
     ("ago", "Month", 2, 0, True, "MAX")),
    (MEASURES["Running"], None),                                                         # cumulative: running_total
    (f"CALCULATE([Total], FILTER(ALL({CAL}), {CAL}[Year] = 2024 && YEAR({CAL}[Date]) = YEAR({A})))", None),
    (f"CALCULATE([Total], FILTER(ALL({CAL}), {CAL}[Date] <= MAX(Sales[Day]) && YEAR({CAL}[Date]) = YEAR({A})))", None),
    (f"CALCULATE([Total], FILTER(ALL({CAL}), {CAL}[Date] <= {A} && MONTH({CAL}[Date]) = MONTH({A})))", None),  # no YEAR
    (f"CALCULATE([Total], REMOVEFILTERS(Sales), YEAR({CAL}[Date]) = YEAR({A}) - 1)", None),   # removes another table
])
def test_the_detector_reads_each_form(dax, want):
    assert spec(dax) == want


# ---- the period MV SQL ----------------------------------------------------------------------------------------------
def test_average_copies_per_row():
    assert period_copies("Year") == 5.5 and period_copies("Year", 1) == 5.5 and period_copies("Year", 0, 12) == 6.5
    assert period_copies("Quarter") == 1 and period_copies("Month") == 0
    assert [period_suffix(*x) for x in (("Year", 0, 0), ("Year", 1, 0), ("Year", 0, 12), ("Quarter", 0, 3))] == \
        ["YTD", "YTDL", "PY_YTD", "PQ_QTD"]


@pytest.mark.parametrize("periods", [[("Year", 0, 0)], [("Year", 1, 0), ("Quarter", 0, 0)], [("Year", 0, 12)],
                                     [("Quarter", 1, 0), ("Month", 0, 0)]])
def test_period_copies_give_the_running_sum_per_month(periods):
    """DuckDB: sum(<col>_YTD ...) per month = the running sum from the period start (lag, move); the current rows keep
    the fact's total."""
    duckdb = pytest.importorskip("duckdb")
    pd = pytest.importorskip("pandas")
    days = ["2024-11-03", "2025-01-15", "2025-02-10", "2025-03-05", "2025-03-20", "2025-07-01", "2025-12-31",
            "2026-01-10"]
    f = pd.DataFrame({"Day": pd.to_datetime(days).date, "Amount": [3.0, 1, 2, 4, 8, 16, 32, 64]})
    con = duckdb.connect()
    con.register("_f", f)
    con.execute("CREATE TABLE _pm AS " + pm_sql("_f", ["Day", "Amount"], "Day", ["Amount"], [], dialect="duckdb",
                                                 periods=periods))
    month = "CAST(date_trunc('month', CAST(Day AS DATE)) AS DATE)"
    for x in periods:
        assert con.execute(period_check_sql("Amount", period_suffix(*x), month, *x)).fetchone()[0] == 0, x
    assert con.execute("SELECT sum(Amount) FROM _pm WHERE Row_Type = 'current'").fetchone()[0] == f["Amount"].sum()
    assert con.execute("SELECT sum(Amount) FROM _pm WHERE Row_Type <> 'current'").fetchone()[0] == 0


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
    C, M = "Column", "Measure"

    def table(col, *ms):
        return _visual(1, "tableEx", [("Values", "Calendar", col, C)] + [("Values", "Sales", m, M) for m in ms])

    tabs = {"ByMonth": [table("Month", "YTD", "YTD Prev", "PM Whole")],
            "ByDay": [table("Date", "YTD Prev", "PM Whole", "YTD")],
            "ByYear": [table("Year", "YTD", "PY Full")],
            "Card": [_visual(1, "card", [("Values", "Sales", "YTD", M), ("Values", "Sales", "PY Full", M)]),
                     _visual(2, "slicer", [("Values", "Calendar", "Date", C)], 220)],
            "CardMonth": [_visual(1, "card", [("Values", "Sales", "YTD", M), ("Values", "Sales", "Month Pick", M)]),
                          _visual(2, "slicer", [("Values", "Calendar", "Month", C)], 220)],
            "Param": [_visual(1, "card", [("Values", "Sales", "Choice Pick", M), ("Values", "Sales", "Total", M)]),
                      _visual(2, "slicer", [("Values", "Param", "Choice", C)], 220)],
            "Log": [_visual(1, "tableEx", [("Values", "Log", "Kind", C), ("Values", "Sales", "Log Qty", M)]),
                    _visual(2, "slicer", [("Values", "Log", "Kind", C)], 220)]}
    return {"sections": [{"name": f"s{i}", "displayName": n, "ordinal": i, "width": 1280, "height": 720,
                          "filters": "[]", "config": "{}", "visualContainers": v} for i, (n, v) in enumerate(tabs.items())],
            "config": "{}", "filters": "[]"}


def _pbit(tmp) -> str:
    path = tmp / "periods.pbit"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("DataModelSchema", json.dumps(tmsl()).encode("utf-16-le"))
        z.writestr("Report/Layout", json.dumps(layout()).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    return path


@pytest.fixture(scope="module")
def plan(tmp_path_factory):
    from pbi_insights.incorta.plan import build_plan
    from pbi_insights.pipeline import Options, analyze
    return build_plan(analyze(_pbit(tmp_path_factory.mktemp("periods")), Options()), report_name="Periods")


def rows(plan) -> dict:
    return {m["measure"]: m for m in plan["measures"]}


def ins(plan, tab) -> dict:
    return next(i for i in plan["insights"] if i["tab"] == tab and i["pbi_visual"] != "slicer")


def checks(plan, insight, rule=None) -> list:
    return [c for c in plan["manual_checks"] if insight in c.get("insights", []) and (rule is None or c["rule"] == rule)]


def matched(plan, name) -> set:
    return {r for t in plan["tab_closure"]["tabs"] for m in t["measures"] if m["name"] == name
            for r in m.get("rules_matched") or []}


def test_homes_are_time_series_not_running_total_or_ignore_filter(plan):
    r = rows(plan)
    for n in ("YTD", "YTD Prev"):
        assert (r[n]["home"], r[n]["rule"]) == ("time_series", "manual_period_to_date"), n
        assert "running_total" not in matched(plan, n) and "filter_removal" not in matched(plan, n)
    for n in ("PY Full", "PM Whole"):
        assert (r[n]["home"], r[n]["rule"]) == ("time_series", "date_filter_shift"), n
        assert not matched(plan, n) & {"ignore_filter", "filter_removal", "running_total"}, n


def test_month_grain_reads_todate_and_ago(plan):
    i = ins(plan, "ByMonth")
    r = rows(plan)
    s = "PERIODS.Sales_PM_MV.Amount"                     # the fact's object is its period MV (the Card tab needs it)
    assert r["YTD"]["formula_expanded"] == f'sum({s}, toDate(PERIODS.Calendar.Date, "YEAR"))'   # library date_parts
    assert r["YTD Prev"]["formula_expanded"] == \
        f'(sum({s}, toDate(PERIODS.Calendar.Date, "YEAR")) - sum({s}))'          # through the previous month-end
    assert r["PM Whole"]["formula_expanded"] == f'sum({s}, ago(PERIODS.Calendar.Date, 1, "Month"))'
    assert not checks(plan, i["id"]) and any("blank shown as 0" in n for n in i["notes"])


def test_day_grain_month_end_and_whole_month_are_high_checks(plan):
    i = ins(plan, "ByDay")
    by = {c["rule"]: c for c in checks(plan, i["id"])}
    assert by["manual_period_to_date"]["risk"] == "High" and by["manual_period_to_date"]["measures"] == ["YTD Prev"]
    assert by["date_filter_shift"]["risk"] == "High" and by["date_filter_shift"]["measures"] == ["PM Whole"]


def test_year_grain_is_a_coarse_check_and_a_whole_year_back_is_exact(plan):
    i = ins(plan, "ByYear")
    (c,) = checks(plan, i["id"])
    assert (c["rule"], c["risk"], c["measures"]) == ("manual_period_to_date", "Medium", ["YTD"])
    assert "grouped by year" in c["issue"]


def test_no_date_grouping_reads_the_period_mv(plan):
    mv = next(m for m in plan["mvs"] if m["name"] == "Sales_PM_MV")
    assert mv["kind"] == "Period MV" and mv["pm"]["periods"] == [("Year", 0, 0)] and mv["pm"]["shifts"] == [(1, "Year")]
    assert "'YTD_copy' AS Row_Type" in mv["sql"] and "CROSS JOIN (VALUES (0), (1)" in mv["sql"]
    card = ins(plan, "Card")
    f = {x["measure"]: x["formula"] for x in card["formulas"]}
    assert f["YTD"] == "sum(PERIODS.Sales_PM_MV.Amount_YTD)" and f["PY Full"] == "sum(PERIODS.Sales_PM_MV.Amount_PY)"
    assert plan["summary"]["period_mvs"] == 1


def test_one_month_check_stays_on_a_day_level_date_filter(plan):
    """The Card tab's date filter is Calendar[Date], a day-level column (option a, single-select): one month is not
    guaranteed, so the period-copy checks stay."""
    card = ins(plan, "Card")
    one = [c for c in checks(plan, card["id"]) if c.get("period_one")]
    assert {(c["rule"], c["period_one"]["grain"]) for c in one} == {("manual_period_to_date", "Month"),
                                                                    ("date_filter_shift", "Year")}
    assert all(c["risk"] == "Medium" for c in one)


def test_one_month_check_skipped_on_a_single_select_month_filter(plan, tmp_path):
    """CardMonth: Calendar[Month] is a month-level column read by SELECTEDVALUE, so its filter is a presentation
    variable, option (a) by default: one month is guaranteed and the check is skipped. A recorded (b) (multi-select)
    brings it back."""
    from pbi_insights.incorta.decisions import apply
    card = ins(plan, "CardMonth")
    f = next(x for x in plan["dashboard_filters"] if x["tab"] == "CardMonth")
    assert (f["pv_option"], f["grain"]) == ("a", "Month")
    assert not [c for c in checks(plan, card["id"]) if c.get("period_one")]
    assert plan["summary"]["period_checks_skipped"] == 1
    p = copy.deepcopy(plan)
    rec = tmp_path / "periods.json"
    rec.write_text(json.dumps({"Slicers read by SELECTEDVALUE: one selection or two": {
        "columns": {"Calendar[Month]": "b"}, "owner": "owner", "date": "2026-12-06"}}), encoding="utf-8")
    apply(p, rec)
    back = [c for c in checks(p, card["id"]) if c.get("period_one")]
    assert len(back) == 1 and back[0]["risk"] == "Medium" and p["summary"]["period_checks_skipped"] == 0
    assert p["summary"]["manual_check_groups"] == len(p["manual_check_groups"])


def test_a_parameter_table_slicer_is_a_prompt_only(plan):
    pv = next(v for v in plan["presentation_variables"] if v["bound_to"] == "Param[Choice]")
    assert pv["prompt_only"] and pv["filters"] == ["Param: prompt only ($pv_param_choice)"]
    assert not [f for f in plan["dashboard_filters"] if f["table"] == "Param"]
    (d,) = [x for x in plan["decisions"] if x["topic"] == "Slicers read by SELECTEDVALUE: one selection or two"]
    assert "Param[Choice]" not in d["pv_defaults"] and plan["summary"]["pv_prompts"] == 1
    assert not [c for c in plan["manual_checks"] if "Param[" in c["issue"]]


def test_a_period_mv_over_the_limit_is_a_result_set(tmp_path, monkeypatch):
    from pbi_insights.incorta.plan import build_plan
    from pbi_insights.pipeline import Options, analyze
    monkeypatch.setenv("PERIOD_MV_MAX_ROWS", "1000")
    data = analyze(_pbit(tmp_path), Options())
    for t in data["model"]["tables"]:
        if t["name"] == "Sales":
            t["row_count"] = 500                         # x (1 + 1 PY copy + 5.5 YTD copies) = 3,750 > 1,000
    p = build_plan(data, report_name="Periods")
    card = ins(p, "Card")
    big = [c for c in checks(p, card["id"]) if "PERIOD_MV_MAX_ROWS" in c["issue"]]
    assert len(big) == 1 and big[0]["rule"] == "manual_period_to_date" and "3,750" in big[0]["issue"]
    assert "the measure per month" in card["result_set"] and p["summary"]["period_result_sets"] >= 1
    assert not [m for m in p["mvs"] if m["name"] == "Sales_PM_MV"]               # the card is a result set as a whole
    assert not [c for c in checks(p, card["id"]) if c.get("period_one")]


def test_an_unrelated_table_its_visuals_read_keeps_its_dashboard_filter(plan):
    """Log has no relationship, but the Log tab groups by Log[Kind]: the slicer filters that visual, so it stays a
    dashboard filter (only a table no data visual of the tab reads is a prompt)."""
    assert [f["pbi_field"] for f in plan["dashboard_filters"] if f["tab"] == "Log"] == ["Log[Kind]"]
    assert not [v for v in plan["presentation_variables"] if v["bound_to"].startswith("Log[")]
