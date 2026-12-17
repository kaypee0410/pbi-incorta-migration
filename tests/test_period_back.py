"""Period back / forward (DATEADD, SAMEPERIODLASTYEAR, PARALLELPERIOD, PREVIOUSxxx, NEXTxxx; library time_shift.yaml,
library/sql/period_back*.sql): the translation, the Incorta formula (ago() with the measure expansion, the DAX BLANK rules
of DIVIDE and + / -), the plain English, the Generic SQL (DATEADD's month-end rule, run in DuckDB) and the Insight SQL,
and the cases that stay a review.

Synthetic model: Sales[DateKey] -> Date[DateKey] and Returns[DateKey] -> Date[DateKey] (active); Budget has no
relationship; Sales[Product] -> Product[Product] (a dimension). Date: one row per day of 2023-2024 (Year, Quarter = yyyyq, Month = yyyymm). Sales: one sale on the 15th of every month,
amount 10 x the month number, none in March 2024 (a month without fact rows); Returns: 1 on the 15th of every month.
"""
from __future__ import annotations

import datetime as dt

import pytest

from pbi_insights.analyze.dax_translate import AGO_PATTERN, ModelIndex, Translator, classify_measure
from pbi_insights.analyze.formulas import _Unsupported
from pbi_insights.targets.incorta.capabilities import gaps as incorta_gaps
from pbi_insights.targets.incorta.formula import IncortaFormula
from pbi_insights.analyze.graph import RelGraph
from pbi_insights.analyze.ir import Bin, Col, Lit, TimeShift, ago_ready, sql_gaps, walk
from pbi_insights.analyze.planner import generic_measure_sql
from pbi_insights.analyze.querygen import Dim, FilterSpec, MeasureSpec, QueryBuilder
from pbi_insights.analyze.sqlrender import shifted_dates_text
from pbi_insights.library import T

D = "'Date'[Date]"
MEASURES = {
    "Total": "SUM(Sales[Amount])",
    "Returned": "SUM(Returns[Qty])",
    "Net": "[Total] - [Returned]",
    "Web": 'CALCULATE([Total], Sales[Channel] = "Web")',
    "PM": f"CALCULATE([Total], DATEADD({D}, -1, MONTH))",
    "NM2": f"CALCULATE([Total], DATEADD({D}, 2, MONTH))",
    "PQ": f"CALCULATE([Total], DATEADD({D}, -1, QUARTER))",
    "PY": f"CALCULATE([Total], SAMEPERIODLASTYEAR({D}))",
    "PP": f"CALCULATE([Total], PARALLELPERIOD({D}, -1, YEAR))",
    "PP next": f"CALCULATE([Total], PARALLELPERIOD({D}, 2, QUARTER))",
    "Prev M": f"CALCULATE([Total], PREVIOUSMONTH({D}))",
    "Next Q": f"CALCULATE([Total], NEXTQUARTER({D}))",
    "Next Y": f"CALCULATE([Total], NEXTYEAR({D}))",
    "PY YTD": f"CALCULATE([Total], DATESYTD(SAMEPERIODLASTYEAR({D})))",
    "PY YTD2": f"TOTALYTD([Total], SAMEPERIODLASTYEAR({D}))",
    "YTD": f"TOTALYTD([Total], {D})",
    "YTD PY": f"CALCULATE([YTD], SAMEPERIODLASTYEAR({D}))",
    "Web PM": f"CALCULATE([Web], DATEADD({D}, -1, MONTH))",
    "Net PM": f"CALCULATE([Net], DATEADD({D}, -1, MONTH))",
    "PM of PM": f"CALCULATE([PM], DATEADD({D}, -1, MONTH))",
    "Growth": "DIVIDE([Total] - [PM], [PM])",
    "Share": "DIVIDE([Total], [Returned], 0)",
    "Gap": "[Total] + SUM(Budget[Amount])",
    "Day": f"CALCULATE([Total], DATEADD({D}, -1, DAY))",
    "Prev Day": f"CALCULATE([Total], PREVIOUSDAY({D}))",
    "Next Day": f"CALCULATE([Total], NEXTDAY({D}))",
    "Mixed": f"CALCULATE([PM], SAMEPERIODLASTYEAR({D}))",
    "Steps": "1",
    "Var n": f"CALCULATE([Total], DATEADD({D}, -[Steps], MONTH))",
    "Pick PM": 'IF(SELECTEDVALUE(Product[Category]) = "x", [PM])',
    "One PM": "IF(HASONEVALUE(Product[Category]), [PM])",
    "Per Weight": "DIVIDE([Total], SUM(Product[Weight]))",
}
COLUMNS = {"Sales": ["DateKey", "Amount", "Channel", "Product"], "Returns": ["DateKey", "Qty"],
           "Date": ["DateKey", "Date", "Year", "Quarter", "Month"], "Budget": ["Amount"],
           "Product": ["Product", "Category", "Weight"]}
