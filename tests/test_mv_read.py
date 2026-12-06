"""A measure keeps its own home (incorta/plan.py mv_read, blocked): it reads an mv measure from <Y>_MV, which stores Y
as additive parts, and waits for a todo one.

Model: Sales -> Product, Budget -> Product. One tab grouped by Product[Category], slicer on Sales[Region]:
   Gap Ratio  DIVIDE(COUNTROWS(EXCEPT(...)), COUNTROWS(...))   mv (a set operation), a ratio: GAP_RATIO_MV _num / _den
   Gap Pct    [Gap Ratio] * 100                                 insight_formula, reads Gap Ratio from GAP_RATIO_MV
   Gap Avg    AVERAGEX(EXCEPT(...), ...)                        mv, an average: _sum / _cnt (read by Avg Twice)
   Flagged    IF(ISFILTERED(Product[Category]), 1, 0)           todo (its own)
   Flag Plus  [Flagged] + [Total]                               insight_formula, Blocked by [Flagged]
"""
from __future__ import annotations

import json
import zipfile

import pytest

from pbi_insights.pipeline import Options, run
from pbi_insights.reconcile.formula import Compiler, parse

TABLES = {"Sales": [("ProductID", "int64"), ("Region", "string"), ("Amount", "double")],
          "Product": [("ProductID", "int64"), ("Category", "string")],
          "Budget": [("ProductID", "int64"), ("Target", "double")]}
GAP = "EXCEPT(VALUES(Sales[ProductID]), VALUES(Budget[ProductID]))"
MEASURES = {"Total": "SUM(Sales[Amount])",
            "Gap Ratio": f"DIVIDE(COUNTROWS({GAP}), COUNTROWS(VALUES(Sales[ProductID])))",
            "Gap Pct": "[Gap Ratio] * 100",
            "Gap Avg": f"AVERAGEX({GAP}, CALCULATE(SUM(Sales[Amount])))", "Avg Twice": "[Gap Avg] * 2",
            "Flagged": "IF(ISFILTERED(Product[Category]), 1, 0)",
            "Flag Plus": "[Flagged] + [Total]"}


def tmsl() -> dict:
    tables = []
    for name, cols in TABLES.items():
        m = ["let", f'    Source = Sql.Database("srv", "db", [Query="select * from dbo.{name}"])', "in", "    Source"]
        tables.append({"name": name, "columns": [{"name": c, "dataType": t, "sourceColumn": c} for c, t in cols],
                       "partitions": [{"name": "p", "source": {"type": "m", "expression": m}}],
                       "measures": [{"name": k, "expression": v} for k, v in MEASURES.items()] if name == "Sales" else []})
    rel = lambda f, t: {"name": f, "fromTable": f, "fromColumn": "ProductID", "toTable": t, "toColumn": "ProductID"}  # noqa: E731
    return {"model": {"tables": tables, "relationships": [rel("Sales", "Product"), rel("Budget", "Product")]}}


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
    vals = [("Values", "Product", "Category", "Column")] + \
        [("Values", "Sales", m, "Measure") for m in ("Gap Ratio", "Gap Pct", "Avg Twice", "Flag Plus")]
    vcs = [_visual(1, "tableEx", vals), _visual(2, "slicer", [("Values", "Sales", "Region", "Column")], 220)]
    return {"sections": [{"name": "s0", "displayName": "Main", "ordinal": 0, "width": 1280, "height": 720,
                          "filters": "[]", "config": "{}", "visualContainers": vcs}], "config": "{}", "filters": "[]"}


