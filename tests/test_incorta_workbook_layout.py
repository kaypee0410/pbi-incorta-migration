"""The workbook split is layout only. The Incorta sheets moved from the migration workbook to the Incorta Workbook
(<slug>_incorta_workbook.xlsx in the package, replacing the build-plan workbook): every cell of every moved sheet is
identical to the release before the split (value, number format, font, fill, alignment, column widths, row heights,
freeze panes, filters, merged cells, links), and so is every sheet that stays in the migration workbook (the Plan
sheet apart, where the Incorta sections became one neutral line; REMOVED_COLUMNS apart, the Incorta columns that
duplicate the Incorta Workbook; NEUTRAL_NOTES apart, the Incorta wording of measure notes, kept in the package now). The Overview keeps its rows (only its title changed).

Before = the code of BASE (git archive), after = this tree, both run on the same file in a subprocess with the same
library (PBI_LIBRARY_DIR: the evidence counts are data, not layout; BASE reads it merged, in its one-folder layout)
and the same hash seed. Both plans must be
identical first, so a sheet that differs can only be layout. A neutral dict model in the fast suite; the two smallest
files of samples/ in the corpus suite (skipped without them)."""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

openpyxl = pytest.importorskip("openpyxl")

from pbi_insights.incorta.sheets import SHEETS  # noqa: E402
from pbi_insights.pipeline import PATTERN_NOTES  # noqa: E402
from pbi_insights.targets.incorta.adapter import NOTE_ADVICE  # noqa: E402

from test_incorta_tabs import model_and_layout  # noqa: E402

BASE = "v0.2.0"                  # the last release with the Incorta sheets in the migration workbook
ROOT = Path(__file__).resolve().parents[1]
RUN = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from pbi_insights.pipeline import Options, run
res = run(Path(sys.argv[2]), Path(sys.argv[3]), Options(incorta=True, incorta_check=False))
print(json.dumps({"workbook": str(res.workbook), "zip": str(res.incorta_zip)}))
"""


@pytest.fixture(scope="module")
def base_tree(tmp_path_factory):
    try:
        tar = subprocess.run(["git", "archive", BASE, "pbi_insights"], cwd=ROOT, capture_output=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        pytest.skip(f"git or the tag {BASE} is not available")
    d = tmp_path_factory.mktemp("base_tree")
    with tarfile.open(fileobj=io.BytesIO(tar.stdout)) as t:
        t.extractall(d, filter="data")
    _flat_library(d / "library")
    return d


def _flat_library(root: Path) -> None:
    """This tree's library merged with Incorta (load("incorta")), written in BASE's one-folder layout
    (incorta_capabilities.yaml, implementations inside the patterns, one sql/ folder)."""
    import yaml
    from pbi_insights.library import load
    L = load("incorta")
    for rel, doc in L.documents().items():
        f = root / ("incorta_capabilities.yaml" if rel.endswith("/capabilities.yaml") else rel)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True), encoding="utf-8")
    (root / "sql").mkdir(exist_ok=True)
    for d in L.sql_dirs:
        for f in Path(d).glob("*.sql"):
            shutil.copyfile(f, root / "sql" / f.name)
    shutil.copyfile(ROOT / "library" / "schema.json", root / "schema.json")


def _run(tree: Path, src: Path, out: Path) -> dict:
    out.mkdir(parents=True)
    lib_dir = tree / "library" if (tree / "library" / "incorta_capabilities.yaml").is_file() else ROOT / "library"
    env = dict(os.environ, PYTHONHASHSEED="0", PBI_LIBRARY_DIR=str(lib_dir))
    res = subprocess.run([sys.executable, "-c", RUN, str(tree), str(src), str(out)], cwd=out, env=env,
                         capture_output=True, text=True, timeout=1800)
    assert res.returncode == 0, res.stderr[-2000:]
    paths = json.loads(res.stdout.strip().splitlines()[-1])
    folder = Path(paths["zip"]).parent
    plan = next(folder.rglob("*_incorta_plan.json"))
    return {"migration": Path(paths["workbook"]), "folder": folder, "zip": Path(paths["zip"]),
            "incorta": next(iter(folder.rglob("*_incorta_build_plan.xlsx")), None)
            or next(iter(folder.rglob("*_incorta_workbook.xlsx")), None), "plan": json.loads(plan.read_text("utf-8"))}


def _color(c) -> str:
    return "" if c is None else str(c.rgb if isinstance(c.rgb, str) else (c.theme, c.tint, c.indexed))


LATER_COLUMNS = ("Joins used",)                  # columns added after BASE (one measure's joins): not compared
# Incorta columns the migration workbook dropped after BASE (they are in the Incorta Workbook), by sheet; the
# Measures header is BASE's name for "Incorta formula"
REMOVED_COLUMNS = {"Tabs": ("Incorta class", "Why MV"), "Measures": ("Incorta (draft)",),
                   "Appendix - Build Plan": ("Incorta",)}
# the Incorta wording of a pattern note BASE showed in the migration workbook -> its neutral text now (A5 follow-ups)
NEUTRAL_NOTES = {PATTERN_NOTES[k].removesuffix(end) + inc: PATTERN_NOTES[k] for k, (end, inc) in NOTE_ADVICE.items()}
PACKAGE_LINE = ("Each selected target's build is in its own package, next to this workbook (one folder and one zip "
                "per target).")


def snap(ws, skip=(), drop=(), neutral=False) -> dict:
    """Everything a sheet shows: each cell's value and look, the column widths, row heights, panes, merges, links.
    A column added after BASE (LATER_COLUMNS) or named in drop is left out and the columns after it move back one;
    formula text is compared in the base tag's DIVIDE form (_formula_text); neutral: NEUTRAL_NOTES applied."""
    from openpyxl.utils import get_column_letter
    later = sorted(c.column for c in ws[1] if c.value in LATER_COLUMNS + tuple(drop)) if ws.max_row else []

    def col(i: int) -> int | None:
        return None if i in later else i - sum(1 for j in later if j < i)
    cells = {}
    for row in ws.iter_rows():
        for c in row:
            if c.coordinate in skip or (c.value is None and not c.has_style) or col(c.column) is None:
                continue
            value = _formula_text(c.value)               # DIVIDE's blank test in the base tag's form
            for inc, neu in NEUTRAL_NOTES.items() if neutral and isinstance(value, str) else ():
                value = value.replace(inc, neu)
            cells[f"{get_column_letter(col(c.column))}{c.row}"] = (
                value, c.number_format, c.font.b, c.font.i, c.font.sz, _color(c.font.color),
                c.fill.fill_type, _color(c.fill.fgColor), c.alignment.wrap_text,
                c.alignment.vertical, c.alignment.horizontal, c.hyperlink.target if c.hyperlink else None)
    from openpyxl.utils import column_index_from_string, range_boundaries
    widths = {get_column_letter(col(column_index_from_string(k))): v.width
              for k, v in ws.column_dimensions.items() if col(column_index_from_string(k)) is not None}
    flt = ws.auto_filter.ref
    if flt and later:
        c1, r1, c2, r2 = range_boundaries(flt)
        flt = f"{get_column_letter(c1)}{r1}:{get_column_letter(c2 - len(later))}{r2}"
    return {"cells": cells, "widths": widths,
            "heights": {k: v.height for k, v in ws.row_dimensions.items() if v.height},
            "freeze": ws.freeze_panes, "filter": flt, "merged": sorted(map(str, ws.merged_cells.ranges)),
            "grid": ws.sheet_view.showGridLines}