RELS = [("Sales", "DateKey", "Date", "DateKey"), ("Returns", "DateKey", "Date", "DateKey"),
        ("Sales", "Product", "Product", "Product")]


def dict_model(measures=None, rels=RELS, inactive=()):
    rows = [{"from_table": c, "from_column": cc, "to_table": p, "to_column": pc} for c, cc, p, pc in rels]
    rows += [{"from_table": c, "from_column": cc, "to_table": p, "to_column": pc, "active": False}
             for c, cc, p, pc in inactive]
    return {"tables": [{"name": t} for t in COLUMNS],
            "columns": [{"table": t, "column": c, "data_type": "Date/time" if c == "Date" else "Text", "dax": None}
                        for t, cs in COLUMNS.items() for c in cs],
            "measures": [{"name": k, "table": "Sales", "dax": v} for k, v in (measures or MEASURES).items()],
            "relationships": rows}


def translator(model=None):
    model = model or dict_model()
    g = RelGraph(model["relationships"])
    return Translator(ModelIndex(model), g), g


def incorta(ir):
    return IncortaFormula().r(ir)


@pytest.fixture(scope="module")
def tr():
    return translator()[0]


def shift(ir) -> TimeShift:
    return next(n for n in walk(ir) if isinstance(n, TimeShift) and n.kind == "ago")


# ---- 1. mapping: one per row ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("name,rollback,part", [
    ("PM", 1, "MONTH"), ("NM2", -2, "MONTH"), ("PQ", 1, "QUARTER"), ("PY", 1, "YEAR"), ("PP", 1, "YEAR"),
    ("PP next", -2, "QUARTER"), ("Prev M", 1, "MONTH"), ("Next Q", -1, "QUARTER"), ("Next Y", -1, "YEAR")])
def test_shift_is_ago_with_the_uppercase_date_part(tr, name, rollback, part):
    t = tr.measure(name)
    assert t.status in ("Translated", "Translated with notes") and not t.reviews
    assert incorta(t.ir) == f'sum(Sales.Amount, ago(Date.Date, {rollback}, "{part}"))'
    n = shift(t.ir)
    assert n.part in ("Month", "Quarter", "Year")                    # the engine keeps its own part names
    assert ago_ready(n) and not sql_gaps(t.ir)
    assert classify_measure(t, False, translator()[1]) == (AGO_PATTERN, "Medium")


@pytest.mark.parametrize("name,which", [("Prev M", "previous"), ("Next Q", "next"), ("PP", None)])
def test_whole_period_functions_keep_the_grouping_note(tr, name, which):
    t = tr.measure(name)
    want = T("time_shift", "note_parallel") if which is None else \
        T("time_shift", "note_whole", function=name.replace("Prev M", "PREVIOUSMONTH").replace("Next Q", "NEXTQUARTER"),
          which=which, part="month" if name == "Prev M" else "quarter")
    assert t.notes == [want]


@pytest.mark.parametrize("name", ["PY YTD", "PY YTD2", "YTD PY"])
def test_a_shift_inside_a_period_to_date(tr, name):
    t = tr.measure(name)
    assert not t.reviews and classify_measure(t, False, translator()[1])[0] == AGO_PATTERN
    assert incorta(t.ir) == 'sum(Sales.Amount, ago(toDate(Date.Date, "YEAR"), 1, "YEAR"))'


