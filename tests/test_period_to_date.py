"""Period to date (TOTALYTD / TOTALQTD / TOTALMTD, CALCULATE with DATESYTD / DATESQTD / DATESMTD; library
time_shift.yaml period_to_date, library/sql/period_*.sql): the translation, the Incorta formula, the plain English,
"Joins used", the Generic SQL and the Insight SQL (run in DuckDB), and the cases that stay a review.

Synthetic model: Sales[DateKey] -> Date[DateKey] and Sales[ProductKey] -> Product[ProductKey] (active); Budget has no
relationship. Date: one row per day of 2023-2024 (Year, Month = yyyymm). Sales: one sale on the 15th of every month,
amount 10 x the month number, none in March 2024 (a month without fact rows).
"""
from __future__ import annotations

import datetime as dt
import json
import re
import zipfile

import pytest

from pbi_insights.analyze.dax_translate import PTD_PATTERN, ModelIndex, Translator, classify_measure
from pbi_insights.targets.incorta.formula import IncortaFormula
from pbi_insights.analyze.graph import RelGraph
from pbi_insights.analyze.ir import Bin, Col, Lit, TimeShift, ptd_ready, sql_gaps, walk
from pbi_insights.analyze.planner import generic_measure_sql
from pbi_insights.analyze.querygen import Dim, FilterSpec, MeasureSpec, QueryBuilder
from pbi_insights.library import T

D = "'Date'[Date]"
MEASURES = {
    "Total": "SUM(Sales[Amount])",
    "YTD": f"TOTALYTD([Total], {D})",
    "QTD": f"TOTALQTD(SUM(Sales[Amount]), {D})",
    "MTD": f"CALCULATE([Total], DATESMTD({D}))",
    "FYTD": f'TOTALYTD([Total], {D}, "6/30")',
    "Cal YTD": f'CALCULATE([Total], DATESYTD({D}, "12/31"))',
    "Avg YTD": f"TOTALYTD(AVERAGE(Sales[Amount]), {D})",
    "Count YTD": f"TOTALYTD(COUNT(Sales[Qty]), {D})",
    "Web YTD": f'TOTALYTD([Total], {D}, Sales[Channel] = "Web")',
    "YTD x2": "[YTD] * 2",
    "YTD Share": "DIVIDE([YTD], [Total])",
    "Cat YTD": 'CALCULATE([YTD], Product[Category] = "A")',
    "Budget Share": "DIVIDE(SUM(Sales[Amount]), SUM(Budget[Amount]))",
    "Bad End": f'TOTALYTD([Total], {D}, Sales[Channel] = "Web", Sales[Channel])',
    "Odd End": f'TOTALYTD([Total], {D}, "June")',
}
COLUMNS = {"Sales": ["DateKey", "ProductKey", "Amount", "Qty", "Channel", "Day"],
           "Date": ["DateKey", "Date", "Year", "Month"], "Product": ["ProductKey", "Category"], "Budget": ["Amount"],
           "Unit": ["Name"], "Currency": ["Code"], "Scenario": ["Name"]}      # no relationship: filters do not reach Sales
RELS = [("Sales", "DateKey", "Date", "DateKey"), ("Sales", "ProductKey", "Product", "ProductKey")]


