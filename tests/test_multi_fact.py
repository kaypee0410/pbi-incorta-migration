"""Multi-fact insights in Incorta: each measure's Base Field is the fact it aggregates (Incorta sets the base per
measure pill), and every grouping column and slicer of the tab reaches every one of those facts. A column of one
fact that Power BI also applies to the other fact (here through a bidirectional relationship) becomes the shared
<table>_<column>_Filter_MV both facts join to.
"""
from __future__ import annotations

import json
import zipfile

import pytest

from pbi_insights.incorta.plan import build_plan
from pbi_insights.pipeline import Options, analyze

MEASURES = {"Sold": "SUM(Sales[Amount])", "Returned": "SUM(Returns[Amount])"}
COLS = {"Sales": [("StoreID", "int64"), ("Channel", "string"), ("Amount", "double")],
        "Store": [("StoreID", "int64"), ("Region", "string")],
        "Returns": [("StoreID", "int64"), ("Channel", "string"), ("Amount", "double")]}
RELS = [("Sales", "StoreID", "Store", "StoreID", "bothDirections"), ("Returns", "StoreID", "Store", "StoreID", None)]


def _m(table):
    return ["let", f'    Source = Sql.Database("srv", "db", [Query="select * from dbo.{table}"])', "in", "    Source"]


def tmsl() -> dict:
    tables = [{"name": t, "columns": [{"name": c, "dataType": d, "sourceColumn": c} for c, d in cs],
               "partitions": [{"name": "p", "source": {"type": "m", "expression": _m(t)}}],
               "measures": [{"name": k, "expression": v} for k, v in MEASURES.items()] if t == "Sales" else []}
              for t, cs in COLS.items()]
    rels = []
    for i, (a, b, c, d, cf) in enumerate(RELS):
        r = {"name": f"r{i}", "fromTable": a, "fromColumn": b, "toTable": c, "toColumn": d}
        if cf:
            r["crossFilteringBehavior"] = cf
        rels.append(r)
    return {"model": {"tables": tables, "relationships": rels}}


def _visual(i, vtype, items, y=0):
    selects = [{kind: {"Expression": {"SourceRef": {"Source": ent.lower()}}, "Property": prop},
                "Name": f"{ent}.{prop}"} for ent, prop, kind in items]
    cfg = {"name": f"v{i}", "layouts": [{"position": {"x": 0, "y": y, "width": 400, "height": 300}}],
           "singleVisual": {"visualType": vtype,
                            "projections": {"Values": [{"queryRef": f"{e}.{p}"} for e, p, _ in items]},
                            "prototypeQuery": {"Version": 2, "Select": selects,
                                               "From": [{"Name": t.lower(), "Entity": t, "Type": 0} for t in COLS]}}}
    return {"x": 0, "y": y, "z": i, "width": 400, "height": 300, "config": json.dumps(cfg), "filters": "[]"}


def layout() -> dict:
    C, M = "Column", "Measure"
    page = {"name": "s0", "displayName": "Stitch", "ordinal": 0, "width": 1280, "height": 720, "filters": "[]",
            "config": "{}", "visualContainers": [
                _visual(1, "slicer", [("Sales", "Channel", C)]),
                _visual(2, "tableEx", [("Store", "Region", C), ("Sales", "Sold", M), ("Sales", "Returned", M)], 310),
                _visual(3, "tableEx", [("Sales", "Channel", C), ("Sales", "Sold", M), ("Sales", "Returned", M)], 620)]}
    return {"sections": [page]}


@pytest.fixture(scope="module")
def plan(tmp_path_factory):
    path = tmp_path_factory.mktemp("stitch") / "stitch.pbit"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("DataModelSchema", json.dumps(tmsl()).encode("utf-16-le"))
        z.writestr("Report/Layout", json.dumps(layout()).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    return build_plan(analyze(path, Options()), report_name="Stitch Demo", check_data=False)


def _ins(plan, n):
    return next(i for i in plan["insights"] if i["id"].endswith(f"-0{n}"))


def test_each_measure_gets_the_fact_it_aggregates(plan):
    for n in (2, 3):
        i = _ins(plan, n)
        assert i["base_table"] == ""
        assert [(b["measure"], b["fact"]) for b in i["base_fields"]] == [("Sold", "STITCH_DEMO.Sales"),
                                                                         ("Returned", "STITCH_DEMO.Returns")]
        assert i["base_text"].startswith("Base Field per measure: Sold -> STITCH_DEMO.Sales; Returned -> ")
        assert "Check: multi-fact insight (stitched): compare one number with Power BI" in i["notes"]
    (mc,) = [c for c in plan["manual_checks"] if c["issue"].startswith("multi-fact insight (stitched)")]
    assert mc["object"] == f"{_ins(plan, 2)['id']}, {_ins(plan, 3)['id']}"


def test_a_column_of_one_fact_becomes_a_shared_filter_mv_both_facts_join(plan):
    fmv = "STITCH_DEMO.Sales_Channel_Filter_MV"
    joins = {(j["child"], j["parent"]): j["child_columns"] for j in plan["joins"] if j["status"] != "Not needed"}
    assert joins[("STITCH_DEMO.Sales", fmv)] == ["Channel"]
    assert joins[("STITCH_DEMO.Returns", fmv)] == ["Channel"]
    assert _ins(plan, 3)["dimensions"] == f"{fmv}.Channel"                  # grouping column on the shared list
    (f,) = plan["dashboard_filters"]
    assert f["field"] == f"{fmv}.Channel"                                    # the slicer too
    assert any(n.startswith("slicer Sales[Channel] reaches Returns through") and "compare one number" in n
               for n in _ins(plan, 2)["notes"])
    assert plan["filter_reach"]["after"] == []


def test_every_data_insight_has_a_base(plan):
    for i in plan["insights"]:
        if i["pbi_visual"] != "slicer":
            assert i["base_table"] or all(b["fact"] for b in i["base_fields"]), i["id"]


def test_the_build_plan_shows_the_base_field_per_measure(tmp_path):
    """Incorta Insights in the build-plan workbook: the Base table cell lists the Base Field of each measure."""
    from openpyxl import load_workbook
    from pbi_insights.pipeline import run
    path = tmp_path / "stitch.pbit"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("DataModelSchema", json.dumps(tmsl()).encode("utf-16-le"))
        z.writestr("Report/Layout", json.dumps(layout()).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    run(path, tmp_path / "out", Options(incorta=True, incorta_check=False), lambda i, msg: None)
    bp = load_workbook(next((tmp_path / "out").rglob("*_incorta_build_plan.xlsx")), read_only=True)
    rows = list(bp["Incorta Insights"].iter_rows(values_only=True))
    head = next(r for r in rows if r and "Base table" in r)
    col = head.index("Base table")
    cells = [r[col] for r in rows[rows.index(head) + 1:] if r and r[col]]
    assert any(c.startswith("Base Field per measure: Sold -> ") and "Returned -> " in c for c in cells)
