"""tools/dump_context.py on a tiny model built here (two tables, a measure chain, a measure cycle, a page filter,
a visual-level filter, a slicer saved with a selection, a DAX comment, an uppercase token). The model plants a marker string in each place that holds data or
secrets (an 'Enter data' row in the M, a literal in the native SQL, the RLS filter, the connection string) and
checks that none of them reaches the project map."""
from __future__ import annotations

import importlib.util
import json
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("dump_context", ROOT / "tools" / "dump_context.py")
dump_context = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dump_context)

ROW_MARK, SQL_MARK, RLS_MARK, CONN_MARK = "ROWMARK7731", "SQLMARK7732", "RLSMARK7733", "CONNMARK7734"

MEASURES = {                                   # Total Amount <- Avg Price <- Price KPI; Loop A <-> Loop B
    "Total Amount": "SUM(Orders[Amount])",
    "Avg Price": "DIVIDE([Total Amount], SUM(Orders[Qty]))",
    "Price KPI": "[Avg Price] * 2 -- doubled for the KPI",
    "Loop A": "[Loop B] + 1",
    "Loop B": "[Loop A] + 1",
}


def _cols(*spec):
    return [{"name": n, "dataType": t, "sourceColumn": n} for n, t in spec]


def tmsl() -> dict:
    orders_m = ["let", f'    Source = Sql.Database("srv01", "ShopDW", [Query="select * from dbo.FactOrders '
                       f"where Note <> '{SQL_MARK}'\"])", "in", "    Source"]
    branch_m = ["let", f'    Source = #table({{"BranchID", "Area"}}, {{{{1, "{ROW_MARK}"}}}})', "in", "    Source"]
    return {"model": {
        "tables": [
            {"name": "Orders", "columns": _cols(("BranchID", "int64"), ("Qty", "int64"), ("Amount", "double")),
             "partitions": [{"name": "p", "source": {"type": "m", "expression": orders_m}}],
             "measures": [{"name": k, "expression": v} for k, v in MEASURES.items()]},
            {"name": "Branch", "columns": _cols(("BranchID", "int64"), ("Area", "string"), ("Channel", "string")),
             "partitions": [{"name": "p", "source": {"type": "m", "expression": branch_m}}]},
        ],
        "relationships": [{"name": "r1", "fromTable": "Orders", "fromColumn": "BranchID", "toTable": "Branch",
                           "toColumn": "BranchID"}],
        "roles": [{"name": "Branch Managers", "modelPermission": "read",
                   "tablePermissions": [{"name": "Branch", "filterExpression": f'Branch[Area] = "{RLS_MARK}"'}]}],
        "dataSources": [{"name": "ds1", "connectionString": f"Data Source={CONN_MARK};Initial Catalog=ShopDW"}],
    }}


def _field(kind, entity, prop, alias=None):
    src = {"Source": alias} if alias else {"Entity": entity}
    return {kind: {"Expression": {"SourceRef": src}, "Property": prop}}


