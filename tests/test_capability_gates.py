"""Capability checks live in the targets (A10): the core translates what DAX means (a day shift, a shift inside a
shift by another period) with no target review; Incorta's ago() limits are flagged by the Incorta target with the
same text as before. Translator notes are neutral; their Incorta wording is in data["incorta"]["advice"]."""
from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from conftest import _container, _select, layout, tmsl

D = "'Date'[Date]"
EXTRA = {
    "Day7": f"CALCULATE([Total], DATEADD({D}, -7, DAY))",
    "PrevDay": f"CALCULATE([Total], PREVIOUSDAY({D}))",
    "PM": f"CALCULATE([Total], DATEADD({D}, -1, MONTH))",
    "Mixed": f"CALCULATE([PM], SAMEPERIODLASTYEAR({D}))",
    "Rnk": "RANKX(ALLSELECTED(Store[Region]), [Total])",
}


def write_model(path: Path) -> Path:
    """conftest's model + a date table (Sales[Day] -> 'Date'[Date]), the shift and rank measures on one table visual,
    and a LOOKUPVALUE calculated column on Sales."""
    model = tmsl()
    sales = model["model"]["tables"][0]
    sales["measures"] += [{"name": k, "expression": v} for k, v in EXTRA.items()]
    sales["columns"].append({"name": "Reg", "type": "calculated", "dataType": "string",
                             "expression": "LOOKUPVALUE(Store[Region], Store[StoreID], Sales[StoreID])"})
    model["model"]["tables"].append({"name": "Date", "dataType": "dateTime", "columns": [
        {"name": "Date", "dataType": "dateTime", "sourceColumn": "Date"}], "partitions": [
        {"name": "p", "source": {"type": "m",
                                 "expression": ["let", "    Source = #table({}, {})", "in", "    Source"]}}]})
    model["model"]["relationships"].append({"name": "r2", "fromTable": "Sales", "fromColumn": "Day",
                                            "toTable": "Date", "toColumn": "Date"})
    lay = layout()
    sel = [_select("st", "Store", "Region"), _select("sa", "Sales", "Reg")] + \
        [_select("sa", "Sales", k, "Measure") for k in EXTRA]
    proj = {"Values": [{"queryRef": "Store.Region"}, {"queryRef": "Sales.Reg"}]
            + [{"queryRef": f"Sales.{k}"} for k in EXTRA]}
    lay["sections"][0]["visualContainers"].append(_container(7, "tableEx", proj, sel, 1320))
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("DataModelSchema", json.dumps(model).encode("utf-16-le"))
        z.writestr("Report/Layout", json.dumps(lay).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    return path


@pytest.fixture(scope="module")
def data(tmp_path_factory):
    from pbi_insights.pipeline import Options, analyze
    return analyze(write_model(tmp_path_factory.mktemp("gates") / "gates.pbit"), Options())


def _measure(data, name):
    return next(m for m in data["measures"] if m["name"] == name)


def test_day_shift_translates_in_core(data):
    from pbi_insights.analyze.ir import Review, TimeShift, walk
    for name, n in (("Day7", 7), ("PrevDay", 1)):
        tr = _measure(data, name)["translation"]
        shifts = [x for x in walk(tr.ir) if isinstance(x, TimeShift)]
        assert [(s.kind, s.n, s.part) for s in shifts] == [("ago", n, "Day")]
        assert not [x for x in walk(tr.ir) if isinstance(x, Review)] and tr.source_reviews == []
        assert not [r for r in tr.reviews if "Incorta" in r or "ago()" in r]       # the SQL gap stays, neutral


def test_mixed_shift_translates_in_core(data):
    from pbi_insights.analyze.ir import Review, TimeShift, ago_ready, walk
    tr = _measure(data, "Mixed")["translation"]
    assert [(s.n, s.part) for s in walk(tr.ir) if isinstance(s, TimeShift)] == [(1, "Year"), (1, "Month")]
    assert not [x for x in walk(tr.ir) if isinstance(x, Review)] and tr.source_reviews == []
    assert not ago_ready(tr.ir)                     # the generic SQL moves one date column by one period: still a gap


def test_incorta_still_flags_day_shift(data):
    """Incorta cannot build a day shift or a shift inside a shift by another period: Needs design, no formula."""
    from pbi_insights.incorta.plan import build_plan
    rows = {r["measure"]: r for r in build_plan(data, report_name="gates", check_data=False)["measures"]}
    for name in ("Day7", "PrevDay", "Mixed"):
        assert rows[name]["status"] == "Needs design" and rows[name]["formula_expanded"] == ""
    assert rows["PM"]["status"] == "Proposed" and 'ago(' in rows["PM"]["formula_expanded"]


def test_incorta_gaps_name_the_limit(data):
    """targets/incorta/capabilities.gaps: the review texts the core gave before A10, now on the Incorta rows."""
    from pbi_insights.incorta.plan import build_plan
    from pbi_insights.library import T
    from pbi_insights.targets.incorta.capabilities import gaps
    from pbi_insights.targets.registry import get
    rows = {r["measure"]: r for r in build_plan(data, report_name="gates", check_data=False)["measures"]}
    texts = {"Day7": T("time_shift", "review_day", function="DATEADD"),
             "PrevDay": T("time_shift", "review_day", function="PREVIOUSDAY"),
             "Mixed": T("time_shift", "review_mixed", a="1 month", b="1 year")}
    for name, text in texts.items():
        tr = _measure(data, name)["translation"]
        assert gaps(tr.ir, tr.functions) == [text] == get("incorta").gaps(tr.ir, tr.functions)
        assert text in rows[name]["notes"]
    tr = _measure(data, "PM")["translation"]
    assert gaps(tr.ir, tr.functions) == []


def test_translator_notes_are_neutral_with_incorta_advice(data):
    from pbi_insights.targets.incorta.adapter import incorta_advice, note_advice
    notes = {m["name"]: m["notes"] for m in data["measures"]}
    rank = [n for n in notes["Rnk"] if n.startswith("RANKX over ALLSELECTED")]
    assert rank == ["RANKX over ALLSELECTED ranks only the values the slicers leave."]
    assert incorta_advice(data)["measure_notes"]["Rnk"] == \
        "RANKX over ALLSELECTED ranks only the values the slicers leave; the Incorta rank does the same."
    lookup = "LOOKUPVALUE fails when several rows match; the SQL takes the MAX of the matches."
    incorta_lookup = lookup[:-1] + " and Incorta lookup() needs a key on the search column(s)."
    from pbi_insights.analyze.dax_translate import ModelIndex, Translator
    from pbi_insights.incorta.plan import build_plan
    assert Translator(ModelIndex(data["model"]), data["graph"]).calc_column("Sales", "Reg").notes == [lookup]
    fc = [f for f in build_plan(data, report_name="gates", check_data=False)["formula_columns"] if f["column"] == "Reg"]
    assert fc and incorta_lookup in fc[0]["notes"]                  # the Incorta package keeps its wording
    assert note_advice(lookup) == incorta_lookup
    for d in ("dates", "date"):
        what = "the period" if d == "dates" else "the date filter"
        neutral = f"{what} reads SELECTEDVALUE(T[C]): with several dates selected Power BI has no anchor (blank)."
        assert note_advice(neutral) == neutral[:-1] + f"; Incorta reads the insight's {d}"
    assert note_advice("anything else") == "anything else"
