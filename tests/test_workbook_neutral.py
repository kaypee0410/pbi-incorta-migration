"""The developer workbook names no target tool: target content goes only into that target's package (AGENTS.md rule 4).
Checked with and without the Incorta option, on the synthetic conftest model."""
from __future__ import annotations

import json
import re
import zipfile

import pytest

openpyxl = pytest.importorskip("openpyxl")

from conftest import layout, tmsl  # noqa: E402
from pbi_insights.pipeline import Options, run  # noqa: E402

TARGET_WORDS = re.compile(r"(?i)incorta|quicksight|tableau|qlik")


@pytest.mark.parametrize("incorta", [False, True], ids=["no_target", "incorta"])
def test_developer_workbook_has_no_target_words(pbit, tmp_path, incorta):
    res = run(pbit, tmp_path / "out", Options(incorta=incorta, incorta_check=False))
    wb = openpyxl.load_workbook(res.workbook)
    hits = [f"{ws.title}!{c.coordinate}" for ws in wb.worksheets for row in ws.iter_rows() for c in row
            if isinstance(c.value, str) and TARGET_WORDS.search(c.value)]
    hits += [ws.title for ws in wb.worksheets if TARGET_WORDS.search(ws.title)]
    assert not hits, f"{len(hits)} cell(s) name a target, first: {hits[:5]}"


def _rls_pbit(path):
    """The synthetic model with one row-level security role (a finding and an open decision with Incorta advice)."""
    model = tmsl()
    model["model"]["roles"] = [{"name": "West", "tablePermissions": [
        {"name": "Store", "filterExpression": '[Region] = "West"'}]}]
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("DataModelSchema", json.dumps(model).encode("utf-16-le"))
        z.writestr("Report/Layout", json.dumps(layout()).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    return path


def test_incorta_advice_kept_in_package(tmp_path):
    """With --incorta the Incorta wording of the findings, open decisions and pattern notes is in
    data["incorta"]["advice"] (and the Decision Log of the package), never in the shared findings / decisions / notes."""
    res = run(_rls_pbit(tmp_path / "rls.pbit"), tmp_path / "out", Options(incorta=True, incorta_check=False))
    data = json.loads(res.json_path.read_text(encoding="utf-8"))
    advice = data["incorta"]["advice"]
    assert advice["findings"]["Row-level security roles"] == \
        "Re-implement security in the target tool (Incorta session variables and security filters)."
    assert advice["decisions"] == {"Security model": "Rebuild RLS in Incorta",
                                   "Where the logic lives": "SQL views at the source, or in Incorta (MVs and formulas)"}
    assert advice["measure_notes"] and all("Incorta" in n for n in advice["measure_notes"].values())
    for part in ("decisions", "findings", "measure_notes"):
        assert list(advice[part]) == sorted(advice[part])
    shared = [f["recommendation"] for f in data["findings"]] + [" ".join(map(str, d)) for d in data["decisions"]] \
        + [n for m in data["measures"] for n in m.get("notes") or []]
    assert not [t for t in shared if TARGET_WORDS.search(t)]
    log = [d for d in data["incorta"]["decisions"] if d["decision"] == "Security model"]
    assert [d["options"] for d in log] == ["Rebuild RLS in Incorta"]         # the package's Decision Log
