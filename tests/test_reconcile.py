"""Reconcile: Power BI truth (SUMMARIZECOLUMNS through the modeling MCP server, saved as CSV) vs the Incorta build
emulated in DuckDB on the saved rows. A dict model (TMSL), fake truth CSVs and a fake MCP client."""
from __future__ import annotations

import json
import zipfile

import pytest

from pbi_insights.analyze.ir import Agg, Bin, Col, InList, Lit, Un
from pbi_insights.analyze.querygen import FilterSpec
from pbi_insights.incorta.plan import IncortaPlanner, classify_tabs
from pbi_insights.pipeline import Options, analyze
from pbi_insights.reconcile import run_reconcile
from pbi_insights.reconcile.compare import compare, norm_key, worst
from pbi_insights.reconcile.formula import Compiler, NotRun, parse
from pbi_insights.reconcile.truth import NOT_CONNECTED, dax_filter, dax_query

pd = pytest.importorskip("pandas")
pytest.importorskip("duckdb")

MEASURES = {"Total": "SUM(Sales[Amount])", "Units": "SUM(Sales[Qty])",
            "Big": "CALCULATE(SUM(Sales[Amount]), Sales[Qty] > 1)"}
COLS = {"Sales": [("Store", "string"), ("Amount", "double"), ("Qty", "int64")],
        "Store": [("Store", "string"), ("Region", "string")],
        "Promo": [("Code", "string")]}
RELS = [("Sales", "Store", "Store", "Store")]


def _m(table):
    return ["let", f'    Source = Sql.Database("srv", "db", [Query="select * from dbo.{table}"])', "in", "    Source"]