def dict_model(measures=None, rels=RELS, inactive=()):
    rows = [{"from_table": c, "from_column": cc, "to_table": p, "to_column": pc} for c, cc, p, pc in rels]
    rows += [{"from_table": c, "from_column": cc, "to_table": p, "to_column": pc, "active": False}
             for c, cc, p, pc in inactive]
    return {"tables": [{"name": t} for t in COLUMNS],
            "columns": [{"table": t, "column": c, "data_type": "Date/time" if c in ("Date", "Day") else "Text",
                         "dax": None} for t, cs in COLUMNS.items() for c in cs],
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


# ---- translation: datePart, aggregate, filter, outer logic, status, plain English -----------------------------------
@pytest.mark.parametrize("name,part", [("YTD", "YEAR"), ("QTD", "QUARTER"), ("MTD", "MONTH"), ("FYTD", "FISCAL YEAR"),
                                       ("Cal YTD", "YEAR")])
def test_date_part_from_the_dax(tr, name, part):
    t = tr.measure(name)
    assert not t.reviews and t.status.startswith("Translated"), t.reviews
    assert incorta(t.ir) == f'sum(Sales.Amount, toDate(Date.Date, "{part}"))'
    assert classify_measure(t, False, translator()[1]) == (PTD_PATTERN, "Medium")
    assert not sql_gaps(t.ir)


def test_year_end_is_stored_on_the_shift(tr):
    fy = next(n for n in walk(tr.measure("FYTD").ir) if isinstance(n, TimeShift))
    assert fy.year_end == "6/30" and fy.part == "Year" and ptd_ready(fy)
    cal = next(n for n in walk(tr.measure("Cal YTD").ir) if isinstance(n, TimeShift))
    assert cal.year_end is None                        # 12/31 is the calendar year


@pytest.mark.parametrize("name,agg", [("Avg YTD", "average(Sales.Amount"), ("Count YTD", "count(Sales.Qty")])
def test_the_aggregate_inside_the_call(tr, name, agg):
    assert incorta(tr.measure(name).ir) == f'{agg}, toDate(Date.Date, "YEAR"))'


def test_filter_argument_goes_inside_the_aggregate(tr):
    t = tr.measure("Web YTD")
    assert t.status.startswith("Translated")
    assert incorta(t.ir) == 'sum(if(Sales.Channel = "Web", Sales.Amount, 0), toDate(Date.Date, "YEAR"))'


def test_outer_logic_is_copied_without_a_constant(tr):
    assert incorta(tr.measure("YTD x2").ir) == '(sum(Sales.Amount, toDate(Date.Date, "YEAR")) * 2)'
    share = incorta(tr.measure("YTD Share").ir)
    assert 'sum(Sales.Amount, toDate(Date.Date, "YEAR"))' in share and "sum(Sales.Amount)" in share
    for name in ("YTD x2", "YTD Share"):
        assert tr.measure(name).status.startswith("Translated")


def test_plain_english(tr):
    assert tr.measure("YTD").explanation == \
        "Add up Sales[Amount] from the start of the year (1 January) to the latest Date[Date] in view"
    assert tr.measure("MTD").explanation == \
        "Add up Sales[Amount] from the start of the month to the latest Date[Date] in view"
    assert tr.measure("QTD").explanation.startswith("Add up Sales[Amount] from the start of the quarter")
    assert "fiscal year (from the day after 6/30)" in tr.measure("FYTD").explanation
    assert tr.measure("Avg YTD").explanation.startswith("Average Sales[Amount]")
    assert tr.measure("Count YTD").explanation.startswith("Count Sales[Qty]")
    assert "where Sales[Channel] = 'Web' from the start of the year" in tr.measure("Web YTD").explanation
    x2 = tr.measure("YTD x2").explanation
    assert x2.startswith("(Add up Sales[Amount] from the start of the year") and x2.endswith(" x 2")


@pytest.mark.parametrize("name,why", [("Bad End", "not a literal string"), ("Odd End", "not a month/day")])
def test_a_year_end_that_cannot_be_read_stays_a_review(tr, name, why):
    t = tr.measure(name)
    assert any(why in r for r in t.reviews), t.reviews
    assert not any(ptd_ready(n) for n in walk(t.ir))


# ---- robustness: the date relationship ------------------------------------------------------------------------------
@pytest.mark.parametrize("case", ["no relationship", "inactive relationship", "date column on the fact"])
def test_without_a_date_relationship_it_stays_a_review(case):
    rels = [r for r in RELS if r[2] != "Date"] if case != "date column on the fact" else RELS
    inactive = [RELS[0]] if case == "inactive relationship" else []
    dax = "TOTALYTD([Total], Sales[Day])" if case == "date column on the fact" else MEASURES["YTD"]
    tr, _ = translator(dict_model({"Total": MEASURES["Total"], "M": dax}, rels, inactive))
    t = tr.measure("M")
    assert not any(ptd_ready(n) for n in walk(t.ir))
    assert sql_gaps(t.ir) and classify_measure(t, False, translator()[1])[0] != PTD_PATTERN


# ---- Joins used ---------------------------------------------------------------------------------------------------
def joins_used(name):
    from pbi_insights.analyze.planner import Planner
    model = dict_model()
    p = Planner({"pages": [], "visuals": []}, model)
    return {r["name"]: r["joins_used"] for r in p.measure_rows({})}[name]


def test_joins_used():
    assert joins_used("Total") == "-"
    assert joins_used("YTD") == "Sales.DateKey = Date.DateKey (many-to-one)"
    assert joins_used("YTD x2") == "Sales.DateKey = Date.DateKey (many-to-one)"        # through [YTD]
    assert joins_used("Cat YTD") == "Sales.DateKey = Date.DateKey (many-to-one)\n" \
                                    "Sales.ProductKey = Product.ProductKey (many-to-one)"
    assert joins_used("Budget Share").split("\n") == ["Sales: no active relationship to Budget",
                                                      "Budget: no active relationship to Sales"]


def test_join_lines_name_an_inactive_relationship():
    g = RelGraph(dict_model(rels=[RELS[1]], inactive=[RELS[0]])["relationships"])
    lines = g.join_lines(["Sales", "Date"], list(COLUMNS))
    assert lines and all("no active relationship" in x for x in lines)
    assert any("inactive: Sales.DateKey = Date.DateKey" in x for x in lines)


# ---- Generic SQL and Insight SQL, run in DuckDB ---------------------------------------------------------------------
DAYS = [dt.date(2023, 1, 1) + dt.timedelta(days=i) for i in range(731)]
SALES = [(int(d.strftime("%Y%m%d")), 10.0 * d.month) for d in DAYS
         if d.day == 15 and not (d.year == 2024 and d.month == 3)]


@pytest.fixture(scope="module")
def duck():
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect()
    con.execute("CREATE TABLE vw_date (DateKey INT, Date DATE, Year INT, Month INT)")
    con.executemany("INSERT INTO vw_date VALUES (?, ?, ?, ?)",
                    [(int(d.strftime("%Y%m%d")), d, d.year, d.year * 100 + d.month) for d in DAYS])
    con.execute("CREATE TABLE vw_sales (DateKey INT, Amount DOUBLE)")
    con.executemany("INSERT INTO vw_sales VALUES (?, ?)", SALES)
    return con


def amount(lo: dt.date, hi: dt.date) -> float:
    """Hand-computed: the sales between two dates."""
    return sum(10.0 * d.month for d in DAYS if lo <= d <= hi and d.day == 15 and not (d.year == 2024 and d.month == 3))


@pytest.mark.parametrize("name,start", [("YTD", dt.date(2024, 1, 1)), ("QTD", dt.date(2024, 10, 1)),
                                        ("MTD", dt.date(2024, 12, 1)), ("FYTD", dt.date(2024, 7, 1))])
def test_generic_sql_runs(tr, duck, name, start):
    sql = generic_measure_sql(tr.measure(name).ir, "duckdb")
    assert "LEFT JOIN vw_date" in sql and "MAX(" in sql
    got = duck.execute(f"SELECT {sql}").fetchone()[0]
    assert got == pytest.approx(amount(start, dt.date(2024, 12, 31)))      # anchor: the date table's last date


def test_insight_sql_by_month_is_a_running_total_per_period(tr, duck):
    names = ("Total", "YTD", "QTD", "MTD", "FYTD", "Avg YTD")
    qb = QueryBuilder(RelGraph(dict_model()["relationships"]), "duckdb", date_columns={("Date", "Date")})
    plan = qb.build([Dim("Date", "Month", "Month")], [MeasureSpec(n, f"m{i}", tr.measure(n).ir)
                                                      for i, n in enumerate(names)], [], [])
    assert plan.form == "period-to-date" and not plan.reviews, plan.reviews
    got = {r[0]: r[1:] for r in duck.execute(plan.sql).fetchall()}
    assert len(got) == 24                                             # every month, March 2024 too
    for month, row in got.items():
        y, m = divmod(month, 100)
        end = (dt.date(y + m // 12, m % 12 + 1, 1) - dt.timedelta(days=1))
        fy = dt.date(y if m > 6 else y - 1, 7, 1)
        want = (amount(dt.date(y, m, 1), end) or None, amount(dt.date(y, 1, 1), end),
                amount(dt.date(y, 3 * ((m - 1) // 3) + 1, 1), end), amount(dt.date(y, m, 1), end) or None,
                amount(fy, end))
        assert [None if v is None else float(v) for v in row[:5]] == \
            [None if v is None else pytest.approx(v) for v in want], month
        rows_ytd = [10.0 * k for k in range(1, m + 1) if not (y == 2024 and k == 3)]
        assert float(row[5]) == pytest.approx(sum(rows_ytd) / len(rows_ytd))
    assert got[202403][0] is None and float(got[202403][1]) == 30.0          # no sale in March: YTD still shows


def test_insight_sql_without_date_grouping_reads_the_window(tr, duck):
    qb = QueryBuilder(RelGraph(dict_model()["relationships"]), "duckdb", date_columns={("Date", "Date")})
    year = FilterSpec("Date", "Year", Bin("=", Col("Date", "Year"), Lit(2023)), "Date[Year] = 2023")
    plan = qb.build([], [MeasureSpec("YTD", "ytd", tr.measure("YTD").ir), MeasureSpec("MTD", "mtd", tr.measure("MTD").ir)],
                    [year], [])
    assert not plan.reviews, plan.reviews
    assert duck.execute(plan.sql).fetchone() == pytest.approx((amount(dt.date(2023, 1, 1), dt.date(2023, 12, 31)), 120.0))


def test_insight_sql_by_a_grain_coarser_than_the_period_is_a_review(tr):
    qb = QueryBuilder(RelGraph(dict_model()["relationships"]), "duckdb", date_columns={("Date", "Date")})
    plan = qb.build([Dim("Date", "Year", "Year")], [MeasureSpec("MTD", "mtd", tr.measure("MTD").ir)], [], [])
    assert plan.reviews


# ---- Incorta Workbook: the formula reads the date table's column, schema-qualified; Joins used ---------------------
def _card(i, shown, y=0):
    sel = [{"Measure": {"Expression": {"SourceRef": {"Source": "s"}}, "Property": n}, "Name": f"Sales.{n}"} for n in shown]
    cfg = {"name": f"v{i}", "layouts": [{"position": {"x": 0, "y": y, "width": 300, "height": 200}}],
           "singleVisual": {"visualType": "multiRowCard" if len(shown) > 1 else "card",
                            "projections": {"Values": [{"queryRef": f"Sales.{n}"} for n in shown]},
                            "prototypeQuery": {"Version": 2, "From": [{"Name": "s", "Entity": "Sales", "Type": 0}],
                                               "Select": sel}}}
    return {"x": 0, "y": y, "z": i, "width": 300, "height": 200, "config": json.dumps(cfg), "filters": "[]"}


def _page_filter(i, table, column, value="x"):
    col = {"Column": {"Expression": {"SourceRef": {"Source": "t"}}, "Property": column}}
    return {"name": f"f{i}", "type": "Categorical",
            "expression": {"Column": {"Expression": {"SourceRef": {"Entity": table}}, "Property": column}},
            "filter": {"Version": 2, "From": [{"Name": "t", "Entity": table, "Type": 0}],
                       "Where": [{"Condition": {"In": {"Expressions": [col],
                                                       "Values": [[{"Literal": {"Value": f"'{value}'"}}]]}}}]}}


OFF = [("Unit", "Name"), ("Currency", "Code"), ("Scenario", "Name"), ("Budget", "Amount")]   # filters reaching no fact
PAGES = [("Main", [("YTD", "FYTD", "Cat YTD")], 0),
         ("Three Notes", [("YTD",), ("Total",)], 3),       # the visual's own notes fill the cap (plan.py notes[:3])
         ("One Note", [("YTD",), ("Total",)], 1)]          # room for the period-to-date note


def _pbit(path, pages=PAGES):
    def col(t, c):
        typ = "dateTime" if c in ("Date", "Day") else "double" if c in ("Amount", "Qty") else \
            "int64" if c.endswith("Key") or c in ("Year", "Month") else "string"
        return {"name": c, "dataType": typ, "sourceColumn": c}
    m = ["let", '    Source = Sql.Database("srv", "db", [Query="select 1"])', "in", "    Source"]
    tables = [{"name": t, "columns": [col(t, c) for c in cs],
               "partitions": [{"name": "p", "source": {"type": "m", "expression": m}}],
               "measures": [{"name": k, "expression": v} for k, v in MEASURES.items() if t == "Sales"]}
              for t, cs in COLUMNS.items()]
    rels = [{"name": f"r{i}", "fromTable": c, "fromColumn": cc, "toTable": p, "toColumn": pc}
            for i, (c, cc, p, pc) in enumerate(RELS)]
    lay = {"sections": [{"name": f"s{p}", "displayName": name, "ordinal": p, "width": 1280, "height": 720,
                         "filters": json.dumps([_page_filter(i, *OFF[i]) for i in range(k)]), "config": "{}",
                         "visualContainers": [_card(i + 1, shown, 220 * i) for i, shown in enumerate(cards)]}
                        for p, (name, cards, k) in enumerate(pages)],
           "config": "{}", "filters": "[]"}
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("DataModelSchema", json.dumps({"model": {"tables": tables, "relationships": rels}}).encode("utf-16-le"))
        z.writestr("Report/Layout", json.dumps(lay).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    return path


@pytest.fixture(scope="module")
def plan(tmp_path_factory):
    from pbi_insights.incorta.plan import build_plan
    from pbi_insights.pipeline import Options, analyze
    data = analyze(_pbit(tmp_path_factory.mktemp("ptd") / "Ptd.pbit"), Options())
    return data, build_plan(data, report_name="Ptd Demo")


def test_incorta_formula_and_joins_used(plan):
    data, p = plan
    rows = {m["measure"]: m for m in p["measures"]}
    assert re.fullmatch(r'sum\(PTD_DEMO\.Sales(_MV)?\.Amount, toDate\(PTD_DEMO\.Date(_MV)?\.Date, "YEAR"\)\)',
                        rows["YTD"]["formula"]), rows["YTD"]["formula"]
    assert rows["YTD"]["joins_used"] == "Sales.DateKey = Date.DateKey (many-to-one)"
    assert rows["Total"]["joins_used"] == "-"
    assert rows["Cat YTD"]["joins_used"].count("\n") == 1
    fy = rows["FYTD"]
    assert re.search(r'toDate\(PTD_DEMO\.Date(_MV)?\.Date, "FISCAL YEAR"\)', fy["formula"]), fy["formula"]
    assert any("7/1" in c for c in fy["checks"]) or any("7/1" in str(c) for c in p.get("checks", []))
    meas = {m["name"]: m for m in data["measures"]}
    assert meas["YTD"]["pattern"] == PTD_PATTERN
    assert not any("time-intelligence" in n for n in meas["YTD"].get("notes", []))


# ---- notes: the period-to-date note never takes the place of a visual's own note ----------------------------------
PTD_NOTE = T("period_to_date", "sql_note", date="Date[Date]")


def _off_filters(k):
    return [FilterSpec(t, c, Bin("=", Col(t, c), Lit("x")), f"{t}[{c}] = 'x'") for t, c in OFF[:k]]


@pytest.mark.parametrize("k", range(5))
def test_no_note_is_dropped_to_make_room_for_the_period_to_date_note(tr, k):
    """The visual's own notes (k filters that reach no fact) come first, unchanged and in the same order as without
    the period to date; its note comes after them."""
    qb = QueryBuilder(RelGraph(dict_model()["relationships"]), "duckdb", date_columns={("Date", "Date")})
    total = lambda: MeasureSpec("Total", "total", tr.measure("Total").ir)            # noqa: E731
    own = qb.build([], [total()], _off_filters(k), []).notes
    both = qb.build([], [total(), MeasureSpec("YTD", "ytd", tr.measure("YTD").ir)], _off_filters(k), []).notes
    assert len(own) == k and all("does not reach Sales" in n for n in own)
    assert both[:k] == own and both[k:] == [PTD_NOTE]


def _insight_notes(plan_data, page):
    """{measure names shown: (the visual's own Insight SQL notes, the Incorta insight's notes)} of a page."""
    data, p = plan_data
    plans = {v["id"]: v for v in data["plans"] if v["page"] == page and v["approach"] != "Static"}
    ins = {i["id"]: i for i in p["insights"]}
    return {tuple(m.name for m in v["measures"]): ([n for n in v["notes"] if n != PTD_NOTE], v["notes"],
                                                      ins[v["id"]]["notes"]) for v in plans.values()}


def test_a_visual_with_three_notes_keeps_them_all(plan):
    """The cap (incorta/plan.py: the first three Insight SQL notes) is filled by the visual's own notes, in the order
    of the same visual without a period to date: the period-to-date note has no room."""
    got = _insight_notes(plan, "Three Notes")
    own, notes, insight = got[("YTD",)]
    assert own == got[("Total",)][0] and len(own) == 3
    assert notes == own + [PTD_NOTE]
    assert [n for n in insight if n in own] == own and PTD_NOTE not in insight


def test_the_period_to_date_note_takes_free_room_only(plan):
    got = _insight_notes(plan, "One Note")
    own, notes, insight = got[("YTD",)]
    assert own == got[("Total",)][0] and len(own) == 1
    assert [n for n in insight if n in own + [PTD_NOTE]] == own + [PTD_NOTE]