def _row_of(ws, label) -> int:
    return next(c.row for c in ws["A"] + ws["B"] if c.value == label)


_DIVIDE = re.compile(r"if\(or\(isNull\(")


def _formula_text(v):
    """Formula text with DIVIDE's blank test (if(or(isNull(y), y = 0), alt, x / y), later than the base tag) written
    in the base tag's form (if(y != 0, x / y, alt)): the comparison is about the layout, not the formulas."""
    if isinstance(v, dict):
        return {k: _formula_text(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_formula_text(x) for x in v]
    if not isinstance(v, str) or "isNull(" not in v:
        return v
    out, i = [], 0
    for m in _DIVIDE.finditer(v):
        if m.start() < i:
            continue
        args, end = _args(v, m.start() + 2)
        test = _args(args[0], 2)[0] if args and len(args) == 3 and args[0].startswith("or(") else None
        if not (test and len(test) == 2 and test[0] == f"isNull({test[1][:-4]})" and test[1].endswith(" = 0")):
            continue
        y = test[1][:-4]
        out += [v[i:m.start()], f"if({_formula_text(y)} != 0, {_formula_text(args[2])}, {args[1]})"]
        i = end
    return "".join(out) + v[i:] if out else v


def _args(s: str, i: int):
    """s[i] == '(': the top-level arguments and the index after the closing parenthesis."""
    depth, start, out, q = 0, i + 1, [], None
    for j in range(i, len(s)):
        c = s[j]
        if q:
            q = None if c == q else q
        elif c == '"':
            q = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return out + [s[start:j].strip()], j + 1
        elif c == "," and depth == 1:
            out.append(s[start:j].strip())
            start = j + 1
    return None, len(s)


def _plan_core(plan: dict) -> dict:
    out = {k: _formula_text(v) for k, v in plan.items() if k not in ("generated_at",)}
    out["measures"] = [{k: v for k, v in m.items() if k != "joins_used"} for m in out.get("measures") or []]
    return out


def check_split(before: dict, after: dict) -> list[str]:
    """The proof, as the list of sheets compared (an assertion fails on the first difference)."""
    assert _plan_core(before["plan"]) == _plan_core(after["plan"]), "the plans differ: not a layout-only comparison"
    old_mig, old_bp = openpyxl.load_workbook(before["migration"]), openpyxl.load_workbook(before["incorta"])
    new_mig, new_inc = openpyxl.load_workbook(after["migration"]), openpyxl.load_workbook(after["incorta"])
    assert after["incorta"].name.endswith("_incorta_workbook.xlsx")
    assert not list(after["folder"].rglob("*_incorta_build_plan.xlsx"))
    moved = [n for n in old_mig.sheetnames if n in SHEETS]
    assert sorted(moved) == sorted(n for n in old_bp.sheetnames if n != "Overview")
    # the Incorta Workbook: Overview, then the moved sheets in build order
    assert new_inc.sheetnames == ["Overview"] + [n for n in SHEETS if n in moved]
    compared = []
    for name in moved:
        assert snap(new_inc[name]) == snap(old_mig[name]), name
        assert snap(new_inc[name]) == snap(old_bp[name]), name
        compared.append(name)
    gen_old, gen_new = _row_of(old_bp["Overview"], "Generated"), _row_of(new_inc["Overview"], "Generated")
    assert gen_old == gen_new
    skip = ("A1", f"B{gen_new}")                     # the title (Incorta Workbook) and the run time
    assert snap(new_inc["Overview"], skip) == snap(old_bp["Overview"], skip)
    assert new_inc["Overview"]["A1"].value == "Incorta Workbook"
    # the migration workbook: the same sheets without the Incorta ones, unchanged but for REMOVED_COLUMNS; the Plan
    # sheet up to its summary
    assert new_mig.sheetnames == [n for n in old_mig.sheetnames if n not in SHEETS]
    for name, cols in REMOVED_COLUMNS.items():
        old_head = [c.value for c in old_mig[name][1]]
        assert all(h in old_head for h in cols), (name, cols)       # the columns BASE had, by their BASE names
    for name in new_mig.sheetnames:
        if name != "Plan":
            assert snap(new_mig[name]) == snap(old_mig[name], drop=REMOVED_COLUMNS.get(name, ()), neutral=True), name
            compared.append(name)
    old_plan, new_plan = old_mig["Plan"], new_mig["Plan"]
    gen = next(c.row for c in old_plan["B"] if c.value == "Generated")
    width = max(old_plan.max_column, new_plan.max_column)
    for r in range(1, gen):                          # the summary rows above the run time
        assert [new_plan.cell(r, c).value for c in range(1, width + 1)] == \
               [old_plan.cell(r, c).value for c in range(1, width + 1)], f"Plan row {r}"
    assert new_plan.cell(gen + 2, 2).value == PACKAGE_LINE
    with zipfile.ZipFile(after["zip"]) as z:
        assert after["incorta"].name in z.namelist()
    return compared


def test_the_split_moves_the_sheets_unchanged_dict_model(base_tree, tmp_path):
    src = tmp_path / "layout_demo.pbit"
    m, lay = model_and_layout()
    with zipfile.ZipFile(src, "w") as z:
        z.writestr("DataModelSchema", json.dumps(m).encode("utf-16-le"))
        z.writestr("Report/Layout", json.dumps(lay).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    compared = check_split(_run(base_tree, src, tmp_path / "before"), _run(ROOT, src, tmp_path / "after"))
    assert {"Decision Log", "Incorta Tabs", "Schema Prereqs", "Incorta Insights", "Manual Checks"} <= set(compared)


def _smallest_samples(n: int) -> list[Path]:
    files = [p for p in (ROOT / "samples").glob("*") if p.suffix.lower() in (".pbix", ".pbit")]
    return sorted(files, key=lambda p: (p.stat().st_size, p.name))[:n]


@pytest.mark.corpus
@pytest.mark.parametrize("i", [0, 1])
def test_the_split_moves_the_sheets_unchanged_corpus(base_tree, tmp_path, i):
    files = _smallest_samples(2)
    if len(files) <= i:
        pytest.skip("needs two Power BI files in samples/")
    compared = check_split(_run(base_tree, files[i], tmp_path / "before"), _run(ROOT, files[i], tmp_path / "after"))
    assert "Incorta Insights" in compared and "Decision Log" in compared
