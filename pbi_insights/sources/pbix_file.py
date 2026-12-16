"""Power BI files (.pbix / .pbit) and tabular model files (.bim) as a source: today's extract steps
(open_package -> parse_report -> extract_model -> analyze_sources) behind the SourceAdapter interface."""
from __future__ import annotations

from pathlib import Path

from ..analyze.sources import analyze_sources
from ..extract.layout import parse_report
from ..extract.model import extract_model
from ..extract.package import SUPPORTED_EXTENSIONS, open_package
from .base import SourceAdapter, SourceBundle, file_provenance


class SavedRows:
    """The rows a .pbix saves (VertiPaq, read by pbixray): the model's `_handle`."""

    def __init__(self, handle):
        self._handle = handle

    def get_table(self, name: str):
        return self._handle.get_table(name)


class PbixFileSource(SourceAdapter):
    kinds = SUPPORTED_EXTENSIONS

    def open(self, path: str | Path, progress=None) -> SourceBundle:
        say = progress or (lambda i, msg: None)
        say(0, f"Opening {Path(path).name}")
        pkg = open_package(path)
        try:
            say(1, "Reading report pages and visuals")
            report = parse_report(pkg)
            say(2, "Decoding the semantic model")
            model = extract_model(pkg)
        finally:
            pkg.close()
        say(3, "Decoding Power Query and native SQL")
        sources = analyze_sources(model)
        handle = model.get("_handle")              # kept in the model: profile and the targets' checks read it
        return SourceBundle(report, model, sources, SavedRows(handle) if handle is not None else None,
                            file_provenance(path))
