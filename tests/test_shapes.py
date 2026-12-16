"""Shape detectors in the core (pbi_insights.analyze.shapes): the library patterns a measure or calculated column
matches, with no home. The analysis output carries them as pattern_matches; the Incorta home engine decides homes
from the same matches. Synthetic conftest model only."""
from __future__ import annotations

import dataclasses

from pbi_insights.library import lib
from pbi_insights.pipeline import Options, analyze


def test_shapes_match_without_home(pbit):
    from pbi_insights.analyze.shapes import PatternMatch, Shapes
    assert [f.name for f in dataclasses.fields(PatternMatch)] == ["pattern_id", "family", "evidence"]
    data = analyze(pbit, Options())
    found = data["pattern_matches"]
    assert list(found) == sorted(found, key=list(found).index)              # a plain dict, built in model order
    L = lib()
    for ms in found.values():
        for m in ms:
            assert set(m) == {"pattern_id", "family", "evidence"}         # no home, no Incorta function
            assert L.pattern(m["pattern_id"])["family"] == m["family"]
    ids = {name: [m["pattern_id"] for m in ms] for name, ms in found.items()}
    assert ids["Total"] == ["aggregate"]
    assert "filter_removal" in ids["Big Stores"]
    assert "period_to_date" in ids["YTD"]
    assert ids["Store[Size]"] == ["calc_column_row"]
    shapes = Shapes(data["model"], data["graph"])
    ast = shapes.ast("Total", "SUM(Sales[Amount])")
    assert shapes.match(ast, "Sales") == [PatternMatch("aggregate", "aggregate", "SUM")]


def test_home_engine_decides_from_the_shape_matches(pbit):
    from pbi_insights.targets.incorta.tabs import TabAnalyzer
    data = analyze(pbit, Options())
    engine = TabAnalyzer(data).engine
    for name, ms in data["pattern_matches"].items():
        if name.endswith("]"):
            continue
        assert engine.measure_home(name).as_dict()["rules_matched"] == [m["pattern_id"] for m in ms], name


def test_pattern_match_error_is_recorded(pbit, monkeypatch):
    """A detector that raises on one measure: the run completes, the error is listed, the others still match."""
    from pbi_insights.analyze.shapes import Shapes

    def broken(detector):
        def run(self, ast, ctx):
            if ctx["name"] == "Big Stores":
                raise ValueError("detector failed")
            return detector(self, ast, ctx)
        return run

    for key, detector in list(Shapes.SHAPES.items()):
        monkeypatch.setitem(Shapes.SHAPES, key, broken(detector))
    data = analyze(pbit, Options())
    assert data["pattern_match_errors"] == [{"measure": "Big Stores", "error": "ValueError"}]
    assert "Big Stores" not in data["pattern_matches"]
    assert data["pattern_matches"]["Total"][0]["pattern_id"] == "aggregate"
    assert "period_to_date" in [m["pattern_id"] for m in data["pattern_matches"]["YTD"]]


def test_tab_model_error_is_recorded(pbit, monkeypatch):
    """Building the tab model raises: the run completes, pattern_matches is empty, the step is listed."""
    from pbi_insights.analyze.tabs import TabModel

    def broken(self):
        raise RuntimeError("tab model failed")

    monkeypatch.setattr(TabModel, "usage", broken)
    data = analyze(pbit, Options())
    assert data["pattern_matches"] == {}
    assert data["pattern_match_errors"] == [{"step": "tab_model", "error": "RuntimeError"}]
