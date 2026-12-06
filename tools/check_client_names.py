r"""Check that no client name appears in the files git tracks or is about to commit.

    python tools/check_client_names.py [--min-length 5] [--staged | --history]

The names are client, company and person names, never the model's table / column / measure names (those are
generic words such as Total Sales that any report and the neutral test fixtures use):
  * the private list docs/private/client_names.txt (git ignores docs/private/): one name per line, # comments;
  * the folder names in local paths of the Power Query sources of the files in samples/ and uploads/
    (C:\Users\<person>\OneDrive - <company>\<client>\...): the drive, the file name and generic folders
    (Users, Documents, Desktop, Downloads, Data ...) are skipped.

--history scans every commit instead (messages and diffs, `git log -p --all`). Prints file:line (or commit) and the
name for each hit and exits 1 when there is any. Reads only the model's metadata, never data rows.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

PRIVATE_LIST = ROOT / "docs" / "private" / "client_names.txt"
GENERIC_FOLDERS = {
    "users", "user", "documents", "my documents", "desktop", "downloads", "onedrive", "sharepoint", "data",
    "datasets", "dataset", "files", "file", "reports", "report", "power bi", "powerbi", "pbi", "source", "sources",
    "input", "inputs", "output", "outputs", "export", "exports", "import", "imports", "temp", "tmp", "shared",
    "public", "projects", "project", "work", "archive", "backup", "excel", "csv", "program files", "appdata",
    "local", "roaming", "sample", "samples", "uploads", "test", "tests", "new folder", "documents and settings",
    "client", "clients", "share", "shares", "shared documents", "general", "team", "teams",
}
# local paths: C:\a\b\file.csv or \\server\share\a\file.xlsx (as written in M, quotes may double the backslashes)
LOCAL_PATH = re.compile(r'(?:[A-Za-z]:[\\/]|\\\\)[^"\r\n]*')
GENERIC = {
    "date", "dates", "year", "month", "day", "week", "quarter", "amount", "total", "value", "values", "region",
    "country", "city", "state", "status", "type", "name", "code", "category", "product", "products", "customer",
    "customers", "sales", "store", "stores", "price", "quantity", "qty", "cost", "target", "currency", "key",
    "description", "number", "count", "brand", "entity", "group", "level", "measure", "measures", "table",
    "column", "calendar", "datetable", "month number", "monthname", "month name", "year month", "weekday",
    "average", "comment", "comments", "notes", "remarks", "unit", "units", "rate", "rates", "index", "sort",
    "order", "orders", "item", "items", "supplier", "vendor", "location", "warehouse", "inventory", "stock",
    "revenue", "profit", "margin", "discount", "channel", "segment", "source", "period", "flag", "label",
    "active", "inactive", "reference", "today", "timestamp", "placeholder", "printed", "created by", "display name",
    "fiscal year", "root cause", "conversion", "column1", "column2", "column3", "product code",
    "width", "height", "length", "weight", "volume", "chain", "prefix", "monthid", "itemid", "postalcode",
    "district", "store count", "sales ly",
}


def private_names() -> set[str]:
    """Client, company and person names listed by hand in docs/private/client_names.txt (never committed)."""
    if not PRIVATE_LIST.is_file():
        return set()
    return {ln.strip() for ln in PRIVATE_LIST.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.strip().startswith("#")}


def path_folders(text: str) -> set[str]:
    r"""Folder names in the local paths of a Power Query expression: C:\\Users\\<person>\\OneDrive - <company>
    \\<client>\\data.csv -> {person, company, client}. The drive, the file name and generic folders are skipped."""
    out = set()
    for m in LOCAL_PATH.finditer(text or ""):
        parts = [x.strip() for x in re.split(r"[\\/]+", m.group(0).replace("\\\\", "\\")) if x.strip()]
        if parts and re.fullmatch(r"[A-Za-z]:", parts[0]):
            parts = parts[1:]
        if parts and "." in parts[-1]:                       # the file name
            parts = parts[:-1]
        for x in parts:
            for name in (x, *x.split(" - ")[1:]):             # "OneDrive - <company>"
                name = name.strip()
                if name and name.lower() not in GENERIC_FOLDERS and not name.lower().startswith("onedrive"):
                    out.add(name)
    return out


def client_names(min_length: int) -> set[str]:
    from pbi_insights.extract.model import extract_model
    from pbi_insights.extract.package import open_package
    names = set(private_names())
    files = [p for d in ("samples", "uploads") for p in (ROOT / d).glob("**/*")
             if p.suffix.lower() in (".pbix", ".pbit")]
    for f in files:
        try:
            with open_package(f) as pkg:
                model = extract_model(pkg)
        except Exception as ex:  # noqa: BLE001 - one unreadable file must not stop the check
            print(f"(skipped {f.name}: {type(ex).__name__})", file=sys.stderr)
            continue
        texts = [t.get("m_expression") or "" for t in model.get("tables", [])]
        texts += [e.get("expression") or "" for e in model.get("expressions", []) if isinstance(e, dict)]
        for text in texts:
            names |= path_folders(str(text))
    out = set()
    for n in names:
        s = str(n).strip()
        if len(s) >= min_length and s.lower() not in GENERIC:
            out.add(s)
    return out


def tracked_files(staged: bool) -> list[Path]:
    cmd = ["git", "diff", "--cached", "--name-only"] if staged else ["git", "ls-files"]
    res = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, check=True)
    return [ROOT / x for x in res.stdout.splitlines() if x and (ROOT / x).is_file()]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--min-length", type=int, default=5)
    ap.add_argument("--staged", action="store_true", help="check only the staged files")
    ap.add_argument("--history", action="store_true", help="check every commit message and diff instead")
    args = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    names = client_names(args.min_length)
    if not names:
        print("No client names: no docs/private/client_names.txt and no local source paths in samples/ or "
              "uploads/, so nothing to check against.")
        return 0
    pats = [(n, re.compile(r"(?<![A-Za-z0-9_])" + re.escape(n) + r"(?![A-Za-z0-9_])", re.I)) for n in names]
    hits = 0
    if args.history:
        log = subprocess.run(["git", "log", "-p", "--all", "--format=commit %H%n%B"], cwd=ROOT, capture_output=True,
                             check=True).stdout.decode("utf-8", errors="replace")
        commit = ""
        for line in log.splitlines():
            if line.startswith("commit "):
                commit = line[7:15]
            for n, p in pats:
                if p.search(line):
                    print(f"{commit}: {n}: {line[:120]}")
                    hits += 1
        print(f"{len(names)} client names checked against every commit, {hits} hit(s).")
        return 1 if hits else 0
    for f in tracked_files(args.staged):
        if f.suffix.lower() in (".woff2", ".png", ".jpg", ".xlsx", ".pdf", ".zip"):
            continue
        try:
            lines = f.read_text(encoding="utf-8").splitlines()
        except (UnicodeDecodeError, OSError):
            continue
        for i, line in enumerate(lines, start=1):
            for n, p in pats:
                if p.search(line):
                    print(f"{f.relative_to(ROOT)}:{i}: {n}")
                    hits += 1
    print(f"{len(names)} client names checked, {hits} hit(s).")
    return 1 if hits else 0


if __name__ == "__main__":
    raise SystemExit(main())
