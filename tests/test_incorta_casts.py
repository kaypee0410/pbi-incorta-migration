"""Changed Type casts: every Power Query type (not only dates) is cast in the MV SQL and listed in the Source Map.

A dict-built report: Orders from SQL with a Changed Type step (Whole number, Decimal number, Date, Text) and
calculated columns that need a table MV (a per-row aggregate), one of them reading a column the Changed Type step
leaves out (Discount: cast by its model type).
"""
from __future__ import annotations

import json
import re
import zipfile

import pytest

from pbi_insights.incorta.plan import build_plan
from pbi_insights.pipeline import Options, analyze

M = ["let",
     '    Source = Sql.Database("srv", "db", [Query="select * from dbo.Orders"]),',
     '    Typed = Table.TransformColumnTypes(Source, {{"Qty", Int64.Type}, {"Price", type number}, '
     '{"OrderDate", type date}, {"Name", type text}})',
     "in", "    Typed"]
CALC = {"Line Total": "Orders[Qty] * Orders[Price]",
        "Name Total": "CALCULATE(SUM(Orders[Price]), ALLEXCEPT(Orders, Orders[Name]))",
        "Net": "Orders[Price] - Orders[Discount]",
        "Order Year": "YEAR(Orders[OrderDate])"}


def tmsl(m: list[str] = M) -> dict:
    cols = [{"name": c, "dataType": t, "sourceColumn": c} for c, t in
            [("Name", "string"), ("Qty", "int64"), ("Price", "double"), ("Discount", "double"),
             ("OrderDate", "dateTime")]]
    cols += [{"name": c, "type": "calculated", "dataType": "double", "expression": e} for c, e in CALC.items()]
    return {"model": {"tables": [{"name": "Orders", "columns": cols,
                                  "partitions": [{"name": "p", "source": {"type": "m", "expression": m}}],
                                  "measures": [{"name": "Total", "expression": "SUM(Orders[Line Total])"}]}]}}


def layout() -> dict:
    props = [("Name", "Column")] + [(c, "Column") for c in CALC] + [("Total", "Measure")]
    selects = [{f"{kind}": {"Expression": {"SourceRef": {"Source": "o"}}, "Property": p},
                "Name": f"Orders.{p}"} for p, kind in props]
    cfg = {"name": "v1", "layouts": [{"position": {"x": 0, "y": 0, "width": 600, "height": 400}}],
           "singleVisual": {"visualType": "tableEx",
                            "projections": {"Values": [{"queryRef": f"Orders.{p}"} for p, _ in props]},
                            "prototypeQuery": {"Version": 2, "From": [{"Name": "o", "Entity": "Orders", "Type": 0}],
                                               "Select": selects}}}
    return {"sections": [{"name": "s0", "displayName": "Orders", "ordinal": 0, "width": 1280, "height": 720,
                          "filters": "[]", "config": "{}",
                          "visualContainers": [{"x": 0, "y": 0, "z": 1, "width": 600, "height": 400,
                                                "config": json.dumps(cfg), "filters": "[]"}]}]}


def _plan(folder, m=M):
    path = folder / "orders.pbit"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("DataModelSchema", json.dumps(tmsl(m)).encode("utf-16-le"))
        z.writestr("Report/Layout", json.dumps(layout()).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    return build_plan(analyze(path, Options()), report_name="Orders Demo", check_data=False)


@pytest.fixture(scope="module")
def plan(tmp_path_factory):
    return _plan(tmp_path_factory.mktemp("casts"))


def _casts(sql: str) -> dict:
    return {c: t for c, t in re.findall(r"CAST\((\w+) AS (\w+)\) AS \1", sql)}


def test_every_numeric_column_the_calculated_columns_read_is_cast(plan):
    mv = next(m for m in plan["mvs"] if m["pbi_table"] == "Orders" and m["kind"].startswith("Table MV"))
    casts = _casts(mv["sql"])
    assert casts == {"Name": "STRING", "Qty": "BIGINT", "Price": "DOUBLE", "OrderDate": "DATE",
                     "Discount": "DOUBLE"}
    read = {c for e in CALC.values() for c in re.findall(r"Orders\[(\w+)\]", e)}
    numeric = {"Qty", "Price", "Discount"}
    assert numeric & read == numeric and all(casts[c] in ("BIGINT", "DOUBLE") for c in numeric)


def test_casts_are_listed_in_the_source_map(plan):
    row = next(r for r in plan["source_map"] if r["pbi_table"] == "Orders")
    notes = " | ".join(row["notes"]) if isinstance(row["notes"], list) else row["notes"]
    assert "Changed Type types: Qty -> BIGINT, Price -> DOUBLE, OrderDate -> DATE, Name -> STRING" in notes
    assert re.search(r"casts in MV \w+: .*Discount -> DOUBLE.*\(Discount by the model type", notes)


def test_spark_types_of_power_query_types():
    from pbi_insights.incorta.plan import M_TYPE, SPARK_TYPE
    spark = {k: SPARK_TYPE[v] for k, v in M_TYPE.items()}
    assert spark["type number"] == spark["decimal.type"] == "DOUBLE"            # Decimal number
    assert spark["int64.type"] == "BIGINT"                                      # Whole number
    assert spark["type date"] == "DATE" and spark["type text"] == "STRING"


def test_data_file_tables_get_a_manual_check_for_column_types(plan, tmp_path):
    csv = ["let",
           '    Source = Csv.Document(File.Contents("C:/data/orders.csv"), [Delimiter=",", Encoding=65001]),',
           "    Headers = Table.PromoteHeaders(Source, [PromoteAllScalars=true]),",
           '    Typed = Table.TransformColumnTypes(Headers, {{"Qty", Int64.Type}, {"Price", type number}, '
           '{"OrderDate", type date}, {"Name", type text}})',
           "in", "    Typed"]
    p = _plan(tmp_path, csv)
    row = next(r for r in p["source_map"] if r["pbi_table"] == "Orders")
    assert "orders.csv" in (row.get("source") or "")
    mc = next(c for c in p["manual_checks"] if c["object"] == "Data files")
    assert ("after uploading the files, set the column types on the Incorta table as listed in the Source Map notes "
            "(Decimal number -> Double, Whole number -> Long, Date -> Date)") in mc["action"]
    assert "Orders" in mc["issue"] and mc["risk"] == "Medium"
    assert not any(c["object"] == "Data files" for c in plan["manual_checks"])     # a SQL source: no data files
