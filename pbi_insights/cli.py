"""Command line: python -m pbi_insights.cli <file.pbix> [--out outputs] [--data] [--incorta | --target NAME]
[--explain-llm]"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .pipeline import STEPS, Options, run
from .report.workbook import ai_cost_text
from .targets.registry import names as target_names


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="pbi_insights", description="Inventory a Power BI file for migration and "
                                 "write an Excel workbook (plus a JSON export).")
    ap.add_argument("file", help=".pbix, .pbit or .bim file")
    ap.add_argument("--out", default="outputs", help="output folder (default: outputs)")
    ap.add_argument("--data", action="store_true", help="profile the saved data and test-run every insight query")
    ap.add_argument("--view-prefix", default="vw_", help="prefix for target view names (default: vw_)")
    ap.add_argument("--incorta", action="store_true",
                    help="also write the Incorta build package (SQL, design PDF, diagram, build plan)")
    ap.add_argument("--target", action="append", default=[], metavar="NAME",
                    help=f"also write this target's build package (repeatable; registered: {', '.join(target_names())};"
                         f" --incorta is --target incorta)")
    ap.add_argument("--incorta-schema", default="", help="Incorta physical schema name (default: report name)")
    ap.add_argument("--no-incorta-check", action="store_true",
                    help="skip running the Power Query MVs on the rows saved in the .pbix (needs duckdb)")
    ap.add_argument("--reconcile", nargs="?", const="desktop", choices=["desktop", "saved"], default="",
                    help="with --incorta: compare every insight with Power BI (desktop: the open Power BI Desktop "
                         "through PBI_CHECK_MCP_CMD; saved: the truth CSVs of an earlier run) against the Incorta "
                         "build emulated on the saved rows")
    ap.add_argument("--explain-llm", action="store_true",
                    help="add a business meaning per measure and a Glossary sheet, written by the Claude API "
                         "(sends the report's names and DAX; needs LLM_PROVIDER=anthropic and ANTHROPIC_API_KEY)")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    for name in args.target:
        if name not in target_names():
            ap.error(f"unknown target: {name} (registered: {', '.join(target_names())})")
    if args.reconcile and not (args.incorta or "incorta" in args.target):
        ap.error("--reconcile needs --incorta")
    path = Path(args.file)
    if not path.is_file():
        print(f"File not found: {path}", file=sys.stderr)
        return 2

    def progress(i, msg):
        if not args.quiet:
            print(f"[{i + 1}/{len(STEPS)}] {msg}", flush=True)

    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass
    res = run(path, args.out, Options(read_data=args.data,
                                      view_prefix=args.view_prefix, incorta=args.incorta,
                                      incorta_schema=args.incorta_schema,
                                      incorta_check=not args.no_incorta_check,
                                      explain_llm=args.explain_llm, reconcile=args.reconcile,
                                      targets=tuple(dict.fromkeys(args.target))), progress)
    s = res.summary
    print(f"\n{s['tabs']} tabs, {s['data_insights']} data insights, {s['tables']} tables, {s['measures']} measures "
          f"({s['measures_translated']} translated, {s['measures_review']} to review), {s['findings']} findings "
          f"({s['findings_high']} high) in {s['seconds']} s")
    if s.get("llm"):
        c = s["llm"]["confidence"]
        print(f"Business meanings: {s['llm']['measures_explained']} measures ({c['high']} high, {c['medium']} medium, "
              f"{c['low']} low confidence), {s['llm']['glossary_terms']} glossary terms")
        print(f"AI cost:  {ai_cost_text(s['llm']['cost'])}")
    for w in res.warnings:
        print(f"WARNING: {w}")
    print(f"Workbook: {res.workbook}\nJSON:     {res.json_path}")
    if res.incorta_zip:
        inc = s.get("incorta") or {}
        print(f"Incorta:  {res.incorta_zip}  (schema {inc.get('schema')}, {inc.get('mvs')} MVs, {inc.get('joins')} "
              f"joins, {inc.get('measures_needing_design')} measure(s) needing a decision)")
        if inc.get("reconciled"):
            print("          Reconciled with Power BI: "
                  + ", ".join(f"{k} {n}" for k, n in sorted(inc["reconciled"].items(), key=lambda kv: -kv[1])))
        if inc.get("checks"):
            print("          Power Query MVs run on the saved rows: "
                  + ", ".join(f"{n} {k.lower()}" for k, n in sorted(inc["checks"].items(), key=lambda kv: -kv[1])))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
