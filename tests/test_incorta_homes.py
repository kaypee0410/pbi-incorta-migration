"""Incorta homes (pbi_insights.analyze.incorta_homes): one small test per rule, on a model built here as a dict.

Model: Sales -> Product -> PGroup, Sales -> Calendar, Budget -> Product, Tags <-> Segment (many-to-many),
Contract (no relationship), CalcT (DAX calculated table), Param (field parameter).
"""
from __future__ import annotations

import pytest

from pbi_insights.analyze.graph import RelGraph
from pbi_insights.analyze.incorta_homes import (HOME_ORDER, RULES, HomeEngine, IncortaSettings, level_based_check,
                                                later)
from pbi_insights.extract.model import from_tmsl

TABLES = {
    "Sales": [("ProductID", "int64"), ("DateKey", "int64"), ("ShipKey", "int64"), ("Amount", "double"),
              ("Qty", "double"),
              ("Price", "double")],
    "Product": [("ProductID", "int64"), ("Category", "string"), ("GroupID", "int64"), ("Path", "string")],
    "PGroup": [("GroupID", "int64"), ("Name", "string")],
    "Calendar": [("DateKey", "int64"), ("Date", "dateTime")],
    "Budget": [("ProductID", "int64"), ("Target", "double")],
    "Tags": [("SegmentID", "int64"), ("Tag", "string")],
    "Segment": [("SegmentID", "int64"), ("Name", "string")],
    "Contract": [("ID", "int64"), ("Start", "dateTime"), ("End", "dateTime"), ("Value", "double")],
}
CALC_COLUMNS = {
    ("Sales", "Line"): "Sales[Qty] * Sales[Price]",
    ("Sales", "Product Total"): "CALCULATE(SUM(Sales[Amount]), ALLEXCEPT(Sales, Sales[ProductID]))",
    ("Sales", "Group Name"): "LOOKUPVALUE(PGroup[Name], PGroup[GroupID], RELATED(Product[GroupID]))",
}


def tmsl(measures: dict, extra_tables=()) -> dict:
    tables = []
    for name, cols in TABLES.items():
        columns = [{"name": c, "dataType": t, "sourceColumn": c} for c, t in cols]
        columns += [{"name": c, "type": "calculated", "dataType": "double", "expression": dax}
                    for (t, c), dax in CALC_COLUMNS.items() if t == name]
        tables.append({"name": name, "columns": columns,
                       "measures": [{"name": k, "expression": v} for k, v in measures.items()] if name == "Sales" else []})
    tables += [
        {"name": "CalcT", "columns": [{"name": "ProductID", "dataType": "int64"}],
         "partitions": [{"name": "p", "source": {"type": "calculated", "expression": "SUMMARIZE(Sales, Sales[ProductID])"}}]},
        {"name": "Param", "columns": [{"name": "Param", "dataType": "string"}],
         "partitions": [{"name": "p", "source": {"type": "calculated",
                                                "expression": '{("Amount", NAMEOF(Sales[Amount]), 0)}'}}]},
        *extra_tables]
    rel = lambda f, fc, t, tc, **kw: {"fromTable": f, "fromColumn": fc, "toTable": t, "toColumn": tc, **kw}  # noqa: E731
    return {"model": {"tables": tables, "relationships": [
        rel("Sales", "ProductID", "Product", "ProductID"), rel("Sales", "DateKey", "Calendar", "DateKey"),
        rel("Sales", "ShipKey", "Calendar", "DateKey", isActive=False),
        rel("Product", "GroupID", "PGroup", "GroupID"), rel("Budget", "ProductID", "Product", "ProductID"),
        rel("Tags", "SegmentID", "Segment", "SegmentID", fromCardinality="many", toCardinality="many")]}}


def engine(measures: dict, settings=None, sources=None) -> HomeEngine:
    model = from_tmsl(tmsl(measures))
    return HomeEngine(model, RelGraph(model["relationships"]), sources=sources, settings=settings)


