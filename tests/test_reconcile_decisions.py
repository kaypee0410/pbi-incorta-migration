"""Never-blank measures and recorded decisions: a benchmark (CALCULATE + ALL(Store)) has a value for a store without
sales, so Power BI lists that store and the Incorta insight (based on Sales) does not. The rule writes a Decision Log
entry; a recorded choice (a) in decisions/<stem>.json makes that difference "Accepted difference (D#)", while any
other difference on the insight still counts."""
from __future__ import annotations

import json
import zipfile

import pytest

from pbi_insights.analyze.ir import Agg, Bin, BlankArith, Case, Col, Lit, Null, Rank, SafeDiv, Total
from pbi_insights.incorta.decisions import DECIDED, apply
from pbi_insights.incorta.neverblank import never_blank
from pbi_insights.incorta.plan import IncortaPlanner, classify_tabs
from pbi_insights.pipeline import Options, analyze
from pbi_insights.reconcile import run_reconcile
from pbi_insights.reconcile.compare import compare, write_csv

pd = pytest.importorskip("pandas")
pytest.importorskip("duckdb")

MEASURES = {"Total": "SUM(Sales[Amount])", "Bench": "CALCULATE(SUM(Sales[Amount]), ALL(Store))"}
COLS = {"Sales": [("Store", "string"), ("Amount", "double")], "Store": [("Store", "string"), ("Region", "string")]}
TOPIC = "Store rows without Sales rows (never-blank measures)"


def tmsl() -> dict:
    m = ["let", '    Source = Sql.Database("srv", "db", [Query="select 1"])', "in", "    Source"]
    tables = [{"name": t, "columns": [{"name": c, "dataType": d, "sourceColumn": c} for c, d in cs],
               "partitions": [{"name": "p", "source": {"type": "m", "expression": m}}],
               "measures": [{"name": k, "expression": v} for k, v in MEASURES.items()] if t == "Sales" else []}
              for t, cs in COLS.items()]
    return {"model": {"tables": tables, "relationships": [
        {"name": "r0", "fromTable": "Sales", "fromColumn": "Store", "toTable": "Store", "toColumn": "Store"}]}}


def layout() -> dict:
    items = [("Store", "Store", "Column"), ("Sales", "Total", "Measure"), ("Sales", "Bench", "Measure")]
    selects = [{k: {"Expression": {"SourceRef": {"Source": e.lower()}}, "Property": p}, "Name": f"{e}.{p}"}
               for e, p, k in items]
    cfg = {"name": "v1", "layouts": [{"position": {"x": 0, "y": 0, "width": 400, "height": 300}}],
           "singleVisual": {"visualType": "tableEx",
                            "projections": {"Values": [{"queryRef": f"{e}.{p}"} for e, p, _ in items]},
                            "prototypeQuery": {"Version": 2, "Select": selects,
                                               "From": [{"Name": t.lower(), "Entity": t, "Type": 0} for t in COLS]}}}
    vis = {"x": 0, "y": 0, "z": 1, "width": 400, "height": 300, "config": json.dumps(cfg), "filters": "[]"}
    return {"sections": [{"name": "s0", "displayName": "Stores", "ordinal": 0, "width": 1280, "height": 720,
                          "filters": "[]", "config": "{}", "visualContainers": [vis]}]}


def frames():
    return {"Sales": pd.DataFrame({"Store": ["S1", "S1", "S2"], "Amount": [4.0, 6.0, 15.0]}),
            "Store": pd.DataFrame({"Store": ["S1", "S2", "S3"], "Region": ["E", "E", "W"]})}


# Power BI: S3 has no sales, Bench (ALL(Store)) still 25 there
TRUTH = [("S1", 10.0, 25.0), ("S2", 15.0, 25.0), ("S3", None, 25.0)]


@pytest.fixture(scope="module")
def data(tmp_path_factory):
    path = tmp_path_factory.mktemp("nb") / "nb.pbit"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("DataModelSchema", json.dumps(tmsl()).encode("utf-16-le"))
        z.writestr("Report/Layout", json.dumps(layout()).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    return analyze(path, Options())


def _plan(data):
    plan = IncortaPlanner(data, report_name="nb").build()
    classify_tabs(plan)
    return plan


def _entry(plan):
    return next(d for d in plan["decisions"] if d["topic"] == TOPIC)


def _reconcile(data, tmp_path, truth, decided: bool):
    plan = _plan(data)
    path = tmp_path / "decisions" / "nb.json"
    if decided:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({TOPIC: {"choice": "a", "owner": "Owner", "date": "2026-12-05"}}),
                        encoding="utf-8")
    apply(plan, path)
    d = tmp_path / "nb_truth"
    d.mkdir(parents=True, exist_ok=True)
    (d / "_variants.json").write_text("{}", encoding="utf-8")
    write_csv(d / "ST-01__none.csv", ["Store[Store]", "Total", "Bench"], truth)
    run_reconcile(plan, data, tmp_path, "nb", mode="saved", frames=frames())
    ins = next(i for i in plan["insights"] if i["id"] == "ST-01")
    return plan, ins, plan["reconciliation"][0]


