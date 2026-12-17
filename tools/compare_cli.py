"""Compare the CLI's Incorta package of one sample file built by two code trees: this repo's HEAD (branch) and the
HEAD of another worktree (--main). A file is named only by its numbered ID (the order of tools/corpus.py); the
output is the ID and same / different per item. The CLI's own output is never shown (it holds the path).

    python tools/compare_cli.py --file N --main ../pbi-main [--samples samples]

Each tree is exported with git archive (committed files only: no .env, no decisions/) and run in a temp folder with
the settings variables cleared. Items: zip members, .sql SHA-256, Incorta Workbook cells, PDF content streams;
timestamps (yyyy-mm-dd hh:mm) count as equal. Exit 0: all same; 1: a difference or a failed run; 2: no such file.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from corpus import SAMPLES, sample_files  # noqa: E402

STAMP = re.compile(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(:\d{2})?")
CLEARED = ("PBI_", "LLM_", "ANTHROPIC_", "INCORTA_", "TAB_MV_", "PERIOD_MV_")    # settings a run must not inherit


def resolve(n: int, folder: Path = SAMPLES) -> Path | None:
    """The path of sample file N (1-based, corpus.py order), or None."""
    files = sample_files(Path(folder))
    return files[n - 1] if 1 <= n <= len(files) else None


def _export(repo: Path, dest: Path) -> None:
    data = subprocess.run(["git", "-C", str(repo), "archive", "--format=tar", "HEAD"], capture_output=True,
                          check=True, timeout=300).stdout
    with tarfile.open(fileobj=io.BytesIO(data)) as t:      # our own repository's files, not an upload
        t.extractall(dest, **({"filter": "data"} if hasattr(tarfile, "data_filter") else {}))


def _run_cli(tree: Path, src: Path, out: Path) -> int:
    env = {k: v for k, v in os.environ.items() if not k.startswith(CLEARED)}
    res = subprocess.run([sys.executable, "-m", "pbi_insights", str(src), "--out", str(out), "--incorta", "--quiet"],
                         cwd=tree, env=env, capture_output=True, timeout=600)    # output kept: it names the file
    return res.returncode


def _cells(raw: bytes) -> list:
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(raw))
    return [(ws.title, c.coordinate, STAMP.sub("<T>", c.value) if isinstance(c.value, str) else c.value)
            for ws in wb for row in ws.iter_rows() for c in row if c.value is not None]


def _pdf(raw: bytes) -> tuple[list, list]:
    import pymupdf
    doc = pymupdf.open(stream=raw, filetype="pdf")
    return [p.read_contents() for p in doc], [STAMP.sub("<T>", p.get_text()) for p in doc]


def compare(za: Path, zb: Path) -> list[tuple[str, str]]:
    """(item, "same" | "same apart from timestamps" | "different") for the two packages."""
    a, b = zipfile.ZipFile(za), zipfile.ZipFile(zb)
    na, nb = sorted(a.namelist()), sorted(b.namelist())
    common = sorted(set(na) & set(nb))
    out = [("zip members", "same" if na == nb else "different")]
    sql = [n for n in common if n.endswith(".sql")]
    out.append((".sql SHA-256", "same" if all(hashlib.sha256(a.read(n)).digest() == hashlib.sha256(b.read(n)).digest()
                                             for n in sql) else "different"))
    wbs = [n for n in common if n.endswith("_incorta_workbook.xlsx")]
    out.append(("Incorta Workbook cells", "same" if wbs and all(_cells(a.read(n)) == _cells(b.read(n)) for n in wbs)
                else "different"))
    pdfs, verdict = [n for n in common if n.endswith(".pdf")], "same"
    for n in pdfs:
        (sa, ta), (sb, tb) = _pdf(a.read(n)), _pdf(b.read(n))
        if sa != sb:
            verdict = "same apart from timestamps" if ta == tb and verdict == "same" else "different"
    out.append(("PDF content streams", verdict if pdfs else "different"))
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--file", type=int, required=True, help="numbered ID of the sample file (corpus.py order)")
    ap.add_argument("--main", required=True, help="path of the main worktree")
    ap.add_argument("--samples", default=str(SAMPLES), help="folder of the Power BI files (default: samples/)")
    args = ap.parse_args(argv)
    n = args.file
    src = resolve(n, Path(args.samples))
    if src is None:
        print(f"file {n}: no such file")
        return 2
    try:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            codes, zips = {}, {}
            for side, repo in (("main", Path(args.main)), ("branch", ROOT)):
                tree, out = tmp / side / "tree", tmp / side / "out"
                tree.mkdir(parents=True)
                _export(repo, tree)
                codes[side] = _run_cli(tree, src.resolve(), out)
                zips[side] = next(out.rglob("*.zip"), None)
            print(f"file {n}: CLI exit main {codes['main']}, branch {codes['branch']}")
            if any(codes.values()) or None in zips.values():
                return 1
            items = compare(zips["main"], zips["branch"])
    except Exception as ex:  # noqa: BLE001 - the message could hold a path: the type only
        print(f"file {n}: comparison failed ({type(ex).__name__})")
        return 1
    for item, verdict in items:
        print(f"file {n}: {item}: {verdict}")
    return 0 if all(v != "different" for _, v in items) else 1


if __name__ == "__main__":
    sys.exit(main())