BASE = {"Total": "SUM(Sales[Amount])"}

# (dax, expected deciding rule, expected home): one row per measure rule
MEASURE_CASES = [
    ("SUM(Sales[Amount])", "aggregate", "insight_formula"),
    ("DISTINCTCOUNT(Sales[ProductID])", "distinct_count", "insight_formula"),
    ("DIVIDE(SUM(Sales[Amount]), SUM(Sales[Qty]))", "ratio_logic", "insight_formula"),
    ('CALCULATE(SUM(Sales[Amount]), Product[Category] = "A")', "simple_filter", "insight_formula"),
    ("[Total] * 2", "arithmetic", "insight_formula"),
    ("DIVIDE([Total], CALCULATE([Total], REMOVEFILTERS(Product)))", "filter_removal", "level_based"),
    ("RANKX(ALL(Product[Category]), [Total])", "rank", "rank"),
    ("CALCULATE([Total], SAMEPERIODLASTYEAR(Calendar[Date]))", "time_shift", "time_series"),
    ("TOTALYTD([Total], Calendar[Date])", "period_to_date", "time_series"),
    ("CALCULATE([Total], DATESINPERIOD(Calendar[Date], MAX(Calendar[Date]), -3, MONTH))", "moving_window",
     "time_series"),
    ("CALCULATE([Total], LASTDATE(Calendar[Date]))", "other_time", "time_series"),
    ("SUMX(Sales, LOOKUPVALUE(PGroup[Name], PGroup[GroupID], 1) & \"\")", "lookupvalue", "lookup"),
    ("SUMX(Sales, IF(RELATED(PGroup[Name]) = \"A\", Sales[Amount]))", "related_far", "lookup"),
    ("COUNTROWS(FILTER(Product, PATHCONTAINS(Product[Path], 3)))", "path", "lookup"),
    ("AVERAGEX(VALUES(Product[Category]), [Total])", "per_entity", "result_set"),
    ("COUNTROWS(TOPN(5, Sales, Sales[Amount]))", "topn", "result_set"),
    ("CALCULATE([Total], FILTER(ALL(Calendar[Date]), Calendar[Date] <= MAX(Calendar[Date])))", "running_total",
     "result_set"),
    ("SUMX(Product, COUNTROWS(RELATEDTABLE(Sales)))", "relatedtable", "result_set"),
    ("COUNTROWS(Tags)", "many_to_many", "mv"),
    ("COUNTROWS(CalcT)", "calculated_table", "mv"),
    ("COUNTROWS(UNION(VALUES(Sales[ProductID]), VALUES(Budget[ProductID])))", "table_build", "mv"),
    ("CALCULATE(SUM(Contract[Value]), FILTER(Contract, Contract[Start] <= MAX(Calendar[Date]) && "
     "Contract[End] >= MAX(Calendar[Date])))", "snapshot", "mv"),
    ("SELECTEDVALUE(Product[Category])", "selector", "todo"),
    ('IF(SELECTEDVALUE(Param[Param]) = "Amount", [Total])', "selector", "todo"),
    ("CALCULATE([Total], CROSSFILTER(Sales[ProductID], Product[ProductID], None))", "relationship_unmapped", "todo"),
    ("CALCULATE([Total], USERELATIONSHIP(Sales[Amount], Calendar[DateKey]))", "relationship_unmapped", "todo"),
    ("WEIRDFUNCTION(Sales[Amount])", "unclassified", "todo"),
    ("SUM(Sales[Amount]", "unclassified", "todo"),
]


@pytest.mark.parametrize("dax,rule,home", MEASURE_CASES, ids=[c[1] + ":" + c[0][:30] for c in MEASURE_CASES])
def test_measure_rule(dax, rule, home):
    """The rule matches and the home is right (on a tie the first rule of the table decides, so the deciding rule
    can be another one with the same home)."""
    h = engine({**BASE, "M": dax}).measure_home("M")
    matched = [m.rule.id for m in h.matches] or ["arithmetic"]
    assert rule in matched and h.home == home, (h.rule, h.reason, matched)


