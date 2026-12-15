"""The tab work in the app: pipeline.run(--incorta) on the synthetic nine-tab report of test_tabs.py.

One rule engine (plan.py homes = tabs.py homes), the "Classify tabs" step, the Incorta Tabs / Schema Prereqs sheets,
the tabs/ folder of the package, and the flag columns of the key-only TREATAS on Sales' source MV (run in DuckDB).
"""
from __future__ import annotations

import json
import zipfile

import pytest
from openpyxl import load_workbook

from pbi_insights.incorta.plan import flag_sql, run_order
from pbi_insights.pipeline import STEPS, Options, run
from test_tabs import _visual, layout, tmsl


def model_and_layout():
    """test_tabs' report plus a DAX calculated table SkuList read by a key-only TREATAS on a tenth tab, Listed."""
    m = tmsl()
    m["model"]["tables"].append({"name": "SkuList", "columns": [{"name": "SKU", "dataType": "string"}],
                                 "partitions": [{"name": "p", "source": {"type": "calculated",
                                                                         "expression": "DISTINCT(Budget[SKU])"}}]})
    sales = next(t for t in m["model"]["tables"] if t["name"] == "Sales")
    sales["measures"].append({"name": "Listed Sales",
                              "expression": "CALCULATE([Total Sales], TREATAS(VALUES(SkuList[SKU]), Sales[SKU]))"})
    sales["measures"].append({"name": "Listed SKUs", "expression": "COUNTROWS(SkuList)"})
    lay = layout()
    lay["sections"].append({"name": "s9", "displayName": "Listed", "ordinal": 9, "width": 1280, "height": 720,
                            "filters": "[]", "config": "{}",
                            "visualContainers": [_visual(1, "card", {"Values": [("Sales", "Listed Sales", "Measure")]}),
                                                 _visual(2, "card", {"Values": [("Sales", "Listed SKUs", "Measure")]},
                                                         220)]})
    return m, lay


