"""Layer boundaries: the source and the neutral core never import a target (pbi_insights.targets, pbi_insights.incorta),
not even lazily inside a function. Relative imports are resolved to their absolute module name."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

PKG = Path(__file__).resolve().parents[1] / "pbi_insights"
CORE = ["extract", "analyze", "library"]
TARGETS = ("pbi_insights.targets", "pbi_insights.incorta")


def _imports(source: str, package: list[str]) -> list[str]:
    """Every module name an import in `source` (a module of `package`) can load: `from a import b` gives a and a.b
    (b may be a module)."""
    out = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            out += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = package[:len(package) - node.level + 1] if node.level else []
            mod = ".".join(base + ([node.module] if node.module else []))
            out += [mod] + [f"{mod}.{a.name}" for a in node.names]
    return out


def _is_target(name: str) -> bool:
    return any(name == t or name.startswith(t + ".") for t in TARGETS)


@pytest.mark.parametrize("layer", CORE)
def test_core_never_imports_targets(layer):
    bad = []
    for py in sorted((PKG / layer).rglob("*.py")):
        rel = py.relative_to(PKG.parent)
        names = _imports(py.read_text(encoding="utf-8"), list(rel.with_suffix("").parts[:-1]))
        bad += [f"{rel.as_posix()}: {n}" for n in names if _is_target(n)]
    assert not bad, "\n".join(bad)


def test_import_resolution():
    """Relative and lazy imports of a target are seen (the cases a plain text search would miss)."""
    core = ["pbi_insights", "analyze"]
    assert any(map(_is_target, _imports("def f():\n    from ..incorta import plan\n", core)))
    assert any(map(_is_target, _imports("from .. import targets\n", core)))
    assert any(map(_is_target, _imports("import pbi_insights.targets.registry\n", core)))
    assert not any(map(_is_target, _imports("from .ir import walk\nfrom ..library import lib\n", core)))
    assert not _is_target("pbi_insights.incorta_extra")