@pytest.mark.parametrize("name,fn", [("Day", "DATEADD"), ("Prev Day", "PREVIOUSDAY"), ("Next Day", "NEXTDAY")])
def test_a_day_shift_translates_and_incorta_flags_it(tr, name, fn):
    """The core keeps the day shift (a generic SQL gap, neutral text); Incorta ago() cannot move by day: its gap."""
    t = tr.measure(name)
    n = shift(t.ir)
    assert n.part == "Day" and not ago_ready(n) and t.source_reviews == []
    assert t.status == "Needs review" and t.reviews == sql_gaps(t.ir)
    assert classify_measure(t, False, translator()[1]) == ("Time intelligence (needs review)", "High")
    assert incorta_gaps(t.ir, t.functions) == [T("time_shift", "review_day", function=fn)]
    with pytest.raises(_Unsupported):
        incorta(t.ir)


def test_mixed_parts_translate_and_a_number_that_is_not_a_literal_is_a_review(tr):
    mixed, var = tr.measure("Mixed"), tr.measure("Var n")
    assert mixed.source_reviews == [] and mixed.reviews == sql_gaps(mixed.ir) and not ago_ready(mixed.ir)
    assert incorta_gaps(mixed.ir, mixed.functions) == [T("time_shift", "review_mixed", a="1 month", b="1 year")]
    assert var.reviews == [T("time_shift", "review_number", function="DATEADD")]


@pytest.mark.parametrize("case", ["no relationship", "inactive"])
def test_without_a_date_relationship_it_stays_a_sql_gap(case):
    rels = [r for r in RELS if r[0] != "Sales"]
    model = dict_model({"Total": "SUM(Sales[Amount])", "PM": MEASURES["PM"]}, rels=rels,
                       inactive=[RELS[0]] if case == "inactive" else ())
    tr_, g = translator(model)
    t = tr_.measure("PM")
    assert not ago_ready(shift(t.ir)) and sql_gaps(t.ir)
    assert classify_measure(t, False, g)[0] == "Time intelligence (needs review)"


@pytest.mark.parametrize("name", ["Pick PM", "One PM"])
def test_a_selection_test_on_a_dimension_is_not_mixed_grain(name):
    """IF(SELECTEDVALUE(dim[c]) = "x", [shift]) / IF(HASONEVALUE(dim[c]), [shift]): the test reads the slicer, it is not
    a dimension aggregate next to the fact's (library function group selector)."""
    tr_, g = translator()
    assert classify_measure(tr_.measure(name), False, g) == (AGO_PATTERN, "Medium")


def test_a_fact_and_dimension_aggregate_mix_is_still_mixed_grain():
    tr_, g = translator()
    assert classify_measure(tr_.measure("Per Weight"), False, g) == ("Mixed grain (fact + dimension)", "High")


# ---- 2. measures on measures: expanded, the shift in every aggregate ---------------------------------------------------
def test_measure_on_measure_with_a_filter(tr):
    assert incorta(tr.measure("Web PM").ir) == \
        'sum(if(Sales.Channel = "Web", Sales.Amount, 0), ago(Date.Date, 1, "MONTH"))'


def test_an_inner_measure_with_two_aggregates_shifts_both(tr):
    f = incorta(tr.measure("Net PM").ir)
    assert f.count('ago(Date.Date, 1, "MONTH")') == 4                 # each side twice (the blank-as-0 test and value)
    assert 'sum(Sales.Amount, ago(Date.Date, 1, "MONTH"))' in f and 'sum(Returns.Qty, ago(Date.Date, 1, "MONTH"))' in f


def test_ago_of_ago_adds_up(tr):
    t = tr.measure("PM of PM")
    assert not t.reviews and incorta(t.ir) == 'sum(Sales.Amount, ago(Date.Date, 2, "MONTH"))'


# ---- 3. DAX BLANK rules in the Incorta writer --------------------------------------------------------------------------
def test_divide_without_and_with_an_alternate(tr):
    assert incorta(tr.measure("Share").ir) == \
        "if(or(isNull(sum(Returns.Qty)), sum(Returns.Qty) = 0), 0, sum(Sales.Amount) / sum(Returns.Qty))"
    g = incorta(tr.measure("Growth").ir)
    pm = 'sum(Sales.Amount, ago(Date.Date, 1, "MONTH"))'
    assert g.startswith(f"if(or(isNull({pm}), {pm} = 0), null, ")


def test_plus_and_minus_between_measures_read_blank_as_zero(tr):
    assert incorta(tr.measure("Gap").ir) == \
        "(if(isNull(sum(Sales.Amount)), 0, sum(Sales.Amount)) + if(isNull(sum(Budget.Amount)), 0, sum(Budget.Amount)))"
    assert incorta(tr.measure("Net").ir) == \
        "(if(isNull(sum(Sales.Amount)), 0, sum(Sales.Amount)) - if(isNull(sum(Returns.Qty)), 0, sum(Returns.Qty)))"


