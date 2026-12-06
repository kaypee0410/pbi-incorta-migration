"""Manual Checks grouped (incorta/plan.py group_checks): one row per (rule, cause) with the insights / measures it
affects and their count, High -> Low then by count; each check stays in "Manual Check Detail"."""
from __future__ import annotations

from pbi_insights.incorta.plan import group_checks


def chk(i, rule, cause, risk="Medium", insights=(), measures=(), obj="", action="act"):
    return {"id": f"MC{i}", "object": obj or f"obj{i}", "issue": f"issue {i}", "impact": "imp", "risk": risk,
            "action": action, "rule": rule, "cause": cause, "insights": list(insights), "measures": list(measures)}


def test_one_row_per_rule_and_cause_sorted_by_risk_then_count():
    checks = [chk(1, "filter_reach", "filter A", "High", insights=["OV-01", "OV-02"], action="join X"),
              chk(2, "filter_reach", "filter A", "High", insights=["SL-01", "OV-02"], action="join Y"),
              chk(3, "filter_reach", "filter B", "Low", insights=["OV-01", "OV-03", "OV-04", "OV-05"]),
              chk(4, "m2m_slicer", "crosses", "High", measures=["M1"]),
              chk(5, "load_filter", "keeps rows", "Low", obj="T1 load filter"),
              chk(6, "load_filter", "keeps rows", "Low", obj="T2 load filter")]
    g = group_checks(checks)
    assert [(x["id"], x["rule"], x["cause"], x["risk"], x["count"]) for x in g] == [
        ("MG1", "filter_reach", "filter A", "High", 3), ("MG2", "m2m_slicer", "crosses", "High", 1),
        ("MG3", "filter_reach", "filter B", "Low", 4), ("MG4", "load_filter", "keeps rows", "Low", 2)]
    assert g[0]["affected"] == "Insights: OV-01, OV-02, SL-01" and g[0]["checks"] == ["MC1", "MC2"]
    assert g[0]["action"] == "join X (+1 more: Manual Check Detail)"
    assert g[1]["affected"] == "Measures: M1"
    assert g[3]["affected"] == "Objects: T1 load filter, T2 load filter" and g[3]["action"] == "act"
    assert sorted(c for x in g for c in x["checks"]) == sorted(c["id"] for c in checks)   # every check, once


def test_a_group_takes_its_highest_risk():
    g = group_checks([chk(1, "r", "c", "Low", insights=["A"]), chk(2, "r", "c", "High", insights=["B"])])
    assert len(g) == 1 and g[0]["risk"] == "High" and g[0]["count"] == 2
