"""Ignoring a dashboard filter (confirmed in practice): REMOVEFILTERS(T) with a slicer on T's columns is a result set
(ignore_filter); without one it stays level_based with no check. Measures that use it share the result set.

test_tabs' model (Share = DIVIDE([Total Sales], CALCULATE([Total Sales], REMOVEFILTERS(Product)))) plus Share Gap,
which uses Share, on three tabs: Product slicer, Region slicer, Product slicer on a visual grouped by Product.
"""
from __future__ import annotations

import json
import zipfile

import pytest

from pbi_insights.targets.incorta.homes import IncortaSettings
from pbi_insights.targets.incorta.tabs import tab_closure
from pbi_insights.incorta.plan import build_plan
from pbi_insights.pipeline import Options, analyze
from test_tabs import _visual, tmsl

M, C = "Measure", "Column"
REGION, CAT = ("Region", "Name", C), ("Product", "Category", C)
SHARE, GAP, SALES = ("Sales", "Share", M), ("Sales", "Share Gap", M), ("Sales", "Total Sales", M)


def _page(i, name, visuals):
    return {"name": f"s{i}", "displayName": name, "ordinal": i, "width": 1280, "height": 720, "filters": "[]",
            "config": "{}", "visualContainers": visuals}


def report() -> tuple[dict, dict]:
    m = tmsl()
    sales = next(t for t in m["model"]["tables"] if t["name"] == "Sales")
    sales["measures"].append({"name": "Share Gap", "expression": "[Share] - 0.5"})
    lay = {"sections": [
        _page(0, "Sliced", [_visual(1, "tableEx", {"Values": [REGION, SALES, SHARE, GAP]}),
                            _visual(2, "slicer", {"Values": [CAT]}, 220)]),
        _page(1, "Region only", [_visual(1, "tableEx", {"Values": [REGION, SHARE]}),
                                 _visual(2, "slicer", {"Values": [REGION]}, 220)]),
        _page(2, "Grouped", [_visual(1, "tableEx", {"Values": [CAT, SHARE]}),
                             _visual(2, "slicer", {"Values": [CAT]}, 220)]),
        _page(3, "Card", [_visual(1, "card", {"Values": [SHARE]}),
                          _visual(2, "slicer", {"Values": [CAT]}, 220)]),
    ]}
    return m, lay


