"""Library evidence (pbi_insights/library/evidence.py): per rule, reports and measures hit in the corpus and reconciled
insights that match or differ; candidates (reports_hit < 2, no reconciled match) mark the insights that use them
(incorta/plan.py _candidate_rules). Neutral dict plans only."""
from __future__ import annotations

import shutil

import pytest

from pbi_insights.library import ROOT, Library
from pbi_insights.library.evidence import KEYS, collect, report_rules, write_library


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


def test_collect_counts_reports_measures_and_reconciled_insights():
    ev = collect({"a": A, "b": B}, {"a": {"T-01": "Match", "T-02": "Differs (3 rows)"},
                                    "b": {"T-01": "Not run: no truth"}})
    assert set(ev) == set(Library().patterns) and all(set(e) == set(KEYS) for e in ev.values())
    assert ev["aggregate"]["reports_hit"] == 2 and ev["aggregate"]["measures_hit"] == 3
    assert ev["manual_period_to_date"] == {"reports_hit": 1, "measures_hit": 1, "reconciled_match": 0,
                                           "reconciled_differs": 1}
    assert ev["parameter_prompt"]["reports_hit"] == 1 and ev["parameter_prompt"]["measures_hit"] == 0
    assert ev["ratio_logic"]["reconciled_match"] == 0              # Not run counts in neither
    assert ev["date_filter_shift"]["reports_hit"] == 0


def test_candidate_status():
    L = Library()
    st = L.rule_status
    assert st("x", {"reports_hit": 1, "measures_hit": 4, "reconciled_match": 0, "reconciled_differs": 0}) == "candidate"
    assert st("x", {"reports_hit": 0, "measures_hit": 0, "reconciled_match": 0, "reconciled_differs": 0}) == "candidate"
    assert st("x", {"reports_hit": 1, "measures_hit": 4, "reconciled_match": 1, "reconciled_differs": 0}) == "established"
    assert st("x", {"reports_hit": 2, "measures_hit": 4, "reconciled_match": 0, "reconciled_differs": 2}) == "established"
    assert st("blocked", {"reports_hit": 0, "measures_hit": 0, "reconciled_match": 0, "reconciled_differs": 0}) == "engine"


def test_every_rule_has_its_evidence():
    L = Library()
    assert all(L.evidence(pid) is not None for pid in L.patterns)      # schema.json requires the four counts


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
    ev = collect({"a": A, "b": B}, {"a": {"T-02": "Match (blank shown as 0: 1 rows)"}})
    write_library(ev, library_copy)
    L = Library(library_copy)                                     # still valid against schema.json
    assert L.evidence("manual_period_to_date") == {"reports_hit": 1, "measures_hit": 1, "reconciled_match": 1,
                                                    "reconciled_differs": 0}
    assert L.patterns["manual_period_to_date"]["verified"]["tests"] == ["tests/test_periods.py"]
    assert all(L.evidence(pid) is not None for pid in L.patterns)
    assert not L.candidate("manual_period_to_date") and L.candidate("date_filter_shift")
    assert write_library(ev, library_copy) == []                  # the same counts: no file changes


def test_insights_on_a_candidate_rule_are_marked(library_copy):
    from pbi_insights.incorta.plan import _candidate_rules
    from pbi_insights.library import _load
    write_library(collect({"a": A, "b": B}), library_copy)
    _load.cache_clear()                                           # the library as written (a new run reads it)
    plan = _plan({"Total": ["aggregate"], "YTD": ["manual_period_to_date", "aggregate"]},
                 {"T-01": ["Total"], "T-02": ["YTD"]})
    _candidate_rules(plan)
    ins = {i["id"]: i for i in plan["insights"]}
    assert ins["T-01"]["rule_evidence"] == "" and ins["T-01"]["candidate_rules"] == []
    assert ins["T-02"]["candidate_rules"] == ["manual_period_to_date"]
    assert ins["T-02"]["rule_evidence"] == "rule seen in one report so far: manual_period_to_date"
    assert any(n.startswith("Candidate rule: ") for n in ins["T-02"]["notes"])
    assert plan["summary"]["candidate_insights"] == 1
