"""The IR contract (analyze/ir.py): to_json / from_json round trip, the shape fingerprint (no names, no literals, the
same for a renamed model and under any hash seed) and the contract fields of the analysis output."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from conftest import ROOT, layout, tmsl, write_pbit

# synthetic names: each original name -> a distinctive one (longest first, so "Big Stores" goes before "Big"; the
# DAX function TOTALYTD is kept, it holds the measure name YTD)
RENAME = [("TOTALYTD", "TOTALYTD"), ("Big Stores", "Qlorp Zyzzy"), ("Per Area", "Vexnor Pa"), ("Stores", "Zorbulon"),
          ("StoreID", "Kwyjibo Id"), ("Store", "Xandrite"), ("Sales", "Plumbix"), ("Scenario", "Grumtha Sc"),
          ("Amount", "Wobblequ Am"),
          ("Region", "Fizzgig Rg"), ("Area", "Snorklax Ar"), ("Size", "Brindlew Sz"), ("Unused", "Quuxable"),
          ("Total", "Jabberwo"), ("Var %", "Vorpalx %"), ("YTD", "Mimsyb"), ("TY", "Tumtumq"), ("LY", "Lyrebx"),
          ("Day", "Frumious Dy"), ('\\"Big\\"', '\\"Bandersn\\"'), ('\\"Small\\"', '\\"Slithyto\\"'),
          ("] = 1)", "] = 7)"), ("] = 2)", "] = 9)"), ("> 100", "> 357")]
DISTINCT = [new.strip('\\"').split(" ")[0] for old, new in RENAME if old != new and any(ch.isalpha() for ch in new)] \
    + ["357"]


def _renamed(text: str) -> str:
    for i, (old, _) in enumerate(RENAME):           # two passes through placeholders: no name is renamed twice
        text = text.replace(old, f"\x00{i}\x00")
    for i, (_, new) in enumerate(RENAME):
        text = text.replace(f"\x00{i}\x00", new)
    return text


def _write_renamed(path: Path) -> Path:
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("DataModelSchema", _renamed(json.dumps(tmsl())).encode("utf-16-le"))
        z.writestr("Report/Layout", _renamed(json.dumps(layout())).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    return path


def _analyze(path: Path) -> dict:
    from pbi_insights.pipeline import Options, analyze
    return analyze(path, Options())


def _irs(data: dict) -> list:
    out = [m["translation"].ir for m in data["measures"]]
    for p in data["plans"]:
        out += [getattr(x, "ir", None) for x in list(p.get("measures") or []) + list(p.get("filters") or [])]
    return [x for x in out if x is not None]


def test_roundtrip_every_measure(pbit):
    from pbi_insights.analyze import ir
    irs = _irs(_analyze(pbit))
    assert len(irs) >= 9 and any(isinstance(n, ir.TimeShift) for x in irs for n in ir.walk(x))
    for node in irs:
        doc = json.loads(json.dumps(ir.to_json(node)))           # plain JSON
        back = ir.from_json(doc)
        assert back == node and ir.to_json(back) == doc           # the second covers TimeShift.joins (compare=False)
        assert ir.ptd_ready(back) == ir.ptd_ready(node)


def test_ir_contract_matches_its_schema(pbit):
    jsonschema = pytest.importorskip("jsonschema")
    from pbi_insights.analyze import ir
    schema = json.loads((ROOT / "pbi_insights" / "contracts" / "ir.schema.json").read_text(encoding="utf-8"))
    assert schema["properties"]["ir_version"]["const"] == ir.IR_VERSION
    from dataclasses import fields
    assert {k: sorted(v["properties"]) for k, v in schema["$defs"].items() if k not in ("node", "value")} == \
        {k: sorted(["type"] + [f.name for f in fields(c)]) for k, c in ir._NODES.items()}     # every node, every field
    nodes = [ir.to_json(n) for n in _irs(_analyze(pbit))]
    jsonschema.validate({"ir_version": ir.IR_VERSION, "nodes": nodes}, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"ir_version": ir.IR_VERSION, "nodes": [{"type": "NotANode"}]}, schema)
    with pytest.raises(ValueError):
        ir.from_json({"type": "NotANode"})


# IR_VERSION -> SHA-256 of contracts/ir.schema.json (line endings as LF): a schema change needs a new version and entry
SCHEMA_SHA256 = {"1": "fbe903c156c817d58b8749fb11e6f7f14eeb93d2aeaca3f98e1d5befdbc6f2d3"}


def test_ir_schema_version_pinned():
    import hashlib
    from pbi_insights.analyze.ir import IR_VERSION
    raw = (ROOT / "pbi_insights" / "contracts" / "ir.schema.json").read_bytes().replace(b"\r\n", b"\n")
    assert SCHEMA_SHA256.get(IR_VERSION) == hashlib.sha256(raw).hexdigest(), \
        "ir.schema.json changed: bump IR_VERSION and add its hash to SCHEMA_SHA256"


def test_fingerprint_rename_invariant(pbit, tmp_path):
    from pbi_insights.analyze.ir import fingerprint
    a, b = _analyze(pbit), _analyze(_write_renamed(tmp_path / "renamed.pbit"))
    fa = [m["fingerprint"] for m in a["measures"]]
    assert fa == [m["fingerprint"] for m in b["measures"]]
    assert fa == [fingerprint(m["translation"].ir) for m in a["measures"]]
    assert all(f.startswith("fp1:") and len(f) == 4 + 64 for f in fa) and len(set(fa)) > 5   # shapes still differ


def test_fingerprint_has_no_identifiers(tmp_path):
    from pbi_insights.analyze.ir import _shape, fingerprint
    data = _analyze(_write_renamed(tmp_path / "renamed.pbit"))
    names = [m["name"] for m in data["measures"]]
    assert any("Zorbulon" in n for n in names)                    # the renamed model was read
    for x in _irs(data):
        text = json.dumps(_shape(x), ensure_ascii=False) + fingerprint(x)
        assert not [w for w in DISTINCT if w in text]


def test_fingerprint_is_the_same_under_any_hash_seed(pbit):
    code = ("import sys; sys.path.insert(0, 'tests'); from test_ir_roundtrip import _analyze; "
            "from pathlib import Path; "
            "print(','.join(m['fingerprint'] for m in _analyze(Path(sys.argv[1]))['measures']))")
    outs = {subprocess.run([sys.executable, "-c", code, str(pbit)], cwd=ROOT, capture_output=True, text=True,
                           check=True, env={**os.environ, "PYTHONHASHSEED": s}).stdout for s in ("0", "1", "4242")}
    assert len(outs) == 1 and outs.pop().count("fp1:") == 9


def test_analysis_carries_the_contract_fields(pbit):
    from pbi_insights.analyze.ir import IR_VERSION
    from pbi_insights.pipeline import _jsonable
    data = _analyze(pbit)
    assert data["ir_version"] == IR_VERSION and data["pattern_match_errors"] == []
    assert set(data["provenance"]) == {"sha256", "size", "extractor_version"}
    doc = json.loads(json.dumps(_jsonable(data["measures"][0])))
    assert doc["translation"]["ir"]["type"] == "Agg"                # contract JSON, never repr text