# ---- 4. plain English ----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("name,text", [
    ("PM", "Add up Sales[Amount] for the same dates 1 month back"),
    ("NM2", "Add up Sales[Amount] for the same dates 2 months forward"),
    ("Prev M", "Add up Sales[Amount] for the whole previous month"),
    ("Next Q", "Add up Sales[Amount] for the whole next quarter"),
    ("Web PM", "Add up Sales[Amount] where Sales[Channel] = 'Web' for the same dates 1 month back"),
    ("PY YTD", "Add up Sales[Amount] from the start of the year (1 January) to the latest Date[Date] in view for the "
               "same dates 1 year back")])
def test_plain_english(tr, name, text):
    assert tr.measure(name).explanation == text


def test_divide_wraps_an_operand_that_is_an_expression(tr):
    pm = "(Add up Sales[Amount] for the same dates 1 month back)"
    assert tr.measure("Growth").explanation == f"([Total] - {pm}) ÷ {pm} (blank when divided by zero)"
    assert tr.measure("Share").explanation == "[Total] ÷ [Returned] (0 when divided by zero)"


# ---- 5. SQL: DATEADD's month-end rule, the Generic SQL and the Insight SQL in DuckDB -------------------------------------
DAYS = [dt.date(2023, 1, 1) + dt.timedelta(days=i) for i in range(731)]
SALES = [(int(d.strftime("%Y%m%d")), 10.0 * d.month) for d in DAYS
         if d.day == 15 and not (d.year == 2024 and d.month == 3)]


