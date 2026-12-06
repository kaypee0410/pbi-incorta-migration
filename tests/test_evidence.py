"""Library evidence (pbi_insights/library/evidence.py): per rule, reports and measures hit in the corpus and reconciled
insights that match or differ; candidates (reports_hit < 2, no reconciled match) mark the insights that use them
(incorta/plan.py _candidate_rules). Neutral dict plans only."""
from __future__ import annotations

import shutil

import pytest

from pbi_insights.library import ROOT, Library
from pbi_insights.library.evidence import KEYS, collect, records, report_rules, write_library


def _plan(measures: dict[str, list[str]], visuals: dict[str, list[str]], **extra) -> dict:
    """measures: name -> rule ids it matched; visuals: insight id -> the measures it shows."""
    ms = [{"kind": "measure", "name": n, "rule": ids[0], "rules_matched": ids, "tab_rule": None, "dax": "x"}
          for n, ids in measures.items()]
    vs = [{"id": v, "measure_rules": {n: measures[n][0] for n in names}} for v, names in visuals.items()]
    plan = {"tab_closure": {"tabs": [{"name": "T", "class": "direct", "measures": ms, "visuals": vs}]},
            "measures": [{"measure": n, "rule": ids[0]} for n, ids in measures.items()],
            "insights": [{"id": v, "notes": []} for v in visuals], "mvs": [], "names": {"schema": "S"}}
    plan.update(extra)
    return plan


A = _plan({"Total": ["aggregate"], "YTD": ["manual_period_to_date", "aggregate"]},
          {"T-01": ["Total"], "T-02": ["YTD", "Total"]}, parameter_prompts=[{"table": "P"}])
B = _plan({"Amount": ["aggregate"], "Share": ["ratio_logic"]}, {"T-01": ["Amount", "Share"]})


def test_report_rules_by_measure_insight_and_plan_item():
    r = report_rules(A)
    assert r["measures"]["aggregate"] == {"Total", "YTD"} and r["measures"]["manual_period_to_date"] == {"YTD"}
    assert r["insights"]["manual_period_to_date"] == {"T-02"}
    assert r["items"]["parameter_prompt"] == 1 and r["items"]["tab_class"] == 1


def _recs(plan, cells, off=None):
    """records() of a plan reconciled with these cells; off: insight id -> the measures that differ."""
    plan = dict(plan, reconciliation=[{"insight": i, "result": c, "off": (off or {}).get(i, [])}
                                      for i, c in cells.items()])
    return records(plan, cells)


def test_collect_counts_reports_measures_and_reconciled_insights():
    ev = collect({"a": A, "b": B}, {"a": _recs(A, {"T-01": "Match", "T-02": "Differs (3 rows)"}),
                                    "b": _recs(B, {"T-01": "Not run: ago() not emulated (date column)"})})
    assert set(ev) == set(Library().patterns) and all(set(KEYS) <= set(e) for e in ev.values())
    assert ev["aggregate"]["reports_hit"] == 2 and ev["aggregate"]["measures_hit"] == 3
    assert {k: ev["manual_period_to_date"][k] for k in KEYS} == {
        "reports_hit": 1, "measures_hit": 1, "reconciled_match": 0, "reconciled_accepted": 0,
        "reconciled_unexplained": 1, "reconciled_not_run": 0}
    assert ev["parameter_prompt"]["reports_hit"] == 1 and ev["parameter_prompt"]["measures_hit"] == 0
    assert ev["ratio_logic"]["reconciled_match"] == 0 and ev["ratio_logic"]["reconciled_not_run"] == 1
    assert ev["ratio_logic"]["gaps"] == {"emulator: ago()": 1}
    assert ev["date_filter_shift"]["reports_hit"] == 0


def test_a_difference_is_laid_on_the_measures_that_differ_and_accepted_ones_apart():
    ev = collect({"a": A}, {"a": _recs(A, {"T-02": "Differs (1 rows)", "T-01": "Accepted difference (D1)"},
                                       off={"T-02": ["Total"]})})
    assert ev["aggregate"]["reconciled_unexplained"] == 1                  # Total differs
    assert ev["manual_period_to_date"]["reconciled_unexplained"] == 0      # YTD matched on that insight
    assert ev["aggregate"]["reconciled_accepted"] == 1


