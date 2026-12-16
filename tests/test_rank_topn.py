"""Rank and Top N in the Incorta plan.

IF(HASONEVALUE(x), RANKX(...)) is a rank that is blank on totals (home rank, not a selector); RANKX(ALL(col)) in a
visual with other grouping columns ranks within them. A Top N share (DIVIDE(CALCULATE([m], TOPN(n, ALL(col), [m])),
CALCULATE([m], REMOVEFILTERS(T)))) is a result set grouped by the TOPN column with a rank, and an insight on it that
sums the rows with Rank <= n: Proposed.
"""
from __future__ import annotations

import json
import zipfile

import pytest

from pbi_insights.targets.incorta.tabs import tab_closure
from pbi_insights.incorta.plan import build_plan
from pbi_insights.pipeline import Options, analyze

MEASURES = {"Total": "SUM(Sales[Amount])",
            "Customer Rank": "IF(HASONEVALUE(Customer[Name]), RANKX(ALL(Customer[Name]), [Total], , DESC, DENSE))",
            "Top 2 Share": "VAR _t = TOPN(2, ALL(Customer[Name]), [Total]) RETURN "
                           "DIVIDE(CALCULATE([Total], _t), CALCULATE([Total], REMOVEFILTERS(Customer)))"}


def _m(table):
    return ["let", f'    Source = Sql.Database("srv", "db", [Query="select * from dbo.{table}"])', "in", "    Source"]


def tmsl() -> dict:
    cols = {"Sales": [("CustomerID", "int64"), ("Amount", "double")],
            "Customer": [("CustomerID", "int64"), ("Name", "string"), ("Type", "string")]}
    tables = [{"name": t, "columns": [{"name": c, "dataType": d, "sourceColumn": c} for c, d in cs],
               "partitions": [{"name": "p", "source": {"type": "m", "expression": _m(t)}}],
               "measures": [{"name": k, "expression": v} for k, v in MEASURES.items()] if t == "Sales" else []}
              for t, cs in cols.items()]
    return {"model": {"tables": tables, "relationships": [
        {"name": "r1", "fromTable": "Sales", "fromColumn": "CustomerID", "toTable": "Customer",
         "toColumn": "CustomerID"}]}}


def _visual(i, vtype, items, y=0):
    selects = [{kind: {"Expression": {"SourceRef": {"Source": ent[0].lower()}}, "Property": prop},
                "Name": f"{ent}.{prop}"} for ent, prop, kind in items]
    cfg = {"name": f"v{i}", "layouts": [{"position": {"x": 0, "y": y, "width": 400, "height": 300}}],
           "singleVisual": {"visualType": vtype,
                            "projections": {"Values": [{"queryRef": f"{e}.{p}"} for e, p, _ in items]},
                            "prototypeQuery": {"Version": 2, "Select": selects,
                                               "From": [{"Name": "s", "Entity": "Sales", "Type": 0},
                                                        {"Name": "c", "Entity": "Customer", "Type": 0}]}}}
    return {"x": 0, "y": y, "z": i, "width": 400, "height": 300, "config": json.dumps(cfg), "filters": "[]"}


def layout() -> dict:
    C, M = "Column", "Measure"

    def page(i, name, visuals):
        return {"name": f"s{i}", "displayName": name, "ordinal": i, "width": 1280, "height": 720, "filters": "[]",
                "config": "{}", "visualContainers": visuals}
    return {"sections": [
        page(0, "Ranks", [_visual(1, "tableEx", [("Customer", "Type", C), ("Customer", "Name", C),
                                                 ("Sales", "Total", M), ("Sales", "Customer Rank", M)])]),
        page(1, "Top", [_visual(1, "card", [("Sales", "Top 2 Share", M)])]),
        page(2, "Ranks by name", [_visual(1, "tableEx", [("Customer", "Name", C), ("Customer", "Type", C),
                                                         ("Sales", "Total", M), ("Sales", "Customer Rank", M)])]),
    ]}


