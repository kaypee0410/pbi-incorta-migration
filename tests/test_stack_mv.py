"""Stacked fact MV: a measure that combines facts (Total Inventory = SUM(Inv[Amount]) + SUM(Git[Value])) gets one
base in Incorta, <F1>_<F2>..._STACK_MV: the facts' rows UNION ALL with Source_Fact, the keys to the shared
dimensions, <F>_<col> parts (0 on the other facts' rows) and the other columns the measures read (NULL there).

- one stack per set of facts, reused by every tab that needs it; joins to each shared dimension;
- each fact part is sum(<F>_<col>), counts / distinct counts add Source_Fact = "<F>", the measure's expression
  combines them (DIVIDE keeps its blank-on-zero rule);
- a slicer on a column only one fact has, which Power BI does not apply to the other facts: High Manual Check;
  a grouping column like that: the tab MV;
- DuckDB: each measure on the stack = the per-fact results combined, by the shared keys.
"""
from __future__ import annotations

import json
import zipfile

import pytest

from pbi_insights.incorta.plan import IncortaPlanner, classify_tabs
from pbi_insights.pipeline import Options, analyze

MEASURES = {"Total Inventory": 'SUM(Inv[Amount]) + CALCULATE(SUM(Git[Value]), Git[Info] = "Open")',
            "DOI": "DIVIDE([Total Inventory], SUM(Cogs[Cogs]))",
            "Items": "COUNTROWS(Inv) + DISTINCTCOUNT(Git[PO])",
            "On Hand": "SUM(Inv[Amount])"}
COLS = {"Inv": [("Country", "string"), ("Brand", "string"), ("Status", "string"), ("Amount", "double")],
        "Git": [("Country", "string"), ("Brand", "string"), ("Info", "string"), ("PO", "string"),
                ("Value", "double")],
        "Cogs": [("Entity_Sales", "string"), ("Brand", "string"), ("Cogs", "double")],
        "Entity": [("Entity", "string"), ("Region", "string")],
        "Brand": [("Brand", "string"), ("Owner", "string")]}
RELS = [("Inv", "Country", "Entity", "Entity"), ("Git", "Country", "Entity", "Entity"),
        ("Cogs", "Entity_Sales", "Entity", "Entity"), ("Inv", "Brand", "Brand", "Brand"),
        ("Git", "Brand", "Brand", "Brand"), ("Cogs", "Brand", "Brand", "Brand")]


def _m(table):
    return ["let", f'    Source = Sql.Database("srv", "db", [Query="select * from dbo.{table}"])', "in", "    Source"]