def test_parameter_table_rule():
    e = engine({"M": "COUNTROWS(Param)"})
    h = e.measure_home("M")
    assert h.home == "todo" and "parameter_table" in [m.rule.id for m in h.matches]


def test_power_query_is_a_source_mv_not_a_home():
    sources = {"Sales": {"m": {"untranslated_steps": ["Added (Table.AddColumn)", "Kept (Table.SelectRows)"]}}}
    e = engine({"M": "SUM(Sales[Amount])"}, sources=sources)
    h = e.measure_home("M")
    assert (h.rule, h.home, h.needs_check) == ("aggregate", "insight_formula", False)
    assert "Table.AddColumn" in e.source_mv("Sales") and "SelectRows" not in e.source_mv("Sales")
    only_filter = engine({"M": "SUM(Sales[Amount])"},
                         sources={"Sales": {"m": {"untranslated_steps": ["Kept (Table.SelectRows)"]}}})
    assert only_filter.source_mv("Sales") == ""


def prereq(e, name):
    h = e.measure_home(name)
    (p,) = h.prereqs
    return h, p


def test_treatas_is_a_schema_join():
    e = engine({**BASE, "M": "CALCULATE([Total], TREATAS(VALUES(Budget[ProductID]), Product[ProductID]))"})
    h, p = prereq(e, "M")
    assert (h.home, h.needs_check) == ("insight_formula", True)               # the home of what it wraps
    assert (p["type"], p["tables"], p["columns"]) == ("schema_join", ["Budget", "Product"],
                                                      [["Budget", "ProductID"], ["Product", "ProductID"]])
    assert any("schema_join" in c for c in h.checks)


def test_treatas_over_a_var_table():
    e = engine({**BASE, "M": "VAR ids = VALUES(Budget[ProductID]) VAR t = ids "
                             "RETURN CALCULATE([Total], TREATAS(t, Product[ProductID]))",
                "Bad": "VAR t = SUMMARIZE(Budget, Budget[ProductID], Budget[Target]) "
                       "RETURN CALCULATE([Total], TREATAS(t, Product[ProductID]))"})
    h, p = prereq(e, "M")
    assert (h.home, p["type"], p["columns"]) == ("insight_formula", "schema_join",
                                                 [["Budget", "ProductID"], ["Product", "ProductID"]])
    bad = e.measure_home("Bad")                               # two source columns, one target: not mapped
    assert (bad.home, bad.rule, bad.prereqs) == ("todo", "relationship_unmapped", [])


def test_crossfilter_both_is_a_base_table():
    e = engine({**BASE, "M": "CALCULATE(COUNTROWS(Product), CROSSFILTER(Sales[ProductID], Product[ProductID], Both))"})
    h, p = prereq(e, "M")
    assert (h.home, h.needs_check, p["type"], p["tables"]) == ("insight_formula", True, "base_table", ["Product", "Sales"])
    assert p["reason"].startswith("set Sales as the base table")


def test_userelationship_is_an_alias_table():
    e = engine({**BASE, "M": "CALCULATE([Total], USERELATIONSHIP(Sales[ShipKey], Calendar[DateKey]))"})
    h, p = prereq(e, "M")
    assert (h.home, h.needs_check, p["type"]) == ("insight_formula", True, "alias_table")
    assert p["reason"].startswith("add an alias of Calendar joined on Sales[ShipKey] = Calendar[DateKey]")


def test_crossfilter_none_stays_todo():
    e = engine({**BASE, "M": "CALCULATE([Total], CROSSFILTER(Sales[ProductID], Product[ProductID], None))"})
    h = e.measure_home("M")
    assert (h.home, h.rule, h.prereqs) == ("todo", "relationship_unmapped", [])
    assert "direction NONE" in h.reason


