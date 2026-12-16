"""The source adapter (pbi_insights.sources): one SourceBundle per file, with provenance and, when the file saves
rows, a DataProvider. Synthetic conftest model only."""
from __future__ import annotations

import hashlib
import json

from conftest import tmsl

from pbi_insights import __version__


def test_pbix_adapter_bundle_has_provenance(pbit):
    from pbi_insights.sources.pbix_file import PbixFileSource
    bundle = PbixFileSource().open(pbit)
    raw = pbit.read_bytes()
    assert bundle.provenance == {"sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw),
                                 "extractor_version": __version__}
    assert [t["name"] for t in bundle.model["tables"]] == ["Sales", "Store"]
    assert bundle.report["pages"] and bundle.sources
    assert bundle.data is None                          # a .pbit saves no rows, as today


def test_bim_has_no_data_provider(tmp_path):
    from pbi_insights.sources.pbix_file import PbixFileSource
    bim = tmp_path / "model.bim"
    bim.write_text(json.dumps(tmsl()), encoding="utf-8")
    bundle = PbixFileSource().open(bim)
    assert bundle.data is None
    assert [t["name"] for t in bundle.model["tables"]] == ["Sales", "Store"]
    assert bundle.provenance["size"] == bim.stat().st_size


def test_saved_rows_become_the_data_provider(pbit, monkeypatch):
    """A model read from saved rows (a .pbix: pbixray handle) gives a DataProvider over the same handle."""
    import pandas as pd

    from pbi_insights.extract.model import from_tmsl
    from pbi_insights.sources import pbix_file

    class Handle:
        def get_table(self, name):
            return pd.DataFrame({"name": [name]})

    handle = Handle()
    monkeypatch.setattr(pbix_file, "extract_model", lambda pkg: {**from_tmsl(tmsl()), "_handle": handle})
    bundle = pbix_file.PbixFileSource().open(pbit)
    assert bundle.data is not None
    assert bundle.data.get_table("Sales")["name"].tolist() == ["Sales"]
    assert bundle.model["_handle"] is handle            # today's readers (profile, verify) keep the handle