@pytest.fixture(scope="module")
def data(tmp_path_factory):
    path = tmp_path_factory.mktemp("rank") / "rank.pbit"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("DataModelSchema", json.dumps(tmsl()).encode("utf-16-le"))
        z.writestr("Report/Layout", json.dumps(layout()).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    return analyze(path, Options())


@pytest.fixture(scope="module")
def plan(data):
    return build_plan(data, report_name="Rank Demo", check_data=False)


def test_hasonevalue_around_rankx_is_a_rank(data, plan):
    tabs = {t["name"]: t for t in tab_closure(data)["tabs"]}
    rank = next(m for m in tabs["Ranks"]["measures"] if m["name"] == "Customer Rank")
    assert (rank["home"], rank["rule"]) == ("rank", "rank") and "selector" not in rank["rules_matched"]
    assert "filter_removal" not in rank["rules_matched"]                 # ALL(col) is the ranked table
    assert any(c.endswith("ranks within Customer[Type] (rank(groupBy(...)) lists them)") for c in rank["checks"])
    row = next(m for m in plan["measures"] if m["measure"] == "Customer Rank")
    assert row["status"] == "Proposed" and row["home"] == "rank"
    ins = next(i for i in plan["insights"] if i["tab"] == "Ranks")
    f = next(x["formula"] for x in ins["formulas"] if x["measure"] == "Customer Rank")
    assert f == "denseRank(groupBy(RANK_DEMO.Customer.Type), orderBy(sum(RANK_DEMO.Sales.Amount), false))"


def test_top_n_share_is_a_result_set(plan):
    row = next(m for m in plan["measures"] if m["measure"] == "Top 2 Share")
    assert (row["home"], row["rule"], row["status"]) == ("result_set", "topn", "Proposed")
    assert row["placement"] == "Insight over a result set (Top N)"
    ins = next(i for i in plan["insights"] if i["tab"] == "Top")
    rs_name = ins["result_set_spec"]["rs"]
    assert ins["status"] == "Proposed"
    assert ins["result_set"].startswith(
        f"Result set {rs_name} (Top 2): group by Customer[Name]; columns Total = sum(RANK_DEMO.Sales.Amount); "
        f"Total_All = sum(RANK_DEMO.Sales.Amount, groupBy()); Rank = rank(groupBy(), "
        f"orderBy(sum(RANK_DEMO.Sales.Amount), false)); dashboard filters applied. Insight on {rs_name}: group by "
        f"(none); keep the rows with {rs_name}.Rank <= 2")
    (f,) = ins["formulas"]
    assert f["formula"] == (f"if(max({rs_name}.Total_All) != 0, sum(if({rs_name}.Rank <= 2, {rs_name}.Total, 0)) / "
                            f"max({rs_name}.Total_All), null)")


def test_top_n_share_on_the_result_set_matches_power_bi():
    """Simulate the result set in pandas: one row per customer with Total, Total_All (groupBy()) and Rank; the
    share of the rows with Rank <= 2 over max(Total_All) is Power BI's top-2 share."""
    pd = pytest.importorskip("pandas")
    sales = pd.DataFrame({"Name": ["a", "a", "b", "c", "d", "d"], "Amount": [5.0, 5.0, 30.0, 20.0, 1.0, 39.0]})
    rs = sales.groupby("Name", as_index=False)["Amount"].sum().rename(columns={"Amount": "Total"})
    rs["Total_All"] = rs["Total"].sum()
    rs["Rank"] = rs["Total"].rank(ascending=False, method="min")
    share = rs.loc[rs["Rank"] <= 2, "Total"].sum() / rs["Total_All"].max()
    assert share == (40.0 + 30.0) / 100.0


def test_rank_partition_columns_lead_the_insight(plan):
    """C3-13 shape: Power BI shows Name, Type; the rank partitions by Type (ALL(Name) keeps it filtered), and
    rank(groupBy(Type)) needs Type as a leading column, so Type moves first, with a note."""
    moved = next(i for i in plan["insights"] if i["tab"] == "Ranks by name")
    assert moved["dimensions"] == "Rank_Demo.Customer.Type, Rank_Demo.Customer.Name"
    assert moved["notes"][0] == ("column order changed from Power BI: Customer[Type] first, the rank's groupBy() "
                                 "needs the leading columns")
    kept = next(i for i in plan["insights"] if i["tab"] == "Ranks")                # already Type first
    assert not any(n.startswith("column order changed") for n in kept["notes"])