@pytest.fixture(scope="module")
def duck():
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect()
    con.execute("CREATE TABLE vw_date (DateKey INT, Date DATE, Year INT, Quarter INT, Month INT)")
    con.executemany("INSERT INTO vw_date VALUES (?, ?, ?, ?, ?)",
                    [(int(d.strftime("%Y%m%d")), d, d.year, d.year * 10 + (d.month + 2) // 3, d.year * 100 + d.month)
                     for d in DAYS])
    con.execute("CREATE TABLE vw_sales (DateKey INT, Amount DOUBLE, Channel VARCHAR, Product VARCHAR)")
    con.executemany("INSERT INTO vw_sales VALUES (?, ?, ?, ?)", [(k, a, "Web", "A" if a > 60 else "B") for k, a in SALES])
    con.execute("CREATE TABLE vw_returns (DateKey INT, Qty DOUBLE)")
    con.executemany("INSERT INTO vw_returns VALUES (?, 1)", [(k,) for k, _ in SALES])
    return con


def amount(lo: dt.date, hi: dt.date) -> float:
    return sum(10.0 * d.month for d in DAYS if lo <= d <= hi and d.day == 15 and not (d.year == 2024 and d.month == 3))


def moved(duck, where: str, months: int) -> list:
    """The dates the shifted ranges cover, for the dates in view `where`."""
    view = lambda t: f"vw_{t.lower()}"                                      # noqa: E731
    dates = shifted_dates_text(Col("Date", "Date"), view, months, where)
    import sqlglot
    sql = sqlglot.transpile(f"SELECT DISTINCT d.Date FROM vw_date AS d JOIN ({dates}) AS s "
                            f"ON d.Date BETWEEN s.shift_from AND s.shift_to ORDER BY 1", read="spark", write="duckdb")[0]
    return [r[0] for r in duck.execute(sql).fetchall()]


def days(lo: dt.date, hi: dt.date) -> list:
    return [lo + dt.timedelta(days=i) for i in range((hi - lo).days + 1)]


@pytest.mark.parametrize("where,months,want", [
    ("`Date`.Month = 202403", -1, days(dt.date(2024, 2, 1), dt.date(2024, 2, 29))),        # all March -> all February
    ("`Date`.`Date` = DATE '2024-03-31'", -1, [dt.date(2024, 2, 29)]),                     # 31 Mar -> 29 Feb (leap year)
    ("`Date`.`Date` = DATE '2023-03-31'", -1, [dt.date(2023, 2, 28)]),
    ("`Date`.`Date` = DATE '2023-02-28'", -1, days(dt.date(2023, 1, 28), dt.date(2023, 1, 31))),  # month end: to 31 Jan
    ("`Date`.`Date` = DATE '2024-02-29'", -1, days(dt.date(2024, 1, 29), dt.date(2024, 1, 31))),
    ("`Date`.`Date` = DATE '2024-02-28'", -1, [dt.date(2024, 1, 28)]),                     # not a month end in 2024
    ("`Date`.`Date` = DATE '2024-02-29'", -12, [dt.date(2023, 2, 28)]),                    # a year back from 29 Feb
    ("`Date`.Month = 202311", 1, days(dt.date(2023, 12, 1), dt.date(2023, 12, 31)))])     # forward: Nov -> Dec
def test_month_end_rule(duck, where, months, want):
    assert moved(duck, where, months) == want


def test_generic_sql_runs(tr, duck):
    pm = generic_measure_sql(tr.measure("PM").ir, "duckdb")
    assert "LEFT JOIN vw_date" in pm and "shift_from" in pm
    assert duck.execute(f"SELECT {pm}").fetchone()[0] == pytest.approx(amount(dt.date(2022, 12, 1), dt.date(2024, 11, 30)))
    nm = generic_measure_sql(tr.measure("NM2").ir, "duckdb")
    assert duck.execute(f"SELECT {nm}").fetchone()[0] == pytest.approx(amount(dt.date(2023, 3, 1), dt.date(2024, 12, 31)))
    ytd = generic_measure_sql(tr.measure("PY YTD").ir, "duckdb")                  # the 2023 year to date
    assert duck.execute(f"SELECT {ytd}").fetchone()[0] == pytest.approx(amount(dt.date(2023, 1, 1), dt.date(2023, 12, 31)))


def builder():
    return QueryBuilder(RelGraph(dict_model()["relationships"]), "duckdb", date_columns={("Date", "Date")})


def test_insight_sql_by_month_joins_the_month_moved_by_the_shift(tr, duck):
    names = ("Total", "PM", "NM2", "Prev M", "PM of PM")
    plan = builder().build([Dim("Date", "Month", "Month")], [MeasureSpec(n, f"m{i}", tr.measure(n).ir)
                                                            for i, n in enumerate(names)], [], [])
    assert plan.form == "period-back" and not plan.reviews, plan.reviews
    assert "LAG" not in plan.sql.upper()
    got = {r[0]: [None if v is None else float(v) for v in r[1:]] for r in duck.execute(plan.sql).fetchall()}
    assert len(got) == 24                                                # every month, March 2024 too

    def month(y, m):
        y, m = y + (m - 1) // 12, (m - 1) % 12 + 1
        if not (2023 <= y <= 2024):
            return None
        return amount(dt.date(y, m, 1), dt.date(y, m, 28)) or None
    for key, row in got.items():
        y, m = divmod(key, 100)
        assert row == [month(y, m), month(y, m - 1), month(y, m + 2), month(y, m - 1), month(y, m - 2)], key
    assert got[202403][0] is None and got[202404][1] is None              # the gap month and the month after it


def test_insight_sql_by_quarter_with_a_year_filter(tr, duck):
    year = FilterSpec("Date", "Year", Bin("=", Col("Date", "Year"), Lit(2024)), "Date[Year] = 2024")
    plan = builder().build([Dim("Date", "Quarter", "Quarter")], [MeasureSpec("PQ", "pq", tr.measure("PQ").ir)], [year], [])
    assert plan.form == "period-back" and not plan.reviews, plan.reviews
    got = dict(duck.execute(plan.sql).fetchall())
    assert set(got) == {20241, 20242, 20243, 20244}                          # the filter keeps the rows to 2024
    assert got[20241] == pytest.approx(amount(dt.date(2023, 10, 1), dt.date(2023, 12, 31)))   # Q1 2024 reads Q4 2023


def test_insight_sql_without_date_grouping_moves_the_dates_in_view(tr, duck):
    plan = builder().build([Dim("Sales", "Product", "Product")], [MeasureSpec("PM", "pm", tr.measure("PM").ir),
                                                                  MeasureSpec("Total", "t", tr.measure("Total").ir)], [], [])
    assert not plan.reviews, plan.reviews
    got = {r[0]: float(r[1]) for r in duck.execute(plan.sql).fetchall()}
    want = {p: sum(a for k, a in SALES if ("A" if a > 60 else "B") == p and k <= 20241130) for p in ("A", "B")}
    assert got == pytest.approx(want)


def test_insight_sql_reviews(tr):
    year = FilterSpec("Date", "Year", Bin("=", Col("Date", "Year"), Lit(2024)), "Date[Year] = 2024")
    plan = builder().build([], [MeasureSpec("PM", "pm", tr.measure("PM").ir)], [year], [])
    assert T("time_shift", "sql_filter", filter="Date[Year] = 2024") in plan.reviews
    by_year = builder().build([Dim("Date", "Year", "Year")], [MeasureSpec("PM", "pm", tr.measure("PM").ir)], [], [])
    assert any(r.startswith("period back in a visual grouped by Date[Year]") for r in by_year.reviews)


def test_a_forward_shift_without_a_date_grouping_is_a_manual_check(tmp_path, monkeypatch):
    """The prior-period MV copies move back only: a card / a table by a non-date column showing a forward shift
    (DATEADD +n, NEXTxxx) gets the time_shift Manual Check, never a silent number."""
    import json
    import zipfile

    import test_prior_period as tp
    from pbi_insights.incorta.plan import build_plan
    from pbi_insights.pipeline import Options, analyze
    monkeypatch.setitem(tp.MEASURES, "Sales NM", "CALCULATE([Total], DATEADD('Date'[Date], 1, MONTH))")
    monkeypatch.setitem(tp.MEASURES, "Sales NQ", "CALCULATE([Total], NEXTQUARTER('Date'[Date]))")
    lay = tp.layout()
    sec = lay["sections"][0]
    sec["visualContainers"] += [tp._visual(6, "card", [("Sales", "Sales NM", "Measure")], 1550),
                                tp._visual(7, "tableEx", [("Sales", "Region", "Column"), ("Sales", "Sales NQ", "Measure")],
                                           1860)]
    path = tmp_path / "fwd.pbit"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("DataModelSchema", json.dumps(tp.tmsl()).encode("utf-16-le"))
        z.writestr("Report/Layout", json.dumps(lay).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    plan = build_plan(analyze(path, Options()), report_name="PM Demo", check_data=False)
    fwd = {i["id"] for i in plan["insights"] if {"Sales NM", "Sales NQ"} & set(i["measures"].split(", ")) or
           any(m in i["measures"] for m in ("Sales NM", "Sales NQ"))}
    assert len(fwd) == 2
    (check,) = [c for c in plan["manual_checks"] if c["rule"] == "time_shift"]
    assert fwd <= set(check["object"].removeprefix("Insights ").split(", "))
    assert not any("_PM" in f["formula"] for i in plan["insights"] if i["id"] in fwd for f in i["formulas"])


def test_a_filter_on_a_table_the_date_table_joins_to_runs_and_stays_a_review(tr, duck):
    """Date[Month] -> Period[Month] (a snowflaked parent of the date table): a visual grouped and filtered on Period
    with a period-back measure. The moved dates are read from the date table alone, so only its own filters select
    them; the Period filter and grouping stay reviews (the SQL runs, the rows still get the filter)."""
    duck.execute("CREATE OR REPLACE TABLE vw_period AS SELECT DISTINCT Month, CAST(Month AS VARCHAR) AS Label FROM vw_date")
    rels = dict_model()["relationships"] + [{"from_table": "Date", "from_column": "Month", "to_table": "Period",
                                             "to_column": "Month"}]
    qb = QueryBuilder(RelGraph(rels), "duckdb", date_columns={("Date", "Date")})
    flt = FilterSpec("Period", "Label", Bin("<>", Col("Period", "Label"), Lit("202403")), "Period[Label] <> '202403'")
    plan = qb.build([Dim("Period", "Label", "Label")], [MeasureSpec("PM", "pm", tr.measure("PM").ir)], [flt], [])
    assert T("time_shift", "sql_filter", filter="Period[Label] <> '202403'") in plan.reviews
    assert any(r.startswith("period back in a visual grouped by Period[Label]") for r in plan.reviews)
    assert "Period" not in plan.sql.split("shift_from", 1)[1].split(") AS shifted", 1)[0]     # not in the moved dates
    rows = duck.execute(plan.sql).fetchall()
    assert rows and "202403" not in {r[0] for r in rows}
