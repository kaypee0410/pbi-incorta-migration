"""Target registry: Incorta is the one registered target; QuickSight and Tableau are planned stubs (not registered,
no runnable code), whose capabilities.yaml carry the researched notes with support unknown and nothing proven."""
from __future__ import annotations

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
    assert init == '"""Planned target: not registered; nothing imports this package."""'
