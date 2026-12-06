"""The website with the Incorta option (Flask test client): the run finishes; the page offers the migration workbook
and the package zip, never the Incorta Workbook on its own, and shows no Incorta tables (MV list, MV and join counts)
or Incorta hints; the zip holds <slug>_incorta_workbook.xlsx with the build sheets in build order; the migration
workbook has no Incorta sheet. The neutral dict model in the fast suite, the smallest file of samples/ in the corpus
suite (skipped without one)."""
from __future__ import annotations

import io
import time
import zipfile
from pathlib import Path

import pytest

openpyxl = pytest.importorskip("openpyxl")

from pbi_insights.incorta.sheets import SHEETS  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
ALWAYS = ["Decision Log", "Incorta Source Map", "Incorta Formula Columns", "Schema Prereqs", "Incorta MVs",
          "Incorta Joins", "Incorta Business Schema", "Presentation Variables", "Incorta Dashboard Filters",
          "Incorta Tabs", "Incorta Insights", "Incorta Measures", "Manual Checks", "Manual Check Detail"]


@pytest.fixture()
def client(tmp_path, monkeypatch):
    import app as webapp

    monkeypatch.setattr(webapp, "UPLOADS", tmp_path / "uploads")
    monkeypatch.setattr(webapp, "OUTPUTS", tmp_path / "outputs")
    webapp.app.config["TESTING"] = True
    return webapp.app.test_client()


def _upload(client, path: Path, seconds: int) -> dict:
    with open(path, "rb") as fh:
        r = client.post("/api/jobs", data={"file": (fh, path.name), "incorta": "on"},
                        content_type="multipart/form-data")
    assert r.status_code == 202, r.json
    end = time.time() + seconds
    while time.time() < end:
        job = client.get(f"/api/jobs/{r.json['id']}").json
        if job["status"] in ("done", "error"):
            return job
        time.sleep(0.2)
    raise AssertionError("the run did not finish")


def check_site(client, path: Path, seconds: int = 120) -> None:
    job = _upload(client, path, seconds)
    assert job["status"] == "done", job.get("error")
    d = job["downloads"]
    # the page offers the migration workbook and the package zip; nothing links the Incorta Workbook on its own
    assert set(d) == {"workbook", "json", "package"}
    assert "incorta_workbook" not in " ".join(d.values()).lower()
    script = (ROOT / "static" / "js" / "app.js").read_text(encoding="utf-8")
    page = (client.get("/").data.decode() + script).lower()
    assert "incorta workbook" not in page and "incorta_workbook" not in page
    assert '"Migration workbook (.xlsx)"' in script and '"Incorta package (.zip)"' in script
    # no Incorta tables or build instructions: the MV list, MV / join counts and Incorta hints are in the package
    v = job["view"]
    assert "mvs" not in v and "schema" not in v and not {"mvs", "joins"} & set(v["counts"])
    assert "incorta" not in " ".join(g["fix"] + " " + g["why"] for g in v["groups"]).lower()
    for gone in ("renderBuildPlan", "MVs to build", "Spark SQL for Incorta", "Builds from", "In Incorta use"):
        assert gone not in script, gone
    mig = client.get(d["workbook"])
    assert mig.status_code == 200 and "_migration_inventory.xlsx" in mig.headers["Content-Disposition"]
    zipped = client.get(d["package"])
    assert zipped.status_code == 200 and "_incorta_outputs.zip" in zipped.headers["Content-Disposition"]
    # the migration workbook has no Incorta sheet
    wb = openpyxl.load_workbook(io.BytesIO(mig.data), read_only=True)
    assert not set(wb.sheetnames) & set(SHEETS)
    assert wb.sheetnames[:2] == ["Plan", "Tabs"]
    # the zip holds the Incorta Workbook: Overview, then the build sheets in build order
    with zipfile.ZipFile(io.BytesIO(zipped.data)) as z:
        names = [n for n in z.namelist() if n.endswith("_incorta_workbook.xlsx")]
        assert len(names) == 1 and "/" not in names[0]
        assert not [n for n in z.namelist() if n.endswith("_incorta_build_plan.xlsx")]
        inc = openpyxl.load_workbook(io.BytesIO(z.read(names[0])), read_only=True)
    assert inc.sheetnames[0] == "Overview" and inc.sheetnames[1:] == [n for n in SHEETS if n in inc.sheetnames]
    assert set(ALWAYS) <= set(inc.sheetnames)


def test_the_site_offers_the_workbook_and_the_package_dict_model(client, pbit):
    check_site(client, pbit)


@pytest.mark.corpus
def test_the_site_offers_the_workbook_and_the_package_corpus(client):
    files = [p for p in (ROOT / "samples").glob("*") if p.suffix.lower() in (".pbix", ".pbit")]
    if not files:
        pytest.skip("needs a Power BI file in samples/")
    check_site(client, min(files, key=lambda p: (p.stat().st_size, p.name)), seconds=1800)