def test_calculated_column_rules():
    e = engine(BASE)
    assert e.column_home("Sales", "Line").home == "schema_formula"
    assert (e.column_home("Sales", "Product Total").rule, e.column_home("Sales", "Product Total").home) == \
        ("calc_column_agg", "mv")
    assert e.column_home("Sales", "Group Name").home == "lookup"
    assert e.column_home("Sales", "Amount") is None                # not calculated


def test_measure_takes_latest_home_of_inputs():
    e = engine({**BASE, "LY": "CALCULATE([Total], SAMEPERIODLASTYEAR(Calendar[Date]))",
                "Share": "DIVIDE([Total], CALCULATE([Total], ALL(Product)))",
                "Mix": "[LY] + [Share]", "OnColumn": "SUM(Sales[Product Total])",
                "Undecided": "[Mix] + SELECTEDVALUE(Product[Category])", "Above": "[Undecided] * 2"})
    mix = e.measure_home("Mix")
    assert (mix.home, mix.rule, mix.inherited_from) == ("time_series", "inherits", "LY")
    col = e.measure_home("OnColumn")
    assert (col.home, col.inherited_from) == ("mv", "Sales[Product Total]")
    assert e.measure_home("Undecided").home == "todo" and e.measure_home("Above").home == "todo"   # todo wins
    assert later("mv", "todo") == "todo" and later("rank", "lookup") == "rank"
    assert HOME_ORDER.index("lookup") < HOME_ORDER.index("level_based") < HOME_ORDER.index("time_series")


def test_result_set_becomes_mv_when_off():
    off = IncortaSettings(result_sets=False)
    h = engine({**BASE, "M": "AVERAGEX(VALUES(Product[Category]), [Total])"}, settings=off).measure_home("M")
    assert (h.rule, h.home) == ("per_entity", "mv") and "INCORTA_RESULT_SETS=off" in h.reason


def test_time_series_checks():
    e = engine({**BASE, "Fiscal": 'TOTALYTD([Total], Calendar[Date], "6/30")', "Plain": "TOTALYTD([Total], Calendar[Date])"})
    f, p = e.measure_home("Fiscal"), e.measure_home("Plain")
    assert f.needs_check and any("fiscal" in c for c in f.checks)
    assert p.needs_check and any("calendar table Calendar" in c for c in p.checks)       # a separate calendar table


def test_level_based_check_groupby_order():
    e = engine(BASE)
    model = e.model
    graph = RelGraph(model["relationships"])
    rm = e.removals(e.ast("x", "CALCULATE([Total], REMOVEFILTERS(Product[Category]))"), "Sales")[0]
    ok = level_based_check(rm, [("PGroup", "Name"), ("Product", "Category")], [], graph)
    bad = level_based_check(rm, [("Product", "Category"), ("PGroup", "Name")], [], graph)
    assert ok == "" and "not the leading grouping columns" in bad
    slicer = level_based_check(rm, [("PGroup", "Name")], [("Product", "Category")], graph)
    assert "groupBy() keeps filters" in slicer


def test_settings_from_env():
    s = IncortaSettings.from_env({"INCORTA_RESULT_SETS": "off", "INCORTA_MULTI_FACT": "mv", "TAB_MV_REUSE_MIN": "2"})
    assert (s.result_sets, s.multi_fact, s.reuse_min, s.warnings) == (False, "mv", 2, ())
    bad = IncortaSettings.from_env({"INCORTA_RESULT_SETS": "maybe", "TAB_MV_REUSE_MIN": "x"})
    assert (bad.result_sets, bad.reuse_min, len(bad.warnings)) == (True, 3, 2)
    assert IncortaSettings.from_env({}) == IncortaSettings()


def test_every_rule_is_tested():
    tested = {c[1] for c in MEASURE_CASES} | {"parameter_table", "calc_column_row", "calc_column_agg"}
    assert {r.id for r in RULES} == tested - {"arithmetic"}           # arithmetic is the default, not a table row
