"""Target registry: Incorta is the one registered target; QuickSight and Tableau are planned stubs (not registered,
no runnable code), whose capabilities.yaml carry the researched notes with support unknown and nothing proven."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

PKG = Path(__file__).resolve().parents[1] / "pbi_insights"
PLANNED = ["quicksight", "tableau"]
# the capability keys of the plan's Appendix C, in its order
CAPABILITY_KEYS = [
    "aggregate", "calculate_filter_replace", "remove_filters_all", "allexcept_coarser_grain", "allselected",
    "time_shift_month_quarter_year", "time_shift_day", "period_to_date", "fiscal_year_start", "rank", "lookup",
    "blank_arithmetic", "inactive_relationship", "bidirectional_filter", "many_to_many", "calculated_table",
    "calculation_groups_field_parameters", "row_level_security",
]


def test_registry_has_incorta():
    from pbi_insights.targets import registry
    adapter = registry.get("incorta")
    assert adapter.name == "incorta"
    for method in ("plan", "apply_decisions", "write_package", "emulator"):
        assert callable(getattr(adapter, method))


def test_planned_targets_not_registered():
    from pbi_insights.targets import registry
    assert registry.names() == ["incorta"]
    for name in PLANNED:
        with pytest.raises(KeyError):
            registry.get(name)


def test_options_incorta_maps_to_target():
    from pbi_insights.pipeline import Options
    assert Options().targets == ()
    assert Options(incorta=True).targets == ("incorta",)
    assert Options(incorta=True, targets=("incorta",)).targets == ("incorta",)


@pytest.mark.parametrize("name", PLANNED)
def test_cli_rejects_planned_target(name, tmp_path, capsys):
    from pbi_insights.cli import main
    with pytest.raises(SystemExit) as ex:
        main([str(tmp_path / "x.pbix"), "--target", name])
    assert ex.value.code == 2 and "unknown target" in capsys.readouterr().err


@pytest.mark.parametrize("name", PLANNED)
def test_planned_target_drafts_import(name):
    """The planned targets' formula and visual-map drafts import and are labelled; importing them registers nothing."""
    import importlib
    from pbi_insights.targets import registry
    for module in ("formula", "visual_map"):
        importlib.import_module(f"pbi_insights.targets.{name}.{module}")
        first = (PKG / "targets" / name / f"{module}.py").read_text(encoding="utf-8").splitlines()[0]
        assert first == "# [DRAFT – NOT VERIFIED]", (name, module)
    assert registry.names() == ["incorta"]


def test_incorta_adapter_keeps_findings_advice_apart():
    """The core findings and open decisions are neutral; the Incorta adapter keeps today's Incorta advice in
    data["incorta"]["advice"] and leaves the shared text as it is."""
    from pbi_insights.analyze.findings import build_decisions
    from pbi_insights.targets.incorta.adapter import IncortaAdapter
    neutral = [{"finding": "Row-level security roles", "recommendation": "Re-implement security in the target tool."},
               {"finding": "Measures mixing fact and dimension grains",
                "recommendation": "On a flat joined dataset the dimension part is repeated per fact row. Use the "
                                  "two-step SQL in the Insight SQL tab."},
               {"finding": "Measures that ignore filters", "recommendation": "Exclude them from dashboard filters."},
               {"finding": "Hard-coded years", "recommendation": "Keep."}]
    data = {"findings": [dict(f) for f in neutral], "decisions": build_decisions(neutral)}
    assert not [d for d in data["decisions"] if "Incorta" in " ".join(d)]
    shared = json.dumps(data)
    data["incorta"] = {}
    IncortaAdapter().advise(data)
    assert json.dumps({k: v for k, v in data.items() if k != "incorta"}) == shared
    assert data["incorta"]["advice"]["findings"] == {
        "Measures mixing fact and dimension grains":
            "On a flat joined dataset the dimension part is repeated per fact row. Use the two-step SQL in the "
            "Insight SQL tab (an insight-grain MV in Incorta).",
        "Measures that ignore filters": "Exclude them from dashboard filters (Incorta: a groupBy() level-based measure).",
        "Row-level security roles":
            "Re-implement security in the target tool (Incorta session variables and security filters)."}
    assert data["incorta"]["advice"]["decisions"] == {
        "Security model": "Rebuild RLS in Incorta",
        "Where the logic lives": "SQL views at the source, or in Incorta (MVs and formulas)"}


def test_incorta_adapter_keeps_pattern_notes_apart():
    """The core's pattern notes on measures are neutral; the Incorta adapter keeps today's Incorta wording per
    measure in data["incorta"]["advice"]["measure_notes"] (only the measures whose note has one)."""
    from pbi_insights.pipeline import PATTERN_NOTES
    from pbi_insights.targets.incorta.adapter import IncortaAdapter
    data = {"findings": [], "decisions": [], "incorta": {},
            "measures": [{"name": f"M{i}", "notes": ["first", note]} for i, note in enumerate(PATTERN_NOTES.values())]}
    assert not [n for n in PATTERN_NOTES.values() if "Incorta" in n]
    IncortaAdapter().advise(data)
    assert [m["notes"][1] for m in data["measures"]] == list(PATTERN_NOTES.values())
    assert data["incorta"]["advice"]["measure_notes"] == {f"M{i}": n for i, n in enumerate([
        "Mixes a fact-table aggregate with a dimension-table aggregate. On one flat joined dataset the dimension part "
        "repeats per fact row: compute each part at its own grain (Insight SQL tab, an insight-grain MV in Incorta).",
        "Aggregates a dimension table: build it on a dataset of that table only, not on the fact join (which would "
        "count fact rows).",
        "Ignores report filters (FILTER(ALL(...))): keep it out of dashboard filter scope (Incorta: a groupBy() "
        "level-based measure).",
        "Takes a total with some filters or groupings removed (ALL / REMOVEFILTERS / ALLSELECTED on columns or a lookup "
        "table): a window over the insight's rows in SQL (Insight SQL tab), a groupBy() level-based measure in Incorta.",
        "Uses time-intelligence functions: rebuild with a date table (period offsets in SQL).",
    ]) if "Incorta" in n}


@pytest.mark.parametrize("name", PLANNED)
def test_planned_target_capabilities_valid(name):
    folder = PKG / "targets" / name
    caps = yaml.safe_load((folder / "capabilities.yaml").read_text(encoding="utf-8"))
    assert list(caps) == CAPABILITY_KEYS
    for key, entry in caps.items():
        assert entry["support"] == "unknown" and entry["proven"] is False, key
        assert entry["doc"] in ("V", "I", "U") and entry["note"], key
        assert entry["source"] == "" or entry["source"].startswith("https://"), key
    assert (folder / "README.md").is_file()
    init = (folder / "__init__.py").read_text(encoding="utf-8").strip()
    assert init == '"""Planned target: not registered; only tests import its draft modules."""'