@pytest.fixture(scope="module")
def result(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("incorta_tabs")
    path = tmp / "nine_tabs.pbit"
    with zipfile.ZipFile(path, "w") as z:
        m, lay = model_and_layout()
        z.writestr("DataModelSchema", json.dumps(m).encode("utf-16-le"))
        z.writestr("Report/Layout", json.dumps(lay).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    said = []
    res = run(path, tmp / "out", Options(incorta=True, incorta_check=False), lambda i, msg: said.append((i, msg)))
    return res, said, tmp / "out"


def test_classify_tabs_is_its_own_step(result):
    _res, said, _out = result
    assert STEPS[7:] == ["Plan the Incorta build", "Classify tabs", "Business meaning", "Write workbook"]
    msgs = [m for _i, m in said]
    assert (8, "Classifying tabs for Incorta") in said
    assert msgs.index("Classifying tabs for Incorta") < msgs.index("Writing the Incorta build package")
    assert said[-1][0] == len(STEPS) - 1


def test_plan_and_tabs_give_the_same_home(result):
    res, _said, _out = result
    plan = res.data["incorta"]
    from pbi_insights.analyze.incorta_homes import later
    tab_homes: dict = {}                     # the latest home over the tabs (a tab context can move it later)
    for t in plan["tab_closure"]["tabs"]:
        for m in t["measures"]:
            if m["kind"] == "measure":
                tab_homes[m["name"]] = later(tab_homes.get(m["name"], m["tab_home"]), m["tab_home"])
    plan_homes = {m["measure"]: m["home"] for m in plan["measures"]}
    assert tab_homes and set(tab_homes) <= set(plan_homes)
    assert {n: plan_homes[n] for n in tab_homes} == tab_homes
    assert plan_homes["Avg per Category"] == "result_set" and plan_homes["Share"] == "level_based"
    # Plan vs Actual: Attainment = DIVIDE(Sales, Budget) aggregates two facts in one measure pill (one Base Field),
    # so the insight is based on the stacked fact MV of Sales and Budget; the tab stays direct
    assert plan["summary"]["tab_classes"] == {"static": 1, "direct": 7, "result-set": 1, "tab-mv": 1}
    pva = next(i for i in plan["insights"] if i["tab"] == "Plan vs Actual")
    assert pva["base_table"].endswith("_STACK_MV") and pva["tab_class"] == "direct"


def test_flag_columns_in_the_source_mv(result):
    res, _said, _out = result
    plan = res.data["incorta"]
    flags = {f["column"]: f for f in plan["flags"]}
    assert set(flags) == {"in_budget_keys", "in_budget_scope", "in_skulist_keys"}
    mv = next(m for m in plan["mvs"] if m.get("flags"))
    assert mv["pbi_table"] == "Sales" and mv["kind"] == "Source MV (flag columns)"
    assert "CASE WHEN EXISTS (SELECT 1 FROM" in mv["sql"] and "THEN 1 ELSE 0 END AS in_budget_keys" in mv["sql"]
    assert flags["in_budget_keys"]["reads"].endswith(".Budget")                       # a physical table: no order
    calc_mv = flags["in_skulist_keys"]["reads"].split(".")[-1]                         # a calculated table: its MV
    names = [m["name"] for m in plan["mvs"]]
    assert mv["after"] == [calc_mv] and names.index(calc_mv) < names.index(mv["name"])   # X's MV first
    assert plan["names"]["objects"]["Sales"] == mv["name"]                             # insights read the flags MV
    bs = next(m for m in plan["measures"] if m["measure"] == "Budgeted Sales")
    assert any("in_budget_keys = 1" in f and ".Amount, 0))" in f for f in bs["flag_formulas"])
    ins = next(i for i in plan["insights"] if i["tab"] == "Budgeted")
    assert ins["formulas"][0]["formula"].startswith("sum(if(") and "in_budget_keys = 1" in ins["formulas"][0]["formula"]
    steps = plan["build_steps"]
    i_calc = next(i for i, s in enumerate(steps) if f".{calc_mv}:" in s)
    i_sales = next(i for i, s in enumerate(steps) if mv["name"] in s and "flag column" in s)
    assert i_calc < i_sales and f"runs after {calc_mv}" in steps[i_sales]


def test_sheets_and_tabs_folder(result):
    res, _said, out = result
    folder = next(out.glob("*_incorta"))
    assert (folder / "tabs" / "tab-closure.json").is_file()
    assert (folder / "tabs" / "budgeted-by-category" / "brief.md").is_file()
    with zipfile.ZipFile(res.incorta_zip) as z:
        assert "tabs/tab-closure.json" in z.namelist() and "tabs/overview/brief.md" in z.namelist()
    bp = load_workbook(next(folder.glob("*_incorta_workbook.xlsx")), read_only=True)
    for name in ("Incorta Tabs", "Schema Prereqs"):
        assert name in bp.sheetnames
    prereqs = list(bp["Schema Prereqs"].iter_rows(values_only=True))
    types = sorted(r[0] for r in prereqs[1:])
    assert types == ["calc_table_mv", "key_flag", "key_flag", "scope_flag", "source_mv"]   # deduplicated report-wide
    key = next(r for r in prereqs if r[0] == "key_flag" and "SkuList" in r[1])
    assert key[3].endswith(".in_skulist_keys") and key[7].endswith(key[3].split(".")[0])   # X's MV -> Y's MV
    assert " -> " in key[7]
    tabs = {r[0]: r for r in bp["Incorta Tabs"].iter_rows(values_only=True)}
    assert tabs["Totals"][1] == "tab-mv" and "no_shared_dimension" in tabs["Totals"][5]
    overview = {r[0]: r[1] for r in bp["Overview"].iter_rows(values_only=True) if r[0]}
    assert overview["Tabs by Incorta class"] == "static 1, direct 7, result-set 1, tab-mv 1"
    assert "result_set 1" in overview["Measures by home"]
    insights = list(bp["Incorta Insights"].iter_rows(values_only=True))
    head = insights[0]
    rs = next(r for r in insights if r[head.index("Tab")] == "Per Category")
    assert rs[head.index("Tab class")] == "result-set"
    assert rs[head.index("Result set")] == "group by (none); measures [Avg per Category]"
    mix = [r for r in insights if r[head.index("Tab")] == "Mix"]
    assert any("Check: " in (r[head.index("Notes")] or "") for r in mix)
    wb = load_workbook(res.workbook, read_only=True)
    assert tabs["By Category"][1] == "direct"                    # the class is in the Incorta Workbook only
    head = next(wb["Tabs"].iter_rows(values_only=True))
    assert "Incorta class" not in head and "Why MV" not in head
    assert "Incorta Tabs" not in wb.sheetnames and "Schema Prereqs" not in wb.sheetnames   # Incorta Workbook


def test_flag_sql_runs_in_duckdb():
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect()
    con.execute("CREATE SCHEMA s")
    con.execute("CREATE TABLE s.budget_mv AS SELECT * FROM (VALUES ('A', 1), ('B', 2)) t(SKU, ProductID)")
    con.execute("CREATE TABLE s.sales AS SELECT * FROM (VALUES ('A', 1, 10.0), ('A', 2, 5.0), ('C', 1, 7.0)) "
                "t(SKU, ProductID, Amount)")
    inner = "WITH base AS (SELECT * FROM s.sales) SELECT * FROM base"          # a Power Query MV with its CTEs
    sql = flag_sql(inner + ";", [
        "CASE WHEN EXISTS (SELECT 1 FROM s.budget_mv x WHERE x.SKU = b.SKU) THEN 1 ELSE 0 END AS in_budget_keys",
        "CASE WHEN EXISTS (SELECT 1 FROM s.budget_mv x WHERE x.SKU = b.SKU AND x.ProductID = b.ProductID) "
        "THEN 1 ELSE 0 END AS in_budget_scope"])
    got = con.execute(sql + " ORDER BY SKU, ProductID").fetchall()
    assert got == [("A", 1, 10.0, 1, 1), ("A", 2, 5.0, 1, 0), ("C", 1, 7.0, 0, 0)]
    total = con.execute(f"SELECT sum(CASE WHEN in_budget_keys = 1 THEN Amount ELSE 0 END) FROM ({sql})").fetchone()
    assert total == (15.0,)


def test_run_order_puts_x_before_y():
    mvs = [{"name": "Y_MV", "after": ["X_MV"]}, {"name": "Z_MV"}, {"name": "X_MV"}]
    assert [m["name"] for m in run_order(mvs)] == ["Z_MV", "X_MV", "Y_MV"]


def test_a_calculated_table_is_a_prerequisite_not_a_home(result):
    """COUNTROWS(SkuList) keeps its own home; SkuList (a DAX calculated table) is a calc_table_mv prerequisite."""
    res, _said, _out = result
    plan = res.data["incorta"]
    assert next(m for m in plan["measures"] if m["measure"] == "Listed SKUs")["home"] == "insight_formula"
    tab = next(t for t in plan["tab_closure"]["tabs"] if t["name"] == "Listed")
    calc = [p for p in tab["schema_prereqs"] if p["type"] == "calc_table_mv"]
    assert [p["tables"] for p in calc] == [["SkuList"]] and "Listed SKUs" in calc[0]["measures"]
