"""Rewrite recorded decision files (decisions/incorta/<report stem>.json) to the stable Decision Log keys (rule id +
objects), or move them from the old place (decisions/<stem>.json) to the target's folder.

    python tools/migrate_decisions.py --move [--dry-run]       (prints counts only)
    python tools/migrate_decisions.py [--dry-run] [--only <text>]

For each decisions/<stem>.json with a Power BI file samples/<stem>.pbix / .pbit: the file is planned again, each
recorded key (a topic or a D# of an earlier run) is matched to its entry and renamed to the entry's key; the old file
is kept as <stem>.json.bak. Keys that match no entry stay as they are and are listed (the run reports them as
"recorded decision not applied"). decisions/ is git-ignored client material: the output names keys only.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def _plan(path: Path) -> dict:
    from pbi_insights.incorta.plan import build_plan
    from pbi_insights.pipeline import Options, analyze
    data = analyze(path, Options())
    return build_plan(data, report_name=path.stem, check_data=False, classify=True)


def migrate_file(rec_path: Path, samples: Path, dry_run: bool = False, plan_of=_plan) -> dict:
    """One recorded file -> {"file", "renamed": [(old, new)], "missed": [keys], "written": bool, "why"}."""
    from pbi_insights.incorta.decisions import migrate
    out = {"file": rec_path.name, "renamed": [], "missed": [], "written": False, "why": ""}
    src = next((samples / f"{rec_path.stem}{ext}" for ext in (".pbix", ".pbit", ".bim")
                if (samples / f"{rec_path.stem}{ext}").is_file()), None)
    if src is None:
        out["why"] = "no Power BI file with this name in the samples folder"
        return out
    recorded = json.loads(rec_path.read_text(encoding="utf-8"))
    new, out["renamed"], out["missed"] = migrate(recorded, plan_of(src).get("decisions") or [])
    if out["renamed"] and not dry_run:
        rec_path.with_suffix(".json.bak").write_text(json.dumps(recorded, indent=1, ensure_ascii=False),
                                                     encoding="utf-8")
        rec_path.write_text(json.dumps(new, indent=1, ensure_ascii=False), encoding="utf-8")
        out["written"] = True
    return out


def move_to_target(decisions: Path, target: str = "incorta", dry_run: bool = False) -> tuple[int, int]:
    """Move each decisions/<stem>.json to decisions/<target>/<stem>.json -> (moved, or to move in a dry run; kept).
    A file already in the target's folder is never overwritten: the old one stays (kept) and the run reads the
    target's. Backups (.bak) and other files stay where they are."""
    dest = Path(decisions) / target
    moved = kept = 0
    for f in sorted(Path(decisions).glob("*.json")):
        if (dest / f.name).exists():
            kept += 1
            continue
        if not dry_run:
            dest.mkdir(parents=True, exist_ok=True)
            f.replace(dest / f.name)
        moved += 1                                     # a dry run counts what it would move
    return moved, kept


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--decisions", default=str(ROOT / "decisions"))
    ap.add_argument("--samples", default=str(ROOT / "samples"))
    ap.add_argument("--only", default="")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--move", action="store_true", help="move decisions/<stem>.json to decisions/incorta/")
    args = ap.parse_args(argv)
    if args.move:
        moved, kept = move_to_target(Path(args.decisions), "incorta", args.dry_run)
        print(f"moved: {moved}, kept (already in incorta/): {kept}{' (dry run)' if args.dry_run else ''}")
        return 0
    d = Path(args.decisions)
    files = sorted(p for p in [*(d / "incorta").glob("*.json"), *d.glob("*.json")] if args.only.lower() in p.name.lower())
    for f in files:
        r = migrate_file(f, Path(args.samples), args.dry_run)
        if r["why"]:
            print(f"{r['file']}: skipped ({r['why']})")
            continue
        print(f"{r['file']}: {len(r['renamed'])} renamed, {len(r['missed'])} not matched"
              f"{' (written, old file kept as .bak)' if r['written'] else ''}")
        for old, new in r["renamed"]:
            print(f"    -> {new}")
        for k in r["missed"]:
            print(f"    recorded decision not applied: {k}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