def layout() -> dict:
    page_filter = {"name": "pf", "type": "Categorical", "expression": _field("Column", "Branch", "Area"),
                   "filter": {"Version": 2, "From": [{"Name": "b", "Entity": "Branch", "Type": 0}],
                              "Where": [{"Condition": {"In": {
                                  "Expressions": [_field("Column", "Branch", "Area", "b")],
                                  "Values": [[{"Literal": {"Value": "'North'"}}]]}}}]}}
    visual_filter = {"name": "vf", "type": "Advanced", "expression": _field("Measure", "Orders", "Total Amount"),
                     "filter": {"Version": 2, "From": [{"Name": "o", "Entity": "Orders", "Type": 0}],
                                "Where": [{"Condition": {"Comparison": {
                                    "ComparisonKind": 1, "Left": _field("Measure", "Orders", "Total Amount", "o"),
                                    "Right": {"Literal": {"Value": "100L"}}}}}]}}
    froms = [{"Name": "b", "Entity": "Branch", "Type": 0}, {"Name": "o", "Entity": "Orders", "Type": 0}]
    selects = [{**_field("Column", "Branch", "Area", "b"), "Name": "Branch.Area"},
               {**_field("Measure", "Orders", "Price KPI", "o"), "Name": "Orders.Price KPI"}]
    cfg = {"name": "v1", "layouts": [{"position": {"x": 0, "y": 0, "width": 300, "height": 200}}],
           "singleVisual": {"visualType": "clusteredColumnChart",
                            "projections": {"Category": [{"queryRef": "Branch.Area", "active": True}],
                                            "Y": [{"queryRef": "Orders.Price KPI"}]},
                            "prototypeQuery": {"Version": 2, "From": froms, "Select": selects}}}
    container = {"x": 0, "y": 0, "z": 1, "width": 300, "height": 200, "config": json.dumps(cfg),
                 "filters": json.dumps([visual_filter])}
    slicer_selection = {"Version": 2, "From": [{"Name": "b", "Entity": "Branch", "Type": 0}],
                        "Where": [{"Condition": {"In": {"Expressions": [_field("Column", "Branch", "Channel", "b")],
                                                        "Values": [[{"Literal": {"Value": "'Online'"}}]]}}}]}
    slicer_cfg = {"name": "v2", "layouts": [{"position": {"x": 400, "y": 0, "width": 200, "height": 60}}],
                  "singleVisual": {"visualType": "slicer",
                                   "projections": {"Values": [{"queryRef": "Branch.Channel", "active": True}]},
                                   "prototypeQuery": {"Version": 2, "From": froms[:1], "Select": [
                                       {**_field("Column", "Branch", "Channel", "b"), "Name": "Branch.Channel"}]},
                                   "objects": {"data": [{"properties": {"mode": {"expr": {"Literal": {
                                                   "Value": "'Dropdown'"}}}}}],
                                               "general": [{"properties": {"filter": {"filter": slicer_selection}}}]}}}
    slicer = {"x": 400, "y": 0, "z": 2, "width": 200, "height": 60, "config": json.dumps(slicer_cfg), "filters": "[]"}
    return {"sections": [{"name": "s1", "displayName": "Summary", "ordinal": 0, "width": 1280, "height": 720,
                          "filters": json.dumps([page_filter]), "config": "{}",
                          "visualContainers": [container, slicer]}],
            "config": "{}", "filters": "[]"}


