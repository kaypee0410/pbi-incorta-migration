"""The developer workbook names no target tool: target content goes only into that target's package (AGENTS.md rule 4).
Checked with and without the Incorta option, on the synthetic conftest model."""
from __future__ import annotations

import re

import pytest

openpyxl = pytest.importorskip("openpyxl")

from pbi_insights.pipeline import Options, run  # noqa: E402

TARGET_WORDS = re.compile(r"(?i)incorta|quicksight|tableau|qlik")


@pytest.mark.parametrize("incorta", [False, pytest.param(True, marks=pytest.mark.xfail(strict=True, reason=(
    "the Incorta adapter restores the Incorta wording of measure notes (PATTERN_NOTES) in the data the developer "
    "workbook reads; must pass by the end of A10")))], ids=["no_target", "incorta"])
def test_developer_workbook_has_no_target_words(pbit, tmp_path, incorta):
    res = run(pbit, tmp_path / "out", Options(incorta=incorta, incorta_check=False))
    wb = openpyxl.load_workbook(res.workbook)
    hits = [f"{ws.title}!{c.coordinate}" for ws in wb.worksheets for row in ws.iter_rows() for c in row
            if isinstance(c.value, str) and TARGET_WORDS.search(c.value)]
    hits += [ws.title for ws in wb.worksheets if TARGET_WORDS.search(ws.title)]
    assert not hits, f"{len(hits)} cell(s) name a target, first: {hits[:5]}"
