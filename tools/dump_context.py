"""Write a project map of a Power BI file: the names and definitions a person (or an assistant) needs to understand
the report, without any data.

    python tools/dump_context.py samples/MyReport.pbix [--out outputs]

Runs pipeline.analyze (no data reading) and writes <out>/<stem>_project_map.json. The map itself is built by
pbi_insights.llm.project_map (see its docstring for the contents); this file is the command line.

Metadata only: no data rows, no Power Query or native SQL text (an 'Enter data' table keeps its rows in the M),
no RLS filter expressions, no connection strings, no row counts.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from pbi_insights.llm.project_map import (  # noqa: E402,F401 - re-exported for the tools and tests that use them
    UPPER_TOKEN, WORD_PART, build_project_map, candidates, columns_section, direct_columns, filter_item,
    measure_order, measures_section, name_places, pages_section, project_map, ref, relationships_section, resolve,
    slicer_item, tables_section)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("file", type=Path, help=".pbix, .pbit or .bim")
    ap.add_argument("--out", type=Path, default=ROOT / "outputs", help="folder for <stem>_project_map.json")
    a = ap.parse_args(argv)
    logging.disable(logging.WARNING)
    try:
        result = project_map(a.file)
    finally:
        logging.disable(logging.NOTSET)
    a.out.mkdir(parents=True, exist_ok=True)
    dest = a.out / f"{a.file.stem}_project_map.json"
    dest.write_text(json.dumps(result, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    c = result["candidates"]
    print(f"{dest}: {len(result['tables'])} tables, {len(result['columns'])} columns, "
          f"{len(result['measures'])} measures, {len(result['pages'])} pages, "
          f"{len(c['uppercase_tokens'])} uppercase tokens, {len(c['word_parts'])} recurring word parts"
          + (f", {len(result['measure_order']['cycles'])} measures in a cycle" if result["measure_order"]["cycles"] else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
