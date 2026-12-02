"""Write the business meaning of a Power BI file's measures, from its metadata and its glossary.

    python tools/build_meanings.py samples/MyReport.pbix [--dry-run] [--all-measures] [--out outputs]

Runs tools/dump_context.py's project_map (metadata only, no data rows), reads <out>/<stem>_glossary.json (run
tools/build_glossary.py first), then pbi_insights.llm.meanings.build_meanings, which writes <out>/<stem>_meanings.json.
By default only the measures that reach the report are sent; --all-measures sends every measure. --dry-run prints
the measures in scope, the batches and an estimate of tokens, and stops before any API call. Sending needs
LLM_PROVIDER=anthropic in .env: the report's names, DAX and glossary then go to the Claude API.
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))

from dump_context import project_map  # noqa: E402
from pbi_insights.llm.meanings import build_meanings  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("file", type=Path, help=".pbix, .pbit or .bim")
    ap.add_argument("--dry-run", action="store_true", help="print the scope and size of the request, send nothing")
    ap.add_argument("--all-measures", action="store_true", help="send every measure, not only those in the report")
    ap.add_argument("--out", type=Path, default=None, help="folder with the glossary and for <stem>_meanings.json")
    a = ap.parse_args(argv)
    logging.disable(logging.WARNING)
    try:
        pm = project_map(a.file)
    finally:
        logging.disable(logging.NOTSET)
    build_meanings(pm, a.file.stem, dry_run=a.dry_run, all_measures=a.all_measures, out_dir=a.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