@pytest.fixture(scope="module")
def dumped(tmp_path_factory) -> tuple[dict, str]:
    tmp = tmp_path_factory.mktemp("dump")
    pbit = tmp / "shop.pbit"
    with zipfile.ZipFile(pbit, "w") as z:
        z.writestr("DataModelSchema", json.dumps(tmsl()).encode("utf-16-le"))
        z.writestr("Report/Layout", json.dumps(layout()).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    assert dump_context.main([str(pbit), "--out", str(tmp)]) == 0
    text = (tmp / "shop_project_map.json").read_text(encoding="utf-8")
    return json.loads(text), text


def _measure(out: dict, name: str) -> dict:
    return next(m for m in out["measures"] if m["name"] == name)


def test_tables_columns_and_sources(dumped):
    out, _ = dumped
    assert [t["name"] for t in out["tables"]] == ["Orders", "Branch"]
    orders = out["tables"][0]["power_query"]
    assert (orders["connector"], orders["server"], orders["database"]) == ("Sql.Database", "srv01", "ShopDW")
    assert orders["native_sql"] is True and "dbo.FactOrders" in orders["source_tables"]
    assert {(c["table"], c["name"]) for c in out["columns"]} >= {("Orders", "Amount"), ("Branch", "Area")}
    assert out["relationships"] == [{"from": "Orders[BranchID]", "to": "Branch[BranchID]",
                                     "cardinality": "many-to-one", "cross_filter": "Single", "active": True}]


def test_measures_used_direct_all_and_base_columns(dumped):
    out, _ = dumped
    kpi = _measure(out, "Price KPI")
    assert kpi["dax"] == "[Avg Price] * 2 -- doubled for the KPI"        # DAX comments are author notes: kept
    assert kpi["measures_used"] == ["Avg Price"]
    assert set(kpi["measures_used_all"]) == {"Avg Price", "Total Amount"}
    assert kpi["columns_used"] == []                                 # its own DAX names no column
    assert {"Orders[Amount]", "Orders[Qty]"} <= set(kpi["base_columns"])
    avg = _measure(out, "Avg Price")
    assert avg["measures_used"] == ["Total Amount"] and avg["columns_used"] == ["Orders[Qty]"]
    assert _measure(out, "Total Amount")["measures_used"] == []


def test_measure_order_and_cycles(dumped):
    order = dumped[0]["measure_order"]
    assert [(o["name"], o["level"]) for o in order["order"]] == [("Total Amount", 0), ("Avg Price", 1),
                                                                ("Price KPI", 2)]
    assert order["cycles"] == ["Loop A", "Loop B"]


def test_pages_visuals_and_filters(dumped):
    out, _ = dumped
    page = out["pages"][0]
    assert page["name"] == "Summary"
    assert page["filters"][0]["field"] == "Branch[Area]" and "North" in page["filters"][0]["condition"]
    visual = next(v for v in page["visuals"] if v["type"] == "clusteredColumnChart")
    assert visual["columns"] == ["Branch[Area]"]
    assert visual["measures"] == ["Price KPI", "Total Amount"]       # the visual filter's measure counts too
    vf = visual["filters"][0]
    assert vf["level"] == "Visual" and vf["field"] == "Orders[Total Amount]" and vf["field_kind"] == "Measure"
    assert "Total Amount" in vf["condition"] and "100" in vf["condition"]
    assert _measure(out, "Total Amount")["visuals"] == [visual["id"]]
    assert _measure(out, "Loop A")["visuals"] == []


def test_slicers(dumped):
    page = dumped[0]["pages"][0]
    [slicer] = page["slicers"]
    assert (slicer["field"], slicer["fields"], slicer["type"], slicer["mode"]) == (
        "Branch[Channel]", ["Branch[Channel]"], "slicer", "Dropdown")
    assert slicer["selection"] == "Branch[Channel] IN ('Online')"     # the condition text style of the filters
    chart = next(v for v in page["visuals"] if v["type"] == "clusteredColumnChart")
    assert chart["slicers_on_page"] == ["Branch[Channel]"]
    own = next(v for v in page["visuals"] if v["id"] == slicer["id"])
    assert own["slicers_on_page"] == []                               # a slicer does not filter itself


def test_candidates(dumped):
    cands = dumped[0]["candidates"]
    kpi = next(c for c in cands["uppercase_tokens"] if c["token"] == "KPI")
    assert "measure: Orders[Price KPI]" in kpi["places"]
    assert all(2 <= len(c["token"]) <= 6 and c["token"].isupper() for c in cands["uppercase_tokens"])
    amount = next(c for c in cands["word_parts"] if c["part"] == "Amount")
    assert {"column: Orders[Amount]", "measure: Orders[Total Amount]"} <= set(amount["places"])
    assert all(c["count"] >= 2 for c in cands["word_parts"])


def test_letters_joined_by_slash_or_ampersand_stay_whole():
    assert dump_context.WORD_PART.findall("NET O/S QTY(EUR)") == ["NET", "O/S", "QTY", "EUR"]
    assert dump_context.WORD_PART.findall("P&L Summary") == ["P&L", "Summary"]
    assert dump_context.WORD_PART.findall("Region&Area_Total") == ["Region", "Area", "Total"]   # words split as before
    out = {"tables": [{"name": "Ledger", "power_query": None}], "pages": [], "rls_roles": [],
           "columns": [{"table": "Ledger", "name": "NET O/S QTY", "folder": ""}],
           "measures": [{"table": "Ledger", "name": "P&L Margin", "folder": ""},
                        {"table": "Ledger", "name": "O/S Days", "folder": ""}]}
    upper = {c["token"]: c["places"] for c in dump_context.candidates(out)["uppercase_tokens"]}
    assert upper["O/S"] == ["column: Ledger[NET O/S QTY]", "measure: Ledger[O/S Days]"]
    assert upper["P&L"] == ["measure: Ledger[P&L Margin]"]
    assert "O" not in upper and "S" not in upper and "L" not in upper


def test_no_data_rows_m_text_rls_filters_or_connections(dumped):
    out, text = dumped
    assert out["rls_roles"] == ["Branch Managers"]
    for mark in (ROW_MARK, SQL_MARK, RLS_MARK, CONN_MARK):
        assert mark not in text
    for fragment in ("#table(", "Sql.Database(", "Data Source=", "filterExpression"):
        assert fragment not in text