def test_plan_items_the_planner_records():
    plan = _plan({"Total": ["aggregate"]}, {"T-01": ["Total"]}, date_tables=["Calendar"],
                 schema_prereqs=[{"type": "m2m_slicer"}])
    plan["insights"][0]["plan_rules"] = ["multi_fact"]
    plan["tab_closure"]["tabs"][0]["why_mv"] = [{"rule": "result_set_reuse"}]
    r = report_rules(plan)
    assert r["items"]["date_table"] == 1 and r["items"]["m2m_slicer"] == 1 and r["items"]["result_set_reuse"] == 1
    assert r["insights"]["multi_fact"] == {"T-01"}


def test_status():
    L = Library()
    st = L.rule_status
    z = dict.fromkeys(KEYS, 0)
    assert st("x", {**z, "reports_hit": 1, "measures_hit": 4}) == "candidate"
    assert st("x", z) == "candidate"
    assert st("x", {**z, "reports_hit": 3}) == "seen"
    assert st("x", {**z, "reports_hit": 1, "reconciled_match": 1, "reconciled_accepted": 2}) == "verified"
    assert st("x", {**z, "reports_hit": 5, "reconciled_match": 9, "reconciled_unexplained": 1}) == "disputed"
    assert st("x", {**z, "reports_hit": 2, "reconciled_not_run": 4}) == "seen"
    assert st("blocked", z) == "engine"


def test_mark_scopes():
    L = Library()
    assert L.mark_scope("calendar_period_count") == "home" and L.mark_scope("additive_parts") == "insight"
    assert L.mark_scope("m2m_slicer") == "prereq" and L.mark_scope("inherits") == ""         and L.mark_scope("tab_class") == ""


def test_every_rule_has_its_evidence():
    L = Library()
    assert all(L.evidence(pid) is not None for pid in L.patterns)      # schema.json requires the counts


@pytest.fixture
def library_copy(tmp_path, monkeypatch):
    root = tmp_path / "library"
    shutil.copytree(ROOT, root)
    from pbi_insights.library import _load
    monkeypatch.setenv("PBI_LIBRARY_DIR", str(root))
    _load.cache_clear()
    yield root
    _load.cache_clear()


def test_write_library_fills_every_verified_line_and_keeps_the_tests(library_copy):
    ev = collect({"a": A, "b": B}, {"a": _recs(A, {"T-02": "Match (blank shown as 0: 1 rows)"})})
    write_library(ev, library_copy)
    L = Library(library_copy)                                     # still valid against schema.json
    assert L.evidence("manual_period_to_date") == {"reports_hit": 1, "measures_hit": 1, "reconciled_match": 1,
                                                    "reconciled_accepted": 0, "reconciled_unexplained": 0,
                                                    "reconciled_not_run": 0}
    assert L.patterns["manual_period_to_date"]["verified"]["tests"] == ["tests/test_periods.py"]
    assert all(L.evidence(pid) is not None for pid in L.patterns)
    assert not L.candidate("manual_period_to_date") and L.candidate("date_filter_shift")
    assert write_library(ev, library_copy) == []                  # the same counts: no file changes


def test_insights_on_a_candidate_rule_are_marked(library_copy):
    """Only rules that decide a measure home or the insight's own base / MV; a prerequisite on its own row."""
    from pbi_insights.incorta.plan import _candidate_rules
    from pbi_insights.library import _load
    write_library(collect({"a": A, "b": B}), library_copy)
    _load.cache_clear()                                           # the library as written (a new run reads it)
    plan = _plan({"Total": ["aggregate", "m2m_slicer"], "YTD": ["manual_period_to_date", "aggregate"]},
                 {"T-01": ["Total"], "T-02": ["YTD"]}, schema_prereqs=[{"type": "m2m_slicer"}, {"type": "source_mv"}])
    _candidate_rules(plan)
    ins = {i["id"]: i for i in plan["insights"]}
    assert ins["T-01"]["rule_evidence"] == "" and ins["T-01"]["candidate_rules"] == []
    assert ins["T-02"]["candidate_rules"] == ["manual_period_to_date"]
    assert ins["T-02"]["rule_evidence"] == "rule seen in one report so far: manual_period_to_date"
    assert any(n.startswith("Candidate rule: ") for n in ins["T-02"]["notes"])
    assert plan["summary"]["candidate_insights"] == 1
    assert [p["rule_evidence"] for p in plan["schema_prereqs"]] == [
        "rule not seen in the corpus yet: m2m_slicer", "rule not seen in the corpus yet: source_mv"]
    assert plan["summary"]["candidate_prereqs"] == 2
