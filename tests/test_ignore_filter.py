"""Ignoring a dashboard filter (confirmed in practice): REMOVEFILTERS(T) with a slicer on T's columns is a result set
(ignore_filter); without one it stays level_based with no check. Measures that use it share the result set.

test_tabs' model (Share = DIVIDE([Net Revenue], CALCULATE([Net Revenue], REMOVEFILTERS(Product)))) plus Share Gap,
which uses Share, on three tabs: Product slicer, Region slicer, Product slicer on a visual grouped by Product.
"""
from __future__ import annotations

import json
import zipfile

import pytest

from pbi_insights.analyze.incorta_homes import IncortaSettings
from pbi_insights.analyze.tabs import tab_closure
from pbi_insights.incorta.plan import build_plan
from pbi_insights.pipeline import Options, analyze
from test_tabs import _visual, tmsl

M, C = "Measure", "Column"
REGION, CAT = ("Region", "Name", C), ("Product", "Category", C)
SHARE, GAP, SALES = ("Sales", "Share", M), ("Sales", "Share Gap", M), ("Sales", "Net Revenue", M)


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
    assert spec["base_measures"] == ["Net Revenue"]
    assert spec["group_by"] == {"Share": [("Region", "Name")]}                         # the columns Power BI keeps
    assert spec["check"] == "the total must not change when the Product[Category] filter changes"
    assert any(c.endswith(spec["check"]) for c in share["checks"])


def test_inherited_measures_share_the_result_set(tabs):
    t = tabs["Sliced"]
    v = t["visuals"][0]
    gap = _measure(t, "Share Gap")
    assert (gap["tab_home"], gap["tab_rule"]) == ("result_set", "inherits")
    assert v["ignore_filter"]["measures"] == ["Share", "Share Gap"] and v["ignore_filter"]["origins"] == ["Share"]
    assert v["measure_homes"]["Net Revenue"] == "insight_formula"                    # a base measure stays direct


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
    assert rs.startswith("Result set: group by Region[Name], Product[Category]; base measures [Net Revenue]; "
                         "dashboard filters on Product[Category] NOT applied to the result set; all other dashboard "
                         "filters applied. Insight on the result set: group by Region[Name]; apply the "
                         "Product[Category] filter here")
    assert "[Share] groupBy(Region.Name)" in rs and "[Share Gap] computed in the same insight" in rs
    assert "Check: the total must not change when the Product[Category] filter changes" in rs
    assert {f["measure"] for f in ins["formulas"]} >= {"Share", "Share Gap"}
    assert all("groupBy(" in f["formula"] for f in ins["formulas"] if f["measure"] == "Share")
    mc = next(c for c in plan["manual_checks"] if "ignore dashboard filter" in c["issue"])
    assert mc["object"].startswith("Measures Share, Share Gap")
    assert mc["action"].startswith("1. per insight, build a result set grouped by the insight's columns plus "
                                   "Product[Category]")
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
