"""The planner's output must not depend on PYTHONHASHSEED: Python orders a set of strings by their hash, which changes
from one process to the next, so a set that reaches the output (a column list, a note) has to be sorted first.

Each run is a fresh process with its own seed (tools/corpus.py run_one: the canonical build plan, as in the corpus
golden files). The synthetic model is a general guard (a prior-month measure over six columns, the area of the first
such set found); the sets found so far only reached the output on real models, so with samples/ present
`-m corpus` runs every sample file under two seeds (`python tools/corpus.py stable` does the same, faster)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PARTS = ["Cost", "Units", "Tax", "Freight", "Discount", "Margin"]          # calculated columns of the fact
MEASURES = {"Total": " + ".join(f"SUM(Sales[{c}])" for c in PARTS),
            "Total PM": "CALCULATE([Total], DATEADD('Date'[Date], -1, MONTH))"}
RUN = ("import json, sys; sys.path.insert(0, sys.argv[1]); import corpus; "
       "print(json.dumps(corpus.run_one(sys.argv[2], check_data=False), sort_keys=True))")


def _m(table):
    return ["let", f'    Source = Sql.Database("srv", "db", [Query="select * from dbo.{table}"])', "in", "    Source"]


def tmsl() -> dict:
    """Sales sums six DAX calculated columns in a prior-month measure: the prior-period MV lists them."""
    cols = {"Sales": [("Day", "dateTime"), ("Region", "string"), ("Amount", "double")],
            "Date": [("Date", "dateTime"), ("Month", "string")]}
    tables = [{"name": t, "columns": [{"name": c, "dataType": d, "sourceColumn": c} for c, d in cs],
               "partitions": [{"name": "p", "source": {"type": "m", "expression": _m(t)}}],
               "measures": [{"name": k, "expression": v} for k, v in MEASURES.items()] if t == "Sales" else []}
              for t, cs in cols.items()]
    tables[0]["columns"] += [{"name": c, "type": "calculated", "dataType": "double",
                              "expression": f"Sales[Amount] * {i + 2}"} for i, c in enumerate(PARTS)]
    return {"model": {"tables": tables, "relationships": [
        {"name": "r1", "fromTable": "Sales", "fromColumn": "Day", "toTable": "Date", "toColumn": "Date"}]}}


def layout() -> dict:
    items = [("Sales", "Region", "Column"), ("Sales", "Total", "Measure"), ("Sales", "Total PM", "Measure")]
    selects = [{kind: {"Expression": {"SourceRef": {"Source": ent[0].lower()}}, "Property": prop},
                "Name": f"{ent}.{prop}"} for ent, prop, kind in items]
    cfg = {"name": "v1", "layouts": [{"position": {"x": 0, "y": 0, "width": 400, "height": 300}}],
           "singleVisual": {"visualType": "tableEx",
                            "projections": {"Values": [{"queryRef": f"{e}.{p}"} for e, p, _ in items]},
                            "prototypeQuery": {"Version": 2, "Select": selects,
                                               "From": [{"Name": "s", "Entity": "Sales", "Type": 0},
                                                        {"Name": "d", "Entity": "Date", "Type": 0}]}}}
    visual = {"x": 0, "y": 0, "z": 1, "width": 400, "height": 300, "config": json.dumps(cfg), "filters": "[]"}
    return {"sections": [{"name": "s0", "displayName": "Trend", "ordinal": 0, "width": 1280, "height": 720,
                          "filters": "[]", "config": "{}", "visualContainers": [visual]}]}


def _run(path: Path, seed: str) -> dict:
    env = {**os.environ, "PYTHONHASHSEED": seed}
    out = subprocess.run([sys.executable, "-c", RUN, str(REPO / "tools"), str(path)], env=env, cwd=REPO,
                         capture_output=True, text=True, encoding="utf-8", check=True)
    return json.loads(out.stdout.strip().splitlines()[-1])


@pytest.fixture(scope="module")
def pbit(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("stable") / "stable.pbit"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("DataModelSchema", json.dumps(tmsl()).encode("utf-16-le"))
        z.writestr("Report/Layout", json.dumps(layout()).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    return path


def test_planner_output_does_not_depend_on_the_hash_seed(pbit):
    runs = [_run(pbit, seed) for seed in ("1", "2", "3")]
    assert runs[0]["status"] == "runs", runs[0]["crash"]
    pm = next(m for m in runs[0]["plan"]["mvs"] if m["kind"] == "Prior-period MV")
    assert set(PARTS) <= set(pm["pm"]["summed"])                 # the set that used to come out in hash order
    assert runs[1] == runs[0] and runs[2] == runs[0]


SAMPLES = sorted(p for ext in ("*.pbix", "*.pbit") for p in (REPO / "samples").glob(ext))


@pytest.mark.corpus
@pytest.mark.skipif(not SAMPLES, reason="no samples/*.pbix")
@pytest.mark.parametrize("sample", SAMPLES, ids=[p.name for p in SAMPLES])
def test_sample_output_does_not_depend_on_the_hash_seed(sample):
    a, b = _run(sample, "1"), _run(sample, "2")
    assert a == b, "\n".join(_diff(a, b))


def _diff(a, b) -> list[str]:
    sys.path.insert(0, str(REPO / "tools"))
    import corpus
    return corpus.diff(a, b)