def tmsl() -> dict:
    tables = [{"name": t, "columns": [{"name": c, "dataType": d, "sourceColumn": c} for c, d in cs],
               "partitions": [{"name": "p", "source": {"type": "m", "expression": _m(t)}}],
               "measures": [{"name": k, "expression": v} for k, v in MEASURES.items()] if t == "Inv" else []}
              for t, cs in COLS.items()]
    return {"model": {"tables": tables, "relationships": [
        {"name": f"r{i}", "fromTable": a, "fromColumn": b, "toTable": c, "toColumn": d}
        for i, (a, b, c, d) in enumerate(RELS)]}}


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

    def page(i, name, visuals):
        return {"name": f"s{i}", "displayName": name, "ordinal": i, "width": 1280, "height": 720, "filters": "[]",
                "config": "{}", "visualContainers": visuals}
    return {"sections": [
        page(0, "Inventory", [
            _visual(1, "slicer", [("Entity", "Region", C)]),
            _visual(2, "tableEx", [("Entity", "Region", C), ("Inv", "Total Inventory", M), ("Inv", "Items", M)],
                    310)]),
        page(1, "By Brand", [
            _visual(1, "tableEx", [("Brand", "Brand", C), ("Inv", "Total Inventory", M), ("Inv", "On Hand", M)])]),
        page(2, "Days", [
            _visual(1, "slicer", [("Inv", "Status", C)]),
            _visual(2, "tableEx", [("Brand", "Brand", C), ("Inv", "DOI", M)], 310)]),
        page(3, "By Status", [
            _visual(1, "tableEx", [("Inv", "Status", C), ("Inv", "Total Inventory", M)])]),
        page(4, "Region Status", [
            _visual(1, "tableEx", [("Entity", "Region", C), ("Inv", "Status", C), ("Inv", "Total Inventory", M)])])]}


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    path = tmp_path_factory.mktemp("stack") / "stack.pbit"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("DataModelSchema", json.dumps(tmsl()).encode("utf-16-le"))
        z.writestr("Report/Layout", json.dumps(layout()).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    pl = IncortaPlanner(analyze(path, Options()), report_name="Stack Demo")
    plan = pl.build()
    classify_tabs(plan)
    return pl, plan


@pytest.fixture(scope="module")
def plan(built):
    return built[1]


def _ins(plan, tab):
    return next(i for i in plan["insights"] if i["tab"] == tab and i["pbi_visual"] != "slicer")


def _mv(plan, name):
    return next(m for m in plan["mvs"] if m["name"] == name)


def test_one_stack_per_set_of_facts_reused_across_tabs(plan):
    stacks = {m["name"]: m for m in plan["mvs"] if m["kind"] == "Stacked fact MV"}
    assert set(stacks) == {"Git_Inv_STACK_MV", "Cogs_Git_Inv_STACK_MV"}
    inv, brand, days = _ins(plan, "Inventory"), _ins(plan, "By Brand"), _ins(plan, "Days")
    assert inv["base_table"] == brand["base_table"] == "STACK_DEMO.Git_Inv_STACK_MV"
    assert days["base_table"] == "STACK_DEMO.Cogs_Git_Inv_STACK_MV"
    assert stacks["Git_Inv_STACK_MV"]["serves"] == [inv["id"], brand["id"]]
    assert stacks["Git_Inv_STACK_MV"]["measures"] == ["Total Inventory", "Items"]
    assert not [d for d in plan["decisions"] if d["topic"] == "Base table"]
    assert {t["tab"]: t["class"] for t in plan["tabs"]}["Inventory"] != "tab-mv"


def test_the_stack_sql_unions_the_facts_with_parts_and_keys(plan):
    mv = _mv(plan, "Cogs_Git_Inv_STACK_MV")
    sql = mv["sql"]
    assert sql.count("UNION ALL") == 2 and "'Inv' AS Source_Fact" in sql and "'Cogs' AS Source_Fact" in sql
    cogs, git, inv = sql.split("UNION ALL")
    assert "Entity_Sales AS Entity" in cogs and "Country AS Entity" in inv and "Country AS Entity" in git
    assert "Amount AS Inv_Amount" in inv and "CAST(0 AS DOUBLE) AS Inv_Amount" in git
    assert "CAST(NULL AS STRING) AS Info" in inv and "Info" in git
    assert mv["reads"] == ["STACK_DEMO.Cogs", "STACK_DEMO.Git", "STACK_DEMO.Inv"]
    joins = {(j["child"], j["parent"]): (j["child_columns"], j["parent_columns"]) for j in plan["joins"]
             if j["child"] == "STACK_DEMO.Cogs_Git_Inv_STACK_MV"}
    assert joins[("STACK_DEMO.Cogs_Git_Inv_STACK_MV", "STACK_DEMO.Brand")] == (["Brand"], ["Brand"])


def test_measures_read_the_parts(plan):
    o = "STACK_DEMO.Git_Inv_STACK_MV"
    f = {x["measure"]: x["formula"] for x in _ins(plan, "Inventory")["formulas"]}
    assert f"sum({o}.Inv_Amount)" in f["Total Inventory"]
    assert f'sum(if({o}.Info = "Open", {o}.Git_Value, 0))' in f["Total Inventory"]
    assert f'sum(if(({o}.Source_Fact = "Inv"), 1, 0))' in f["Items"]
    assert f'distinct(if({o}.Source_Fact = "Git", {o}.PO, null))' in f["Items"]
    d = next(x["formula"] for x in _ins(plan, "Days")["formulas"] if x["measure"] == "DOI")
    assert d.startswith("if(or(isNull(sum(STACK_DEMO.Cogs_Git_Inv_STACK_MV.Cogs_Cogs)), "
                        "sum(STACK_DEMO.Cogs_Git_Inv_STACK_MV.Cogs_Cogs) = 0), null, ")
    assert _ins(plan, "Inventory")["measures"].endswith("(insight formulas over Git_Inv_STACK_MV)")


def test_a_slicer_only_one_fact_has_is_a_high_check(plan):
    days = _ins(plan, "Days")
    checks = [c for c in plan["manual_checks"] if c["object"].startswith("Cogs_Git_Inv_STACK_MV")]
    assert sorted(c["issue"] for c in checks) == [
        "the stack drops Cogs rows when Inv[Status] is filtered; Power BI keeps them",
        "the stack drops Git rows when Inv[Status] is filtered; Power BI keeps them"]
    assert all(c["risk"] == "High" and days["id"] in c["object"] for c in checks)
    (f,) = [f for f in plan["dashboard_filters"] if f["tab"] == "Days"]
    assert f["field"] == "STACK_DEMO.Inv_Status_Filter_MV.Status"          # the stack and Inv share the list


def test_a_grouping_column_only_one_fact_has_needs_the_tab_mv(plan):
    """Inv[Status] groups the rows: Power BI repeats Git's total on every Status row, the stack would drop Git's
    rows (no Status there): the tab MV. Alone on its tab, the facts share no dimension used there (tab analysis)."""
    i = _ins(plan, "Region Status")
    assert i["base_table"] == "STACK_DEMO.REGION_STATUS_TAB_MV" and i["tab_class"] == "tab-mv"
    assert any("Inv[Status] groups the insight but the stack cannot apply it to Git rows (they have no Status column; "
               "Power BI repeats Git's total on every row)" in n for n in i["notes"])
    alone = _ins(plan, "By Status")
    assert alone["base_table"] == "STACK_DEMO.BY_STATUS_TAB_MV" and alone["tab_class"] == "tab-mv"


def test_every_data_insight_has_a_base(plan):
    for i in plan["insights"]:
        if i["pbi_visual"] != "slicer":
            assert i["base_table"] or (i["base_fields"] and all(b["fact"] for b in i["base_fields"])), i["id"]


def _frames():
    pd = pytest.importorskip("pandas")
    inv = pd.DataFrame({"Country": ["SG", "SG", "MY", "AU", None], "Brand": ["A", "B", "A", "C", "A"],
                        "Status": ["Active", "Hold", "Active", "Active", "Active"],
                        "Amount": [10.0, 5.0, 7.0, 3.0, 1.0]})
    git = pd.DataFrame({"Country": ["SG", "MY", "MY", "NZ"], "Brand": ["A", "A", "B", "B"],
                        "Info": ["Open", "Open", None, "Open"], "PO": ["p1", "p2", "p2", "p3"],
                        "Value": [4.0, 6.0, 2.0, 8.0]})
    cogs = pd.DataFrame({"Entity_Sales": ["SG", "MY", "NZ"], "Brand": ["A", "A", "D"], "Cogs": [20.0, 0.0, 9.0]})
    return {"Inv": inv, "Git": git, "Cogs": cogs}


def test_duckdb_each_measure_on_the_stack_is_the_facts_combined(built):
    pytest.importorskip("duckdb")
    pl, plan = built
    res = {r["mv"]: r for r in pl.check_stacks(plan, _frames())}
    assert res["Git_Inv_STACK_MV"]["status"] == "Match" and res["Git_Inv_STACK_MV"]["values"] > 0
    assert res["Cogs_Git_Inv_STACK_MV"]["status"] == "Match" and res["Cogs_Git_Inv_STACK_MV"]["rows"] == 12
    assert _mv(plan, "Git_Inv_STACK_MV")["check"] == "Match"


def test_duckdb_check_finds_a_wrong_part(built):
    """A stack that reads the wrong column for a part differs from the facts: the check says so."""
    duckdb = pytest.importorskip("duckdb")
    import copy

    from pbi_insights.incorta.stack import check_stack
    pl, plan = built
    mv = copy.deepcopy(_mv(plan, "Git_Inv_STACK_MV"))
    part = next(c for c in mv["stack"]["columns"] if c["name"] == "Inv_Amount")
    part["from"]["Inv"] = "Amount * 2"
    con = duckdb.connect()
    measures = {mn: pl._mir(mn) for mn in mv["measures"]}
    assert check_stack(con, mv, measures, _frames(), "STACK_DEMO")["status"] == "Differs"
