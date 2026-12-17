"""Layer boundaries: the source and the neutral core never import a target (pbi_insights.targets, pbi_insights.incorta),
not even lazily inside a function. Relative imports are resolved to their absolute module name."""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

PKG = Path(__file__).resolve().parents[1] / "pbi_insights"
CORE = ["extract", "powerquery", "sources", "analyze", "validation", "library"]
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


# target words per core file today; a count may stay or fall, never rise, and a file not listed must have none
TOOL_WORDS = re.compile(r"(?i)incorta|quicksight|tableau|qlik")
TOOL_WORDS_ALLOWED = {                    # A10: analyze/dax_translate.py fell from 10 to 0 and left the list
    "analyze/ir.py": 2,
    "analyze/querygen.py": 2,
    # A8: the reconcile result text "Extra rows in Incorta" and the key rows_incorta stay unchanged in Phase A
    "validation/__init__.py": 3,
    "validation/compare.py": 4,
    "pipeline.py": 21,
    # the neutral library (library/targets/** excluded): source keys (incorta-*) and pattern texts the planner reads
    "library/functions.yaml": 117,
    "library/patterns/additive_parts.yaml": 2,
    "library/patterns/aggregate.yaml": 12,
    "library/patterns/calculated_column.yaml": 5,
    "library/patterns/date_table.yaml": 4,
    "library/patterns/decide.yaml": 15,
    "library/patterns/filter_reach.yaml": 7,
    "library/patterns/filter_removal.yaml": 13,
    "library/patterns/lookup.yaml": 6,
    "library/patterns/multi_fact.yaml": 10,
    "library/patterns/mv_only.yaml": 5,
    "library/patterns/never_blank.yaml": 4,
    "library/patterns/per_entity.yaml": 7,
    "library/patterns/prior_period_mv.yaml": 3,
    "library/patterns/rank_topn.yaml": 7,
    "library/patterns/ratio.yaml": 6,
    "library/patterns/schema_prereq.yaml": 11,
    "library/patterns/scope_flag.yaml": 3,
    "library/patterns/selector.yaml": 19,
    "library/patterns/tab_class.yaml": 2,
    "library/patterns/time_shift.yaml": 24,
}
LIBRARY = PKG.parent / "library"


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


def test_core_tool_words_only_go_down():
    files = sorted(p for d in ("extract", "powerquery", "sources", "analyze", "validation") for p in (PKG / d).rglob("*.py")) + \
        [PKG / "pipeline.py"]
    counts = {f.relative_to(PKG).as_posix(): len(TOOL_WORDS.findall(f.read_text(encoding="utf-8"))) for f in files}
    lib_files = [LIBRARY / "functions.yaml", *sorted((LIBRARY / "patterns").glob("*.yaml")),
                 *sorted((LIBRARY / "sql").glob("*.sql"))]
    counts |= {f.relative_to(PKG.parent).as_posix(): len(TOOL_WORDS.findall(f.read_text(encoding="utf-8")))
               for f in lib_files}
    rose = {f: n for f, n in counts.items() if n > TOOL_WORDS_ALLOWED.get(f, 0)}
    assert not rose, f"target words rose (allowed: {[TOOL_WORDS_ALLOWED.get(f, 0) for f in rose]}): {rose}"
