"""Incorta homes (pbi_insights.analyze.incorta_homes): one small test per rule, on a model built here as a dict.

Model: Sales -> Product -> PGroup, Sales -> Calendar, Budget -> Product, Tags <-> Segment (many-to-many), TagHits ->
Tags (so Segment reaches TagHits through a dimension and the many-to-many),
Contract (no relationship), CalcT (DAX calculated table), Param (field parameter). Scope pattern: Forecast (SKU,
Region, Month) and Shipments (SKU, Region, Month), no relationship between them; Shipments -> Geo on Region; Period
(Month) has no relationship.
"""
from __future__ import annotations

import pytest

from pbi_insights.analyze.graph import RelGraph
from pbi_insights.analyze.incorta_homes import (HOME_ORDER, RULES, HomeEngine, IncortaSettings, level_based_check, removed_filters,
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
    "TagHits": [("Tag", "string"), ("Hits", "double")],
    "Contract": [("ID", "int64"), ("Start", "dateTime"), ("End", "dateTime"), ("Value", "double")],
    "Forecast": [("SKU", "string"), ("Region", "string"), ("Month", "string"), ("Qty", "double")],
    "Shipments": [("SKU", "string"), ("Region", "string"), ("Month", "string"), ("Qty", "double"), ("Value", "double")],
    "Geo": [("Region", "string")],
    "Period": [("Month", "string")],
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
        rel("Shipments", "Region", "Geo", "Region"),
        rel("Tags", "SegmentID", "Segment", "SegmentID", fromCardinality="many", toCardinality="many"),
        rel("TagHits", "Tag", "Tags", "Tag")]}}


def engine(measures: dict, settings=None, sources=None) -> HomeEngine:
    model = from_tmsl(tmsl(measures))
    return HomeEngine(model, RelGraph(model["relationships"]), sources=sources, settings=settings)


BASE = {"Total": "SUM(Sales[Amount])"}


def per_combo(it: str = "SUMX", col: str = "Qty", y_month: bool = True) -> str:
    """The forecast-scope pattern: per (Region, Month) of Forecast, the Shipments of the SKUs forecast there."""
    month = ", Shipments[Month] = mo" if y_month else ""
    return (f"{it}(SUMMARIZE(Forecast, Forecast[Region], Forecast[Month]), "
            f"VAR r = Forecast[Region] VAR mo = Forecast[Month] "
            f"VAR skus = CALCULATETABLE(VALUES(Forecast[SKU]), Forecast[Region] = r, Forecast[Month] = mo) "
            f"RETURN CALCULATE(SUM(Shipments[{col}]), TREATAS(skus, Shipments[SKU]), Shipments[Region] = r{month}))")


WHOLE_CONTEXT = ("VAR r = VALUES(Geo[Region]) VAR mo = VALUES(Period[Month]) "
                 "VAR skus = CALCULATETABLE(VALUES(Forecast[SKU]), TREATAS(r, Forecast[Region]), "
                 "TREATAS(mo, Forecast[Month])) "
                 "RETURN CALCULATE(SUM(Shipments[Qty]), TREATAS(skus, Shipments[SKU]), TREATAS(r, Shipments[Region]), "
                 "TREATAS(mo, Shipments[Month]))")