@pytest.fixture(scope="module")
def data(tmp_path_factory):
    path = tmp_path_factory.mktemp("ignore") / "ignore.pbit"
    m, lay = report()
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("DataModelSchema", json.dumps(m).encode("utf-16-le"))
        z.writestr("Report/Layout", json.dumps(lay).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    return analyze(path, Options())


@pytest.fixture(scope="module")
def tabs(data):
    return {t["name"]: t for t in tab_closure(data, IncortaSettings())["tabs"]}


@pytest.fixture(scope="module")
def plan(data):
    return build_plan(data, report_name="Ignore Demo", check_data=False)


def _measure(tab, name):
    return next(m for m in tab["measures"] if m["name"] == name)


def test_removefilters_with_a_slicer_on_t_is_a_result_set(tabs):
    t = tabs["Sliced"]
    v = t["visuals"][0]
    assert v["measure_homes"]["Share"] == "result_set" and v["measure_rules"]["Share"] == "ignore_filter"
    assert t["class"] == "result-set"
    share = _measure(t, "Share")
    assert (share["tab_home"], share["tab_rule"]) == ("result_set", "ignore_filter")
    spec = v["ignore_filter"]
    assert spec["removed"] == [("Product", "Category")]
    assert spec["result_set_group"] == [("Region", "Name"), ("Product", "Category")]   # visual + removed columns
    assert spec["insight_group"] == [("Region", "Name")]
    assert spec["base_measures"] == ["Total Sales"]
    assert spec["group_by"] == {"Share": [("Region", "Name")]}                         # the columns Power BI keeps
    assert spec["check"] == "the total must not change when the Product[Category] filter changes"
    assert any(c.endswith(spec["check"]) for c in share["checks"])


def test_inherited_measures_share_the_result_set(tabs):
    t = tabs["Sliced"]
    v = t["visuals"][0]
    gap = _measure(t, "Share Gap")
    assert (gap["tab_home"], gap["tab_rule"]) == ("result_set", "inherits")
    assert v["ignore_filter"]["measures"] == ["Share", "Share Gap"] and v["ignore_filter"]["origins"] == ["Share"]
    assert v["measure_homes"]["Total Sales"] == "insight_formula"                    # a base measure stays direct


def test_without_a_slicer_on_t_it_stays_level_based(tabs):
    for name in ("Region only", "Grouped"):          # slicer on another table / the visual groups by the column
        t = tabs[name]
        share = _measure(t, "Share")
        assert (share["tab_home"], share["tab_rule"]) == ("level_based", "filter_removal"), name
        assert t["visuals"][0]["ignore_filter"] is None and t["class"] == "direct"
        assert not any("must not change" in c for c in share["checks"])


def test_plan_rows_insights_and_manual_check(plan):
    rows = {m["measure"]: m for m in plan["measures"]}
    assert (rows["Share"]["home"], rows["Share"]["rule"]) == ("result_set", "ignore_filter")
    assert (rows["Share Gap"]["home"], rows["Share Gap"]["rule"]) == ("result_set", "inherits")
    assert rows["Share"]["placement"].startswith("Insight over a result set (ignores the Product[Category] filter")
    assert not any(n.startswith("[MANUAL CHECK REQUIRED] level-based") for r in rows.values() for n in r["notes"])
    ins = next(i for i in plan["insights"] if i["tab"] == "Sliced" and i["pbi_visual"] == "tableEx")
    rs = ins["result_set"]
    assert rs.startswith("Result set SL_01_RS: group by Region[Name], Product[Category] (the columns Power BI keeps "
                         "first); columns Total_Sales = sum(IGNORE_DEMO.Sales.Amount); Total_Sales_All = "
                         "sum(IGNORE_DEMO.Sales.Amount, groupBy(IGNORE_DEMO.Region.Name)); dashboard filters on "
                         "Product[Category] NOT applied to the result set; all other dashboard filters applied. "
                         "Insight on SL_01_RS: group by Region[Name]; apply the Product[Category] filter here only to "
                         "choose rows")
    assert "[Share Gap] computed in the same insight" in rs
    assert "Check: the total must not change when the Product[Category] filter changes" in rs
    forms = {f["measure"]: f["formula"] for f in ins["formulas"]}
    assert forms["Share"] == ("if(or(isNull(max(SL_01_RS.Total_Sales_All)), max(SL_01_RS.Total_Sales_All) = 0), null, "
                              "sum(SL_01_RS.Total_Sales) / max(SL_01_RS.Total_Sales_All))")   # DIVIDE: blank or 0 -> blank
    assert forms["Share Gap"] == f"(if(isNull({forms['Share']}), 0, {forms['Share']}) - 0.5)"   # blank - 0.5 = -0.5
    mc = next(c for c in plan["manual_checks"] if "ignore dashboard filter" in c["issue"])
    assert mc["object"].startswith("Measures Share, Share Gap")
    assert mc["action"].startswith("1. per insight, build the result set in the Result set column of Incorta "
                                   "Insights: group by the columns Power BI keeps first")
    assert "<measure>_All = sum(<measure>, groupBy(<columns Power BI keeps>))" in mc["action"]
    assert "apply the Product[Category] filters only to choose rows" in mc["action"]
    assert "compute Share Gap in the same insight" in mc["action"]
    assert "the total must not change when the Product[Category] filter changes" in mc["action"]
    other = next(i for i in plan["insights"] if i["tab"] == "Region only" and i["pbi_visual"] == "tableEx")
    assert other["result_set"] == "" and other["tab_class"] == "direct"


def test_no_manual_check_when_no_slicer_touches_t(tmp_path):
    m, lay = report()
    lay["sections"] = [s for s in lay["sections"] if s["displayName"] == "Region only"]
    path = tmp_path / "region.pbit"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("DataModelSchema", json.dumps(m).encode("utf-16-le"))
        z.writestr("Report/Layout", json.dumps(lay).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    plan = build_plan(analyze(path, Options()), report_name="Region Demo", check_data=False)
    share = next(r for r in plan["measures"] if r["measure"] == "Share")
    assert (share["home"], share["rule"]) == ("level_based", "filter_removal")
    assert not any("ignore dashboard filter" in c["issue"] or "level-based" in c["issue"]
                   for c in plan["manual_checks"])
    assert any(n.startswith("level-based measure: groupBy()") for n in share["notes"])


def test_a_share_on_the_result_set_keeps_its_denominator_when_the_filter_changes(tabs):
    """Simulate the spec in pandas: the result set (no Category filter) holds Total_Sales and the level-based total
    Total_Sales_All; the insight on it chooses rows with the filter and divides by max(Total_Sales_All). The
    denominator is the same with and without the filter, and the share is Power BI's (sales of the category over the
    region's sales in every category)."""
    pd = pytest.importorskip("pandas")
    spec = tabs["Sliced"]["visuals"][0]["ignore_filter"]
    (total,) = spec["totals"]
    assert total["leaf"] == "Total Sales"
    rows = pd.DataFrame({"Region.Name": ["N", "N", "N", "S", "S"], "Product.Category": ["A", "B", "B", "A", "B"],
                         "Amount": [10.0, 30.0, 20.0, 5.0, 15.0]})
    group = [f"{t}.{c}" for t, c in spec["result_set_group"]]
    rs = rows.groupby(group, as_index=False)["Amount"].sum().rename(columns={"Amount": "Total_Sales"})
    rs["Total_Sales_All"] = rs.groupby([f"{t}.{c}" for t, c in total["group_by"]])["Total_Sales"].transform("sum")
    removed = [f"{t}.{c}" for t, c in spec["removed"]]
    insight = [f"{t}.{c}" for t, c in spec["insight_group"]]

    def share(chosen):
        q = rs if chosen is None else rs[rs[removed[0]].isin(chosen)]          # the filter only chooses rows
        g = q.groupby(insight).agg(num=("Total_Sales", "sum"), den=("Total_Sales_All", "max"))
        return g["num"] / g["den"], g["den"]

    _, den_all = share(None)
    s_a, den_a = share(["A"])
    assert den_a.to_dict() == den_all.to_dict() == {"N": 60.0, "S": 20.0}
    assert s_a.to_dict() == {"N": 10 / 60, "S": 5 / 20}


def test_a_card_whose_measures_all_ignore_the_filter_applies_it_nowhere(tabs, plan):
    assert tabs["Card"]["visuals"][0]["ignore_filter"]["filters_nowhere"] is True
    assert tabs["Sliced"]["visuals"][0]["ignore_filter"]["filters_nowhere"] is False      # Total Sales follows it
    ins = next(i for i in plan["insights"] if i["tab"] == "Card" and i["pbi_visual"] == "card")
    assert "apply the Product[Category] filter nowhere" in ins["result_set"]
