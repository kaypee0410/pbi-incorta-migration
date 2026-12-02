"""Build the glossary of a Power BI file: what its abbreviations, codes and domain terms mean, from its own metadata.

    python tools/build_glossary.py samples/MyReport.pbix [--dry-run] [--all-candidates] [--max-chars 200000]
                                                         [--out outputs]

Runs tools/dump_context.py's project_map (metadata only, no data rows), then pbi_insights.llm.glossary.build_glossary,
which writes <out>/<stem>_glossary.json. --dry-run prints the size of what would be sent (characters, an estimate
of tokens, batches, candidates sent and not sent) and stops before any API call. By default only candidates used in
the report are sent; --all-candidates sends every one. Sending needs LLM_PROVIDER=anthropic in .env: the report's
names and DAX then go to the Claude API.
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
from pbi_insights.llm.glossary import build_glossary  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("file", type=Path, help=".pbix, .pbit or .bim")
    ap.add_argument("--dry-run", action="store_true", help="print the size of the request, send nothing")
    ap.add_argument("--all-candidates", action="store_true",
                    help="send every candidate, not only those used by a measure, visual, page, filter or slicer")
    ap.add_argument("--max-chars", type=int, default=200_000, help="largest batch, in characters of JSON")
    ap.add_argument("--out", type=Path, default=None, help="folder for <stem>_glossary.json (default: outputs)")
    a = ap.parse_args(argv)
    logging.disable(logging.WARNING)
    try:
        pm = project_map(a.file)
    finally:
        logging.disable(logging.NOTSET)
    build_glossary(pm, a.file.stem, dry_run=a.dry_run, max_chars=a.max_chars, all_candidates=a.all_candidates,
                   out_dir=a.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