def test_the_rule_writes_one_decision_log_entry(data):
    plan = _plan(data)
    e = _entry(plan)
    assert e["status"] == "Proposed" and e["recommendation"] == "(a)"
    assert e["decision"].startswith("Incorta lists only Store values with Sales rows; Power BI also lists the ")
    assert "because [Bench] is never blank" in e["decision"] and e["decision"].endswith("Insights: ST-01.")
    assert e["options"] == ("(a) accept and document; (b) build the result set on the Store list instead of Sales "
                            "to copy Power BI")
    assert e["accepts"]["measures"] == ["Bench"] and e["accepts"]["insights"] == ["ST-01"]


def test_an_accepted_decision_turns_missing_rows_into_accepted_difference(data, tmp_path):
    plan, ins, row = _reconcile(data, tmp_path, TRUTH, decided=True)
    e = _entry(plan)
    assert e["status"] == DECIDED and e["owner"] == "Owner" and e["date"] == "2026-12-05" and e["choice"] == "a"
    assert row["result"] == f"Accepted difference ({e['id']})", row
    assert ins["reconciled"] == f"Accepted difference ({e['id']})"
    assert plan["summary"]["reconciled"] == {"Accepted difference": 1}


def test_an_unrelated_difference_on_the_same_insight_stays(data, tmp_path):
    truth = [("S1", 11.0, 25.0)] + TRUTH[1:]
    plan, ins, row = _reconcile(data, tmp_path, truth, decided=True)
    assert row["result"] == "Differs (1 rows)" and ins["reconciled"] == "Differs (1 rows)"
    assert "differs: Total 1" in row["notes"] and f"accepted ({_entry(plan)['id']}): 1 rows" in row["notes"]


def test_no_decisions_file_leaves_the_entry_proposed(data, tmp_path):
    plan, ins, row = _reconcile(data, tmp_path, TRUTH, decided=False)
    assert _entry(plan)["status"] == "Proposed" and "choice" not in _entry(plan)
    assert row["result"] == "Missing rows (1)" and "non-blank on the 1 missing rows: Bench 1" in row["notes"]


# ---- the rule on IR shapes ---------------------------------------------------------------------------------------
FACT = Agg("SUM", Col("Sales", "Amount"), "Sales")
FIXED = {("Store", "Store")}


def test_never_blank_shapes():
    assert never_blank(FACT, "Store", FIXED) is False
    assert never_blank(Total(FACT, tables=("Store",)), "Store", FIXED) is True
    assert never_blank(Total(FACT, tables=("Date",)), "Store", FIXED) is False          # Store still filters it
    assert never_blank(SafeDiv(FACT, Total(FACT, tables=("Store",))), "Store", FIXED) is False
    assert never_blank(BlankArith("-", SafeDiv(FACT, FACT), Total(FACT, tables=("Store",))), "Store", FIXED) is True
    hasone = Bin("=", Agg("COUNT", Col("Store", "Store"), "Store", distinct=True), Lit(1))
    assert never_blank(Case(((hasone, Rank(FACT, (Col("Store", "Store"),))),), Null()), "Store", FIXED) is True
    assert never_blank(Bin("*", FACT, Total(FACT, tables=("Store",))), "Store", FIXED) is False
    sel = Total(FACT, tables=("Store",), kind="ALLSELECTED")
    assert never_blank(sel, "Store", FIXED, grouping=FIXED) is True
    assert never_blank(sel, "Store", FIXED, grouping=set()) is False                    # a slicer stays applied


def test_rank_differences_on_zero_or_negative_rows_are_accepted():
    acc = {"id": "D9", "measures": ["Rank"], "ranks": {"Rank": "Sales"}}
    truth = [("A", 1.0, 50.0), ("B", 30000.0, -5.0)]
    cand = [("A", 1.0, 50.0), ("B", 2.0, -5.0)]
    assert compare(1, truth, cand, ["Rank", "Sales"], acc)["result"] == "Accepted difference (D9)"
    pos = [("A", 7.0, 50.0), ("B", 2.0, -5.0)]
    assert compare(1, truth, pos, ["Rank", "Sales"], acc)["result"] == "Differs (1 rows)"
