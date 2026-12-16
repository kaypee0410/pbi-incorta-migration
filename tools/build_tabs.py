"""Classify each report tab (page) for the Incorta build: static, direct, result-set or tab-mv, from the Incorta home
of each measure (pbi_insights.targets.incorta.homes), with the DAX closure, facts, dimensions, grain, slicer paths,
checks and a TODO list per tab.

    python tools/build_tabs.py samples/MyReport.pbix [--out outputs]

Runs pipeline.analyze (no data reading) and writes <out>/<stem>_tabs/tab-closure.json (every tab) and
<out>/<stem>_tabs/<tab-slug>/brief.md. Settings come from .env (INCORTA_RESULT_SETS, INCORTA_MULTI_FACT,
TAB_MV_REUSE_MIN; see .env.example). Metadata only: names, DAX and filter conditions, no data rows.
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from pbi_insights.targets.incorta.homes import HOME_ORDER, TODO, IncortaSettings  # noqa: E402
from pbi_insights.targets.incorta.tabs import CLASSES, tab_closure, write_tabs  # noqa: E402
from pbi_insights.pipeline import analyze  # noqa: E402


def build_tabs(path: Path, out: Path, settings: IncortaSettings | None = None) -> dict:
    logging.disable(logging.WARNING)
    try:
        data = analyze(path)
    finally:
        logging.disable(logging.NOTSET)
    try:
        closure = tab_closure(data, settings)
    finally:
        data["model"].pop("_handle", None)
    written = write_tabs(closure, out / f"{path.stem}_tabs")
    return {"closure": closure, **written}


def summary_lines(closure: dict) -> list[str]:
    c = closure["counts"]
    by_home = c["measures_by_home"]
    homes = ", ".join(f"{h} {by_home[h]}" for h in (*HOME_ORDER, TODO) if by_home.get(h))
    s = closure["settings"]
    return [f"{c['tabs']} tabs: " + ", ".join(f"{c[k]} {k}" for k in CLASSES),
            f"{c['measures']} measures by home: {homes or '-'}",
            f"{c['needs_check']} measures need a check",
            "schema prereqs (report-wide, deduplicated): "
            + (", ".join(f"{k} {n}" for k, n in sorted(c["prereqs_by_type"].items())) or "none"),
            "settings: " + ", ".join(f"{k}={v}" for k, v in s.items())]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("file", type=Path, help=".pbix, .pbit or .bim")
    ap.add_argument("--out", type=Path, default=ROOT / "outputs", help="folder for <stem>_tabs/")
    a = ap.parse_args(argv)
    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env", override=False)
    except ImportError:
        pass
    r = build_tabs(a.file, a.out, IncortaSettings.from_env())
    print(r["json"])
    for line in summary_lines(r["closure"]):
        print(f"  {line}")
    for t in r["closure"]["tabs"]:
        print(f"  {t['class']:10} {t['name']}  ({len(t['visuals'])} visuals, {len(t['measures'])} measures, "
              f"{len(t['todos'])} TODOs)")
    for w in r["warnings"]:
        print(f"  warning: {w}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
