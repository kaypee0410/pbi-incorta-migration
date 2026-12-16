"""The source adapter interface: a file (or, later, a service) opens into one SourceBundle.

SourceBundle: the report layout, the semantic model, the decoded Power Query sources, the saved rows (a DataProvider,
or None when the source saves none) and the provenance of what was read (SHA-256, size, extractor version).
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from .. import __version__


class DataProvider(Protocol):
    """The rows a source saves, one table at a time (column names as the model has them)."""

    def get_table(self, name: str) -> Any:            # a pandas DataFrame
        ...


@dataclass
class SourceBundle:
    report: dict
    model: dict
    sources: dict
    data: DataProvider | None = None
    provenance: dict = field(default_factory=dict)


class SourceAdapter:
    """Opens one kind of source. `progress(step, message)` reports the pipeline steps it runs (0-3)."""

    kinds: tuple[str, ...] = ()

    def open(self, path: str | Path, progress=None) -> SourceBundle:
        raise NotImplementedError


def file_provenance(path: str | Path) -> dict:
    """SHA-256 and size of the file as read, and the version of the extractor that read it."""
    digest, size = hashlib.sha256(), 0
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
            size += len(chunk)
    return {"sha256": digest.hexdigest(), "size": size, "extractor_version": __version__}