# (dax, expected deciding rule, expected home): one row per measure rule
MEASURE_CASES = [
    ("SUM(Sales[Amount])", "aggregate", "insight_formula"),
    ("DISTINCTCOUNT(Sales[ProductID])", "distinct_count", "insight_formula"),
    (per_combo(), "scope_flag", "insight_formula"),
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
    ("CALCULATE([Total], FILTER(ALLSELECTED(Calendar[Date]), ISONORAFTER(Calendar[Date], MAX(Calendar[Date]), DESC)))",
     "running_total", "result_set"),                      # the quick-measure form
    ("SUMX(Product, COUNTROWS(RELATEDTABLE(Sales)))", "relatedtable", "result_set"),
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


def test_key_only_treatas_is_a_key_flag():
    e = engine({**BASE, "M": "CALCULATE([Total], TREATAS(VALUES(Budget[ProductID]), Product[ProductID]))"})
    h, p = prereq(e, "M")
    assert (h.home, h.needs_check, h.checks) == ("insight_formula", False, [])   # exact: no check
    assert (p["type"], p["tables"], p["columns"], p["column"]) == (
        "key_flag", ["Budget", "Product"], [["Budget", "ProductID"], ["Product", "ProductID"]],
        "Product[in_budget_keys]")
    assert "never a join" in p["reason"] and "run_order" not in p


def test_multi_column_treatas_is_a_schema_join():
    e = engine({**BASE, "M": "CALCULATE([Total], TREATAS(SUMMARIZE(Budget, Budget[ProductID], Budget[Target]), "
                             "Product[ProductID], Product[Category]))"})
    h, p = prereq(e, "M")
    assert (h.home, h.needs_check, p["type"]) == ("insight_formula", True, "schema_join")
    assert any("schema_join" in c for c in h.checks)


def test_key_flag_over_a_calculated_table_runs_after_its_mv():
    e = engine({**BASE, "M": "CALCULATE([Total], TREATAS(VALUES(CalcT[ProductID]), Sales[ProductID]))"})
    h, p = prereq(e, "M")
    assert (h.home, p["type"], p["column"]) == ("insight_formula", "key_flag", "Sales[in_calct_keys]")
    assert p["run_order"] == ["CalcT MV (DAX calculated table)", "Sales source MV"]
    assert "reads the CalcT MV" in p["reason"]


def test_treatas_over_a_var_table():
    e = engine({**BASE, "M": "VAR ids = VALUES(Budget[ProductID]) VAR t = ids "
                             "RETURN CALCULATE([Total], TREATAS(t, Product[ProductID]))",
                "Bad": "VAR t = SUMMARIZE(Budget, Budget[ProductID], Budget[Target]) "
                       "RETURN CALCULATE([Total], TREATAS(t, Product[ProductID]))"})
    h, p = prereq(e, "M")
    assert (h.home, p["type"], p["columns"]) == ("insight_formula", "key_flag",
                                                 [["Budget", "ProductID"], ["Product", "ProductID"]])
    bad = e.measure_home("Bad")                               # two source columns, one target: not mapped
    assert (bad.home, bad.rule, bad.prereqs) == ("todo", "relationship_unmapped", [])


def test_treatas_through_existing_relationships_adds_no_join():
    e = engine({**BASE, "M": "CALCULATE([Total], TREATAS(VALUES(Product[ProductID]), Sales[ProductID]))",
                "Twice": "CALCULATE([Total], TREATAS(VALUES(Budget[ProductID]), Product[ProductID])) + "
                         "CALCULATE(SUM(Sales[Qty]), TREATAS(VALUES(Budget[ProductID]), Product[ProductID]))"})
    h = e.measure_home("M")                                   # Product already filters Sales
    assert (h.home, h.prereqs, h.needs_check) == ("insight_formula", [], False)
    assert [p["type"] for p in e.measure_home("Twice").prereqs] == ["key_flag"]        # deduped per measure


def scope(e, name):
    h = e.measure_home(name)
    flags = [p for p in h.prereqs if p["type"] == "scope_flag"]
    assert len(flags) == 1, h.prereqs
    return h, flags[0]


def test_scope_flag_per_combo_sum():
    e = engine({"M": per_combo()})
    h, p = scope(e, "M")
    assert (h.home, "per_entity" in [m.rule.id for m in h.matches]) == ("insight_formula", False)
    assert p["column"] == "Shipments[in_forecast_scope]" and p["tables"] == ["Forecast", "Shipments"]
    assert p["pairs"] == [[["Forecast", "SKU"], ["Shipments", "SKU"]], [["Forecast", "Region"], ["Shipments", "Region"]],
                          [["Forecast", "Month"], ["Shipments", "Month"]]]
    assert "EXISTS" in p["reason"] and [x["type"] for x in h.prereqs] == ["scope_flag"]
    assert not any("one value of each" in c for c in h.checks)


def test_scope_flag_ratio_and_average():
    e = engine({"Ratio": f"DIVIDE({per_combo(col='Qty')}, {per_combo(col='Value')})",
                "Avg": per_combo("AVERAGEX")})
    h, _ = scope(e, "Ratio")                                  # the two sums share one flag
    assert h.home == "insight_formula"
    avg = e.measure_home("Avg")
    assert (avg.home, avg.rule) == ("result_set", "per_entity")
    assert "grouped by Forecast[Region], Forecast[Month]" in avg.reason
    assert e.entity_keys("Avg") == [[("Forecast", "Region"), ("Forecast", "Month")]]


def test_scope_flag_whole_context():
    e = engine({"M": WHOLE_CONTEXT})
    h = e.measure_home("M")
    assert h.home == "insight_formula" and h.needs_check
    assert any("one value of each of Geo[Region], Period[Month]" in c for c in h.checks)
    types = {(p["type"], tuple(p["tables"])) for p in h.prereqs}
    # Geo already filters Shipments (nothing to add); Period does not (a key flag); the scoped key set is a flag
    assert types == {("scope_flag", ("Forecast", "Shipments")), ("key_flag", ("Period", "Shipments"))}


def test_scope_needs_every_column_on_y():
    h = engine({"M": per_combo(y_month=False)}).measure_home("M")
    assert (h.home, h.rule, h.prereqs) == ("todo", "relationship_unmapped", [])


def test_countrows_of_values_is_a_distinct_count():
    e = engine({"V": "COUNTROWS(VALUES(Sales[ProductID]))", "D": "COUNTROWS(DISTINCT(Sales[ProductID]))",
                "Rows": "COUNTROWS(Sales)"})
    for n in ("V", "D"):
        h = e.measure_home(n)
        assert (h.rule, h.home) == ("distinct_count", "insight_formula") and "distinct(Sales[ProductID])" in h.reason
    assert e.measure_home("Rows").rule == "aggregate"


def test_per_entity_collapses_when_the_visual_holds_the_keys():
    e = engine({**BASE, "Avg": "AVERAGEX(VALUES(Product[Category]), [Total])",
                "Of Avg": "[Avg] * 2", "Tbl": "AVERAGEX(Product, [Total])"})
    assert e.entity_keys("Avg") == [[("Product", "Category")]] and e.entity_keys("Tbl") is None
    assert e.measure_home("Avg").home == "result_set"
    assert e.measure_home("Of Avg", collapse=frozenset({"Avg"})).home == "insight_formula"
    assert e.measure_home("Of Avg").home == "result_set"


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
    col = e.measure_home("OnColumn")                # a calculated column built in an MV: read from it
    assert (col.home, col.inherited_from) == ("insight_formula", "")
    assert [(r["ref"], r["mv"]) for r in col.reads] == [("Sales[Product Total]", "SALES_MV")]
    assert [p["type"] for p in col.prereqs] == ["mv_read"]
    assert e.measure_home("Undecided").home == "todo"                   # its own todo
    above = e.measure_home("Above")                 # keeps its own home, waits for [Undecided]
    assert (above.home, above.blocked_by) == ("insight_formula", ["Undecided"])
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
    assert slicer == ""                          # a cleared slicer is not a check: the visual gets ignore_filter
    assert removed_filters(rm, [("PGroup", "Name")], [("Product", "Category")], graph) == [("Product", "Category")]
    assert removed_filters(rm, [("Product", "Category")], [("Product", "Category")], graph) == []     # grouped by it
    allsel = e.removals(e.ast("y", "CALCULATE([Total], ALLSELECTED(Product[Category]))"), "Sales")[0]
    assert removed_filters(allsel, [], [("Product", "Category")], graph) == []      # ALLSELECTED keeps slicers


def test_settings_from_env():
    s = IncortaSettings.from_env({"INCORTA_RESULT_SETS": "off", "INCORTA_MULTI_FACT": "mv", "TAB_MV_REUSE_MIN": "2"})
    assert (s.result_sets, s.multi_fact, s.reuse_min, s.warnings) == (False, "mv", 2, ())
    bad = IncortaSettings.from_env({"INCORTA_RESULT_SETS": "maybe", "TAB_MV_REUSE_MIN": "x"})
    assert (bad.result_sets, bad.reuse_min, len(bad.warnings)) == (True, 3, 2)
    assert IncortaSettings.from_env({}) == IncortaSettings()


def test_every_rule_is_tested():
    tested = {c[1] for c in MEASURE_CASES} | {"parameter_table", "calc_column_row", "calc_column_agg",
                                              "ignore_filter",       # tab context: tests/test_ignore_filter.py
                                              "selector_row_value", "selector_filter_pv",
                                              "selector_switch_pv", "selector_in_scope",  # usage: test_selector_cases
                                              "manual_period_to_date", "date_filter_shift",   # tests/test_periods.py
                                              "calendar_period_count"}      # tests/test_calendar_counts.py
    assert {r.id for r in RULES} == tested - {"arithmetic"}           # arithmetic is the default, not a table row


def test_a_calculated_table_keeps_the_measure_home_and_is_a_prerequisite():
    """Aggregating a DAX calculated table is not a reason for an MV home: the table is computed at refresh (no slicer
    changes its rows), so it is built first as its own MV and the measure keeps the home its own DAX gives."""
    e = engine({"M": "COUNTROWS(CalcT)", "R": "RANKX(ALL(CalcT[ProductID]), [M])"})
    assert e.measure_home("M").home == "insight_formula" and e.measure_home("R").home == "rank"
    assert "CalcT" in e.calc_tables and "CalcT" in e.calc_table_mv("CalcT") and e.calc_table_mv("Sales") == ""


def ctx(grouping=(), filters=(), levels=(), visual="T-01") -> dict:
    """One visual's usage context (analyze/tabs.py TabAnalyzer.usage)."""
    return {"tab": "T", "visual": visual, "grouping": frozenset(grouping), "filters": frozenset(filters),
            "levels": frozenset(levels)}


@pytest.mark.parametrize("dax", ["COUNTROWS(Tags)", "SUM(TagHits[Hits])"])      # directly / through a dimension
@pytest.mark.parametrize("usage, prereq", [
    ([], None),                                                    # on no tab
    ([ctx(grouping=[("Tags", "Tag")])], None),                     # the near side: no crossing
    ([ctx(filters=[("Segment", "SegmentID")])], "bridge_mv"),      # only the key crosses: exact
    ([ctx(grouping=[("Segment", "Name")])], "m2m_slicer"),         # another far column
    ([ctx(), ctx(filters=[("Segment", "Name")])], "m2m_slicer"),   # on one visual is enough
])
def test_many_to_many_crossing_is_a_prerequisite_never_a_home(dax, usage, prereq):
    """Tags[SegmentID] *-* Segment[SegmentID], one direction (Segment filters Tags); TagHits -> Tags. The measure
    keeps its home; a non-key crossing is m2m_slicer with a check (no MV is exact), the key crossing bridge_mv."""
    e = engine({"M": dax, "Twice": "[M] * 2"})
    e.usage = {"M": usage}
    h = e.measure_home("M")
    assert (h.home, h.rule) == ("insight_formula", "aggregate"), h.reason
    assert [p["type"] for p in h.prereqs] == ([prereq] if prereq else [])
    assert h.needs_check == (prereq == "m2m_slicer")
    if prereq == "m2m_slicer":
        p = h.prereqs[0]
        assert p["columns"] == [["Segment", "Name"]] and p["relationship"] == "Tags[SegmentID] - Segment[SegmentID]"
        assert p["kind"] == ("slicer" if len(usage) == 2 else "grouping column")
    assert e.measure_home("Twice").home == "insight_formula"


def test_many_to_many_one_direction_does_not_filter_back():
    """Tags does not filter Segment (one direction, Segment is the 'to' table): a Tags column crosses nothing."""
    e = engine({"Segments": "COUNTROWS(Segment)"})
    e.usage = {"Segments": [ctx(grouping=[("Tags", "Tag")])]}
    assert not e.measure_home("Segments").prereqs


CAT, MONTH, PARAM = ("Product", "Category"), ("Calendar", "Date"), ("Param", "Param")
SWITCH = 'SWITCH(SELECTEDVALUE(Param[Param]), "Amount", [Total], "Qty", SUM(Sales[Qty]))'


@pytest.mark.parametrize("dax, usage, rule, home", [
    # (i) the grouping column: the row's value, no prompt
    ('SELECTEDVALUE(Product[Category], "All")', [ctx(grouping=[CAT])], "selector_row_value", "insight_formula"),
    ('IF(HASONEVALUE(Product[Category]), VALUES(Product[Category]), "All")', [ctx(grouping=[CAT])],
     "selector_row_value", "insight_formula"),
    # (ii) a slicer / filter column used as a scalar: presentation variable
    ("CALCULATE([Total], Calendar[Date] <= SELECTEDVALUE(Calendar[Date]))", [ctx(filters=[MONTH])],
     "selector_filter_pv", "insight_formula"),
    # (iii) a disconnected parameter table switching measures: presentation variable with a list
    (SWITCH, [ctx(filters=[PARAM])], "selector_switch_pv", "insight_formula"),
    # automatic date levels: the date column + level
    ("SELECTEDVALUE(Calendar[Date].[Month])", [ctx(grouping=[MONTH], levels=[MONTH + ("Month",)])],
     "selector_row_value", "insight_formula"),
    ("SELECTEDVALUE(Calendar[Date].[Year])", [ctx(grouping=[MONTH])], "selector_row_value", "insight_formula"),
    ("CALCULATE([Total], Calendar[Date] <= SELECTEDVALUE(Calendar[Date].[Year]))", [ctx(filters=[MONTH])],
     "selector_filter_pv", "insight_formula"),
    # a disconnected table with no filter on the visual: the variable's default
    ("IF([Total] > SELECTEDVALUE(Contract[Value], 10), 1, 0)", [ctx(), ctx(filters=[("Contract", "Value")])],
     "selector_filter_pv", "insight_formula"),
    # ISINSCOPE: known per visual
    ("IF(ISINSCOPE(Product[Category]), [Total], 0)", [ctx(grouping=[CAT]), ctx()], "selector_in_scope",
     "insight_formula"),
    # what stays a decision
    ("SELECTEDVALUE(Calendar[Date].[Month])", [ctx(grouping=[MONTH], levels=[MONTH + ("Year",)])], "selector",
     "todo"),                                                                    # grouped by year: several months
    ("SELECTEDVALUE(Calendar[Date])", [ctx(grouping=[MONTH], levels=[MONTH + ("Month",)])], "selector", "todo"),
    ('SELECTEDVALUE(Product[Category], "All")', [], "selector", "todo"),                       # on no tab
    ('SELECTEDVALUE(Product[Category], "All")', [ctx(grouping=[CAT]), ctx()], "selector", "todo"),  # one visual: no
    ('IF(ISFILTERED(Product[Category]), 1, 0)', [ctx(filters=[CAT])], "selector", "todo"),
    ('IF(HASONEVALUE(Product[Category]), [Total])', [ctx(grouping=[CAT])], "selector", "todo"),     # a guard
])
def test_selector_cases(dax, usage, rule, home):
    e = engine({**BASE, "M": dax, "On M": "[M]"})
    e.usage = {"M": usage}
    h = e.measure_home("M")
    assert rule in [m.rule.id for m in h.matches] and h.home == home, (h.rule, h.reason)
    if rule != "selector":
        assert "selector" not in [m.rule.id for m in h.matches] and "parameter_table" not in [m.rule.id for m in h.matches]
    on = e.measure_home("On M")                                 # a measure on it: its own home
    if home == "todo":
        assert (on.home, on.blocked_by) == ("insight_formula", ["M"])
    else:
        assert on.home == home and not on.blocked_by


def test_presentation_variables_are_registered_with_their_default():
    e = engine({"M": 'IF(SELECTEDVALUE(Calendar[Date], DATE(2025, 1, 31)) > DATE(2024, 12, 31), 1, 0)', "S": SWITCH, **BASE})
    e.usage = {"M": [ctx(filters=[MONTH])], "S": [ctx(filters=[PARAM])]}
    hm, hs = e.measure_home("M"), e.measure_home("S")
    assert hm.needs_check and "pv_calendar_date" in hm.checks[0] and "$pv_calendar_date" in hm.checks[0]
    assert e.pvs[MONTH]["measures"] == ["M"] and e.pvs[MONTH]["defaults"] == ["DATE(2025, 1, 31)"]
    assert e.pvs[PARAM]["kinds"] == ["parameter switch"] and e.pvs[PARAM]["defaults"] == ["blank"]


def test_isinscope_total_rows_are_a_check():
    e = engine({**BASE, "M": "IF(ISINSCOPE(Product[Category]), [Total], 0)"})
    e.usage = {"M": [ctx(grouping=[CAT], visual="T-02"), ctx(visual="T-03")]}
    h = e.measure_home("M")
    assert "selector_in_scope" in [m.rule.id for m in h.matches] and h.home == "insight_formula" and h.needs_check
    assert "T-02" in h.checks[0] and "T-03" not in h.checks[0]


MV_BASE = {**BASE, "Sets": "COUNTROWS(EXCEPT(VALUES(Sales[ProductID]), VALUES(Budget[ProductID])))"}


@pytest.mark.parametrize("dax, usage, home", [
    ("[Sets] * 2", [], "insight_formula"),                                             # a plain read
    ("DIVIDE([Sets], [Total])", [], "insight_formula"),
    ("CALCULATE([Sets], ALL(Product))", [], "level_based"),                             # removal: the parts add up
    ('CALCULATE([Sets], Product[Category] = "A")', [ctx(grouping=[CAT])], "insight_formula"),   # a kept column
    ('CALCULATE([Sets], Product[Category] = "A")', [ctx()], "mv"),                     # not kept: needs its rows
    ("SUMX(VALUES(Product[Category]), [Sets])", [ctx(filters=[CAT])], "result_set"),   # its own home
    ("SUMX(Product, [Sets])", [ctx(grouping=[CAT])], "mv"),                           # every row of Product
    ("[Twice Sets] + 1", [], "insight_formula"),                                       # through another measure
])
def test_a_measure_reads_an_mv_measure_from_its_mv(dax, usage, home):
    e = engine({**MV_BASE, "Twice Sets": "[Sets] * 2", "X": dax})
    assert e.measure_home("Sets").home == "mv"
    e.usage = {"Sets": usage, "Twice Sets": usage, "X": usage}
    h = e.measure_home("X")
    assert h.home == home, h.reason
    assert [(r["ref"], r["mv"]) for r in h.reads] == [("Sets", "SETS_MV")]
    assert "mv_read" in [p["type"] for p in h.prereqs] and not h.inherited_from
    if home == "mv":
        assert h.rule == "mv_rows" and "SETS_MV" in h.reason
