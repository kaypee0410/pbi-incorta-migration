"""With the Incorta option on, the Plan sheet says in one neutral line that each target's build is in its own package
(the Incorta Workbook has the build sheets) and does not contradict it; the generic Build Plan and Target Views sheets move
to the end as appendices."""
from __future__ import annotations

import pytest

openpyxl = pytest.importorskip("openpyxl")

from pbi_insights.pipeline import Options, run  # noqa: E402

from test_prior_period import layout, tmsl  # noqa: E402

CONTRADICTIONS = ("views at the source", "write by hand", "write these by hand", "inactive relationships",
                  "target views tab", "build plan tab")


@pytest.fixture(scope="module")
def book(tmp_path_factory):
    import json
    import zipfile
    d = tmp_path_factory.mktemp("plansheet")
    path = d / "PlanDemo.pbit"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("DataModelSchema", json.dumps(tmsl()).encode("utf-16-le"))
        z.writestr("Report/Layout", json.dumps(layout()).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    res = run(path, d / "out", Options(incorta=True, incorta_check=False))
    incorta_wb = next(res.incorta_zip.parent.rglob("*_incorta_workbook.xlsx"))
    return openpyxl.load_workbook(res.workbook), res.data["incorta"], openpyxl.load_workbook(incorta_wb)


def _text(ws) -> str:
    return "\n".join(str(c.value) for row in ws.iter_rows() for c in row if c.value is not None)


def test_plan_sheet_points_to_the_incorta_package(book):
    wb, plan, _ = book
    text = _text(wb["Plan"])
    assert ("Each selected target's build is in its own package, next to this workbook (one folder and one zip per "
            "target).") in text
    assert "incorta" not in text.split("Warnings")[0].lower()        # the pointer names no target
    assert "How each tab gets built in Incorta" not in text and "Migration steps (Incorta)" not in text
    low = text.lower()
    assert not [p for p in CONTRADICTIONS if p in low]
    not_needed = [j for j in plan["joins"] if j["status"] == "Not needed"]
    if not_needed:
        assert "build inactive" not in low


def test_appendix_sheets_come_last(book):
    wb, _, _ = book
    assert wb.sheetnames[-2:] == ["Appendix - Build Plan", "Appendix - Target Views"]
    assert "Build Plan" not in wb.sheetnames and "Target Views" not in wb.sheetnames


def test_manual_checks_grouped_with_a_detail_sheet(book):
    _, plan, inc = book                                # in the Incorta Workbook
    groups, detail = inc["Manual Checks"], inc["Manual Check Detail"]
    assert [c.value for c in groups[1]][:5] == ["ID", "Risk", "Rule", "Cause", "Count"]
    assert groups.max_row - 1 == len(plan["manual_check_groups"]) and detail.max_row - 1 == len(plan["manual_checks"])
    assert plan["summary"]["manual_check_groups"] == len(plan["manual_check_groups"])