def tmsl() -> dict:
    tables = [{"name": t, "columns": [{"name": c, "dataType": d, "sourceColumn": c} for c, d in cs],
               "partitions": [{"name": "p", "source": {"type": "m", "expression": _m(t)}}],
               "measures": [{"name": k, "expression": v} for k, v in MEASURES.items()] if t == "Sales" else []}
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
    return {"sections": [{"name": "s0", "displayName": "Overview", "ordinal": 0, "width": 1280, "height": 720,
                          "filters": "[]", "config": "{}", "visualContainers": [
                              _visual(1, "slicer", [("Store", "Region", C)]),
                              _visual(2, "slicer", [("Promo", "Code", C)], 100),
                              _visual(3, "tableEx", [("Store", "Store", C), ("Sales", "Total", M),
                                                     ("Sales", "Units", M), ("Sales", "Big", M)], 310),
                              _visual(4, "tableEx", [("Store", "Store", C), ("Sales", "Total", M),
                                                     ("Sales", "Units", M)], 620)]}]}


FRAMES = {
    "Sales": {"Store": ["S1", "S1", "S2", "S3", "S4"], "Amount": [10.0, 5.5, 7.25, 3.0, None],
              "Qty": [2, 1, 3, 1, None]},
    "Store": {"Store": ["S1", "S2", "S3", "S4", "S5"], "Region": ["East", "East", "West", "West", "West"]},
    "Promo": {"Code": ["P1", "P2"]}}


def frames():
    return {t: pd.DataFrame(v) for t, v in FRAMES.items()}


# what Power BI answers: S4 has only blanks (dropped), S3 has no Qty > 1 (Big blank)
TRUTH = {"none": [("S1", 15.5, 3, 10.0), ("S2", 7.25, 3, 7.25), ("S3", 3.0, 1, None)],
         "Store_Region": [("S1", 15.5, 3, 10.0), ("S2", 7.25, 3, 7.25)],
         "Promo_Code": [("S1", 15.5, 3, 10.0), ("S2", 7.25, 3, 7.25), ("S3", 3.0, 1, None)]}
VARIANTS = {"Overview": {"Store_Region": {"table": "Store", "column": "Region", "value": "East"},
                         "Promo_Code": {"table": "Promo", "column": "Code", "value": "P1"}}}
HEADER = ["Store[Store]", "Total", "Units", "Big"]
TRUTH4 = {k: [r[:3] for r in v] for k, v in TRUTH.items()}           # OV-04: the same without Big


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    path = tmp_path_factory.mktemp("rec") / "rec.pbit"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("DataModelSchema", json.dumps(tmsl()).encode("utf-16-le"))
        z.writestr("Report/Layout", json.dumps(layout()).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    data = analyze(path, Options())
    return data


def _plan(data):
    plan = IncortaPlanner(data, report_name="Rec Demo").build()
    classify_tabs(plan)
    return plan


def _table(plan):
    return next(i for i in plan["insights"] if i["id"] == "OV-03")


def _write_truth(out, truth, truth4=None):
    from pbi_insights.reconcile.compare import write_csv
    d = out / "rec_truth"
    d.mkdir(parents=True, exist_ok=True)
    (d / "_variants.json").write_text(json.dumps(VARIANTS), encoding="utf-8")
    for vname, rows in truth.items():
        write_csv(d / f"OV-03__{vname}.csv", HEADER, rows)
    for vname, rows in (truth4 or {}).items():
        write_csv(d / f"OV-04__{vname}.csv", HEADER[:3], rows)


def _run(data, tmp_path, truth, insight="OV-03", truth4=None):
    plan = _plan(data)
    _write_truth(tmp_path, truth, truth4)
    run_reconcile(plan, data, tmp_path, "rec", mode="saved", frames=frames())
    rows = {r["variant"]: r for r in plan["reconciliation"] if r["insight"] == insight}
    return plan, rows


def test_an_extra_all_blank_row(built, tmp_path):
    """S4 has only blank values: Power BI hides the row, Incorta shows a row of NULLs."""
    plan, rows = _run(built, tmp_path, {}, "OV-04", TRUTH4)
    assert rows["none"]["result"] == "Extra rows in Incorta (1)", rows["none"]
    assert rows["none"]["rows_truth"] == 3 and rows["none"]["rows_incorta"] == 4 and rows["none"]["keys"] == "s4"
    assert rows["Store_Region"]["result"] == "Match"
    i4 = next(i for i in plan["insights"] if i["id"] == "OV-04")
    assert i4["reconciled"] == "Extra rows in Incorta (1)"


def test_blank_shown_as_zero(built, tmp_path):
    """Big = sum(if(Qty > 1, Amount, 0)) in Incorta: 0 where Power BI shows blank (S3), and a row of 0 / NULL where
    Power BI shows none (S4)."""
    plan, rows = _run(built, tmp_path, TRUTH, truth4=TRUTH4)
    assert rows["none"]["result"] == "Match (blank shown as 0: 2 rows)", rows["none"]
    assert rows["Store_Region"]["result"] == "Match"
    assert _table(plan)["reconciled"] == "Match (blank shown as 0: 2 rows)"
    assert plan["summary"]["reconciled"] == {"Match (blank shown as 0)": 1, "Extra rows in Incorta": 1}
    c = compare(1, [("S3", 3.0, 1, None)], [("S3", 3.0, 1, 0.0)])
    assert c["result"] == "Match (blank shown as 0: 1 rows)" and c["blank0"] == 1


def test_one_cent_is_within_tolerance_more_is_not(built, tmp_path):
    t = {"Store_Region": [("S1", 15.51, 3, 10.0), ("S2", 7.25, 3, 7.25)]}
    _, rows = _run(built, tmp_path, t)
    assert rows["Store_Region"]["result"] == "Match"
    t = {"Store_Region": [("S1", 15.52, 3, 10.0), ("S2", 7.25, 3, 7.25)]}
    plan, rows = _run(built, tmp_path, t)
    assert rows["Store_Region"]["result"] == "Differs (1 rows)" and rows["Store_Region"]["keys"] == "s1"
    assert _table(plan)["reconciled"].startswith("Differs")          # the worst variant
    assert rows["none"]["result"].startswith("Not run: no saved Power BI truth")


def test_missing_row(built, tmp_path):
    t = {"Store_Region": [("S1", 15.5, 3, 10.0), ("S2", 7.25, 3, 7.25), ("S9", 1.0, 1, None)]}
    _, rows = _run(built, tmp_path, t)
    assert rows["Store_Region"]["result"] == "Missing rows (1)" and rows["Store_Region"]["keys"] == "s9"


def test_ignore_filter_variant_matches_when_power_bi_ignores_it_too(built, tmp_path):
    """Promo is not related to Sales: Power BI's numbers do not move with the Promo slicer and Incorta ignores a
    filter that does not reach the base. Without S4's blank row (Power BI shows nothing there) both agree."""
    plan = _plan(built)
    _write_truth(tmp_path, TRUTH, TRUTH4)
    fr = frames()
    fr["Sales"] = fr["Sales"][fr["Sales"]["Store"] != "S4"]
    run_reconcile(plan, built, tmp_path, "rec", mode="saved", frames=fr)
    rows = {r["variant"]: r for r in plan["reconciliation"] if r["insight"] == "OV-04"}
    assert rows["Promo_Code"]["result"] == "Match" and "does not reach" in rows["Promo_Code"]["notes"]
    assert rows["none"]["result"] == "Match"
    assert next(i for i in plan["insights"] if i["id"] == "OV-04")["reconciled"] == "Match"


class FakeMcp:
    """Answers like the Power BI modeling MCP server: ListLocalInstances, Connect, Execute."""

    def __init__(self, title="rec", answers=None):
        self.title, self.answers, self.queries = title, answers or {}, []

    def call(self, tool, request):
        op = request["operation"]
        if op == "ListLocalInstances":
            return {"data": [{"parentWindowTitle": self.title, "connectionString": "data source=localhost:1"}]}
        if op == "Connect":
            return {"data": "PBIDesktop-rec-1"}
        q = request["query"]
        self.queries.append(q)
        assert request["connectionName"] == "PBIDesktop-rec-1"
        if q.startswith("EVALUATE TOPN"):
            return {"data": {"columns": [{"name": "x"}], "rows": [{"x": "East" if "Region" in q else "P1"}]}}
        rows = TRUTH["Store_Region"] if "TREATAS({\"East\"}" in q else TRUTH["none"]
        cols = ["Store[Store]", "[Total]", "[Units]", "[Big]"]
        if '"Big"' not in q:
            rows, cols = [r[:3] for r in rows], cols[:3]
        return {"data": {"columns": [{"name": c} for c in cols], "rows": [dict(zip(cols, r)) for r in rows]}}


def test_truth_from_desktop_writes_the_csvs(built, tmp_path):
    plan = _plan(built)
    fake = FakeMcp()
    run_reconcile(plan, built, tmp_path, "rec", mode="desktop", frames=frames(), client=fake)
    rows = {r["variant"]: r for r in plan["reconciliation"]}
    assert rows["Store_Region"]["result"] == "Match"
    assert (tmp_path / "rec_truth" / "OV-03__Store_Region.csv").exists()
    assert json.loads((tmp_path / "rec_truth" / "_variants.json").read_text())["Overview"]["Store_Region"]["value"] \
        == "East"
    q = next(q for q in fake.queries if "TREATAS" in q and "East" in q)
    assert q.startswith("EVALUATE\nSUMMARIZECOLUMNS(") and "'Store'[Store]" in q and '"Total", [Total]' in q


def test_desktop_not_connected_is_not_run(built, tmp_path):
    plan = _plan(built)
    run_reconcile(plan, built, tmp_path, "rec", mode="desktop", frames=frames(), client=FakeMcp(title="other"))
    assert _table(plan)["reconciled"] == NOT_CONNECTED
    assert [(r["insight"], r["variant"]) for r in plan["reconciliation"]] == [("OV-03", "none"), ("OV-04", "none")]
    assert plan["summary"]["reconciled"] == {"Not run": 2}


def test_summary_carries_counts_only(built, tmp_path):
    plan, _ = _run(built, tmp_path, TRUTH)
    text = json.dumps(plan["summary"]["reconciled"])
    assert "S1" not in text and "East" not in text


# ---- pieces ----------------------------------------------------------------------------------------------------
def test_dax_query_and_filters():
    from pbi_insights.analyze.querygen import Dim, MeasureSpec
    vp = {"dims": [Dim("Store", "Store", "Store")], "measures": [MeasureSpec("Total", "total", None)],
          "filters": [FilterSpec("Store", "Region", InList(Col("Store", "Region"), (Lit("East"), Lit("O'Hara"))),
                                 "Visual: x"),
                      FilterSpec("Store", "Region", Bin("=", Col("Store", "Region"), Lit("East")), "Slicer: x")]}
    q = dax_query(vp, {"Total"}, {"table": "Promo", "column": "Code", "value": "P1"})
    assert "FILTER(ALL('Store'[Region]), ('Store'[Region] IN {\"East\", \"O'Hara\"}))" in q
    assert "Slicer" not in q and q.count("FILTER(") == 1                 # saved slicer selections are left out
    assert "TREATAS({\"P1\"}, 'Promo'[Code])" in q and '"Total", [Total]' in q
    f = FilterSpec("Store", "Region", Un("NOT", Bin("=", Col("Store", "Region"), Lit("East"))), "Page: x")
    assert dax_filter(f) == "FILTER(ALL('Store'[Region]), NOT(('Store'[Region] = \"East\")))"


def test_dax_query_labels_do_not_repeat_a_column_name():
    from pbi_insights.analyze.querygen import Dim, MeasureSpec
    vp = {"dims": [Dim("Store", "Name", "Name")], "filters": [],
          "measures": [MeasureSpec("Name", "name", Agg("MIN", Col("Store", "First Name"), "Store")),
                       MeasureSpec("Total", "total", None)]}
    q = dax_query(vp, {"Total"})
    assert q.count('"Name"') == 0 and q.count("'Store'[Name]") == 1      # the column appears once, unlabelled
    assert '"Name (2)", MIN(\'Store\'[First Name])' in q                 # the measure label is made unique
    assert '"Total", [Total]' in q                                       # a name that does not clash is kept


def test_formula_compiler():
    groups = ['j1."Store"']
    refs = {("S", "Sales", "Amount"): 'b."Amount"', ("S", "Sales", "Qty"): 'b."Qty"', ("S", "Store", "Store"): groups[0]}
    comp = Compiler(lambda p: refs[p], groups)
    assert comp(parse('sum(if(S.Sales.Qty > 1, S.Sales.Amount, 0))')) == \
        '''SUM((CASE WHEN (b."Qty" > 1) THEN b."Amount" ELSE 0 END))'''
    assert comp(parse("sum(S.Sales.Amount, groupBy())")) == 'SUM(SUM(b."Amount")) OVER ()'
    assert comp(parse("denseRank(groupBy(), orderBy(sum(S.Sales.Amount), false))")) == \
        'DENSE_RANK() OVER ( ORDER BY SUM(b."Amount") DESC NULLS LAST)'
    assert comp(parse("sum(S.Sales.Amount) / distinct(S.Store.Store)")) == \
        '(SUM(b."Amount") / NULLIF(COUNT(DISTINCT j1."Store"), 0))'
    with pytest.raises(NotRun, match="ago"):
        comp(parse("ago(sum(S.Sales.Amount), 1)"))
    with pytest.raises(NotRun):
        parse("(write it over OV_03_RS: the share)")


def test_compare_keys_and_worst():
    assert norm_key("2024-01-31T00:00:00") == norm_key(__import__("datetime").date(2024, 1, 31)) == "2024-01-31"
    assert norm_key(3.0) == norm_key("3") == "3" and norm_key("East") == norm_key("EAST")
    assert worst(["Match", "Missing rows (2)", "Not run: x"]) == "Missing rows (2)"
    assert worst(["Not run: x"]) == "Not run: x"


def test_workbook_reconciled_column_sheet_and_overview(built, tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    from pbi_insights.incorta.sheets import write_incorta_workbook
    plan, _ = _run(built, tmp_path, TRUTH, truth4=TRUTH4)
    path = write_incorta_workbook(plan, tmp_path / "plan.xlsx")
    wb = openpyxl.load_workbook(path)
    ins = wb["Incorta Insights"]
    head = [c.value for c in ins[1]]
    col = head.index("Reconciled")
    got = {r[0].value: r[col].value for r in ins.iter_rows(min_row=2)}
    assert got["OV-03"] == "Match (blank shown as 0: 2 rows)" and got["OV-04"] == "Extra rows in Incorta (1)"
    rec = wb["Reconciliation"]
    assert [c.value for c in rec[1]][:6] == ["Insight", "Tab", "Title", "Variant", "Dashboard filter", "Result"]
    assert rec.max_row == 1 + 6                                   # 2 insights x 3 variants
    over = {r[0].value: r[1].value for r in wb["Overview"].iter_rows()}
    assert over["Insights reconciled with Power BI"].startswith("Match (blank shown as 0) 1, Extra rows in Incorta 1")


def test_a_blank_card_is_a_match_not_an_extra_row():
    """No grouping column: SUM over no rows is one row of NULLs in SQL, no row in SUMMARIZECOLUMNS; both cards are
    blank. A card of 0 where Power BI is blank stays 'blank shown as 0'."""
    assert compare(0, [], [(None, None)])["result"] == "Match"
    assert compare(0, [], [(0.0, None)])["result"] == "Match (blank shown as 0: 1 rows)"
    assert compare(1, [], [("S4", None)])["result"] == "Extra rows in Incorta (1)"


def test_detail_names_the_measures_that_differ_and_those_on_missing_rows():
    c = compare(1, [("A", 1.0, 5.0), ("B", 2.0, 5.0), ("C", None, 5.0)], [("A", 1.0, 5.0), ("B", 3.0, 5.0)],
                ["Sales", "Benchmark"])
    assert c["result"] == "Differs (1 rows)" and c["missing"] == 1
    assert c["detail"] == "differs: Sales 1; non-blank on the 1 missing rows: Benchmark 1"


@pytest.mark.xfail(reason="ago() not yet emulated in reconcile; see docs/PATTERN_LIBRARY.md TODO")
def test_ago_inside_an_aggregate_says_so():
    comp = Compiler(lambda p: "b.x", [])
    with pytest.raises(NotRun, match=r"ago\(\) in an aggregate is not emulated"):
        comp(parse('sum(S.T.x, ago(S.D.Date, 1, "MONTH"))'))


# ---- the neutral reconcile (pbi_insights.validation) --------------------------------------------------------------
def test_reconcile_takes_any_emulator(built, tmp_path):
    """validation.run_reconcile works with any emulator (here one that returns fixed rows) and any truth source."""
    from pbi_insights.validation import run_reconcile as run_neutral
    from pbi_insights.validation.truth import SavedTruth

    class FixedRows:
        def run(self, insight, vp, slicer):
            rows = TRUTH["Store_Region"] if slicer else TRUTH["none"]
            return HEADER, list(rows), ["fixed rows"]

    plan = _plan(built)
    _write_truth(tmp_path, TRUTH, TRUTH4)
    run_neutral(plan, built, lambda plan, frames: FixedRows(), SavedTruth(tmp_path / "rec_truth"),
                accepted=lambda plan: {}, namer=str, frames={"Sales": frames()["Sales"]})
    rows = {r["variant"]: r for r in plan["reconciliation"] if r["insight"] == "OV-03"}
    assert rows["none"]["result"] == "Match" and rows["Store_Region"]["result"] == "Match"
    assert rows["none"]["notes"] == "fixed rows"
    assert plan["summary"]["reconcile_truth"] == "saved truth CSVs"


def test_desktop_truth_unavailable(tmp_path, monkeypatch):
    """Without a client and without PBI_CHECK_MCP_CMD there is no truth (no process starts); with a client that finds
    no window titled like the file, the reason says so."""
    from pbi_insights.validation import truth
    monkeypatch.delenv("PBI_CHECK_MCP_CMD", raising=False)
    with pytest.raises(truth.TruthUnavailable, match="PBI_CHECK_MCP_CMD"):
        truth.DesktopTruth(tmp_path, "rec").open()
    with pytest.raises(truth.TruthUnavailable, match="no Power BI Desktop window"):
        truth.DesktopTruth(tmp_path, "rec", FakeMcp(title="other")).open()


def test_truth_command_works_off_windows(tmp_path, monkeypatch):
    """The truth command (Power BI Desktop's MCP server or the offline oracle) is used on any OS."""
    import sys
    from pbi_insights.validation import truth
    started = []

    def fake_server(cmd, args):
        started.append((cmd, args))
        return FakeMcp()

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("PBI_CHECK_MCP_CMD", "fake-oracle")
    monkeypatch.setenv("PBI_CHECK_MCP_ARGS", "--folder x")
    monkeypatch.setattr(truth, "McpClient", fake_server)
    desktop = truth.DesktopTruth(tmp_path, "rec").open()
    assert started == [("fake-oracle", "--folder x")] and desktop.connection == "PBIDesktop-rec-1"