@pytest.fixture(scope="module")
def plan(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("mv_read")
    path = tmp / "mv_read.pbit"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("DataModelSchema", json.dumps(tmsl()).encode("utf-16-le"))
        z.writestr("Report/Layout", json.dumps(layout()).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    return run(path, tmp / "out", Options(incorta=True, incorta_check=False)).data["incorta"]


def rows(plan) -> dict:
    return {m["measure"]: m for m in plan["measures"]}


def mvs(plan) -> dict:
    return {m["name"]: m for m in plan["mvs"]}


def test_a_measure_keeps_its_own_home(plan):
    r = rows(plan)
    assert r["Gap Ratio"]["home"] == "mv" and r["Gap Avg"]["home"] == "mv"
    assert (r["Gap Pct"]["home"], r["Gap Pct"]["reads"]) == ("insight_formula", ["Gap Ratio"])
    assert (r["Flagged"]["home"], r["Flag Plus"]["home"]) == ("todo", "insight_formula")
    assert r["Flag Plus"]["status"] == "Blocked by [Flagged]" and r["Flag Plus"]["blocked_by"] == ["Flagged"]
    assert plan["summary"]["measure_status"] == {"own_todo": 1, "blocked": 1, "own_mv": 2, "reads_mv": 2}


def test_the_mv_stores_additive_parts_by_shape(plan):
    m = mvs(plan)
    ratio, avg = m["GAP_RATIO_MV"], m["GAP_AVG_MV"]
    assert [(p["column"], p["kind"]) for p in ratio["parts"]] == [("Gap_Ratio_num", "num"), ("Gap_Ratio_den", "den")]
    assert [(p["column"], p["kind"]) for p in avg["parts"]] == [("Gap_Avg_sum", "sum"), ("Gap_Avg_cnt", "cnt")]
    assert {"Category", "Region"} <= set(ratio["columns"])            # the grouping and the slicer columns
    assert ratio["measures"] == ["Gap Ratio", "Gap Pct"]


def test_the_reader_formula_combines_the_parts(plan):
    r = rows(plan)
    obj = f"{plan['names']['schema']}.GAP_RATIO_MV"
    assert r["Gap Ratio"]["formula_expanded"] == \
        f"if(sum({obj}.Gap_Ratio_den) != 0, sum({obj}.Gap_Ratio_num) / sum({obj}.Gap_Ratio_den), null)"
    assert r["Gap Pct"]["formula_expanded"] == f"({r['Gap Ratio']['formula_expanded']} * 100)"
    assert r["Gap Pct"]["status"] == "Proposed"                       # the set operation stays in the MV


@pytest.mark.parametrize("regions", [("N",), ("N", "S"), ()])          # one, several, no value selected
def test_parts_stay_right_with_several_or_no_values(plan, regions):
    """The reader's formula on the MV rows (DuckDB) = the ratio over the raw rows of the selected regions, per
    category; the average of finished per-row ratios would not be."""
    duckdb = pytest.importorskip("duckdb")
    raw = [("A", "N", 1, 4), ("A", "S", 3, 2), ("A", "E", 0, 2), ("B", "N", 2, 2), ("B", "S", 0, 6), ("B", "E", 5, 5)]
    con = duckdb.connect()
    con.execute('CREATE TABLE mv ("Category" VARCHAR, "Region" VARCHAR, "Gap_Ratio_num" DOUBLE, "Gap_Ratio_den" DOUBLE)')
    con.executemany("INSERT INTO mv VALUES (?, ?, ?, ?)", raw)
    expr = Compiler(lambda parts: f'm."{parts[-1]}"', ['m."Category"'])(parse(rows(plan)["Gap Pct"]["formula_expanded"]))
    where = f"""WHERE m."Region" IN ({", ".join(f"'{x}'" for x in regions)})""" if regions else ""
    got = dict(con.execute(f'SELECT m."Category", {expr} FROM mv m {where} GROUP BY 1').fetchall())
    for cat in ("A", "B"):
        sel = [x for x in raw if x[0] == cat and (not regions or x[1] in regions)]
        truth = 100 * sum(x[2] for x in sel) / sum(x[3] for x in sel)
        assert got[cat] == pytest.approx(truth)
    finished = [100 * x[2] / x[3] for x in raw if x[0] == "A" and (not regions or x[1] in regions)]
    if len(finished) > 1:                                              # what the parts avoid
        assert sum(finished) / len(finished) != pytest.approx(got["A"])
