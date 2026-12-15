import ast
import re
from pathlib import Path

from pbi_insights.analyze.ir import Agg, Col
from pbi_insights.extract.mquery import output_to_source_name, parse_m
from pbi_insights.extract.sqllineage import analyze_sql

M = """let
    Source = Sql.Database(".", "RetailBIDW", [Query="select s.a, s.b + 1 as bb from dbo.t s tablesample (10 percent)"]),
    #"Renamed Columns" = Table.RenameColumns(Source,{{"bb", "B Name"}}),
    #"Changed Type" = Table.TransformColumnTypes(#"Renamed Columns",{{"a", Int64.Type}})
in
    #"Changed Type\""""


def test_power_query_source_is_decoded():
    m = parse_m(M)
    assert m["connector"] == "Sql.Database"
    assert (m["server"], m["database"]) == (".", "RetailBIDW")
    assert "tablesample" in m["native_query"].lower()
    assert output_to_source_name(m)["B Name"] == "bb"


def test_native_sql_lineage_and_flags():
    a = analyze_sql("select s.a, s.b + 1 as bb from dbo.t s tablesample (10 percent)", "tsql")
    assert "TABLESAMPLE (random sample)" in a["flags"]
    assert a["objects"] == ["dbo.t"]
    assert [p["qualified"] for p in a["projections"]] == ["dbo.t.a", "dbo.t.b + 1"]


def test_single_table_columns_are_qualified_and_comments_dropped():
    a = analyze_sql("SELECT [ItemID] -- ,[SupplierID]\n , left([Seg], 4) Seg FROM [db].[dbo].[Item]", "tsql")
    assert a["projections"][0]["qualified"] == "db.dbo.Item.ItemID"
    assert a["projections"][1]["qualified"] == "LEFT(db.dbo.Item.Seg, 4)"


def test_tool_formulas():
    """Each target renders its own formula draft from the same IR (the planned targets are drafts, not registered)."""
    from pbi_insights.targets.incorta.formula import formula as incorta
    from pbi_insights.targets.quicksight.formula import formula as quicksight
    from pbi_insights.targets.tableau.formula import formula as tableau
    ir = Agg("SUM", Col("Sales", "Amount"), "Sales")
    assert (tableau(ir), quicksight(ir), incorta(ir)) == ("SUM([Amount])", "sum({Amount})", "sum(Sales.Amount)")


def test_visual_plans_have_no_tool_keys(report, model):
    from pbi_insights.analyze.planner import Planner
    plans = Planner(report, model, dialect="sqlite").plan_report()
    assert plans and not [p["id"] for p in plans if {"incorta", "quicksight", "tableau"} & set(p)]


def test_core_formulas_read_no_target_library_data():
    """analyze/formulas.py reads no target library data (Incorta function names, date parts, conversions): those
    reads live in targets/incorta/formula.py."""
    from test_boundaries import _imports
    src = (Path(__file__).resolve().parents[1] / "pbi_insights" / "analyze" / "formulas.py").read_text("utf-8")
    assert not [n for n in _imports(src, ["pbi_insights", "analyze"]) if n.startswith("pbi_insights.library")]
    calls = {n.func.attr for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute)}
    assert not calls & {"incorta_function", "date_parts", "convert"}


def test_core_formulas_have_no_tool_branches():
    """The shared walker names no tool: every tool's syntax is a hook its subclass in targets/<tool>/formula.py writes."""
    src = (Path(__file__).resolve().parents[1] / "pbi_insights" / "analyze" / "formulas.py").read_text("utf-8")
    assert not re.findall(r"(?i)incorta|quicksight|tableau|qlik", src)
