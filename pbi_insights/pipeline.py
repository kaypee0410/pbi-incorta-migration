"""End-to-end pipeline: PBIX -> extraction -> analysis -> (optional data checks) -> Excel workbook + JSON."""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import __version__
from .analyze.findings import build_decisions, build_findings
from .analyze.planner import Planner
from .analyze.profile import data_checks, error_text
from .analyze.sources import build_view, column_source, source_dialect
from .analyze.sqlrender import Renderer, column, lookup_subquery
from .analyze.tabs import TabModel
from .analyze.dax_translate import AGO_PATTERN, PTD_PATTERN, fiscal_start
from .analyze.ir import IR_VERSION, fingerprint, ptd_ready, to_json, walk
from .library import T
from .sources.pbix_file import PbixFileSource
from .targets import registry as targets

log = logging.getLogger(__name__)

SQL_DIALECT = "spark"               # Incorta only: every generated query is Spark SQL
STEPS = ["Open file", "Read report layout", "Decode semantic model", "Decode Power Query sources",
         "Translate DAX to SQL", "Plan insights", "Check data", "Plan the Incorta build", "Classify tabs",
         "Business meaning", "Write workbook"]

PATTERN_NOTES = {
    "Mixed grain (fact + dimension)": "Mixes a fact-table aggregate with a dimension-table aggregate. On one flat "
                                      "joined dataset the dimension part repeats per fact row: compute each part at "
                                      "its own grain (Insight SQL tab).",
    "Dimension-grain aggregate": "Aggregates a dimension table: build it on a dataset of that table only, not on "
                                 "the fact join (which would count fact rows).",
    "Filter-independent (ALL)": "Ignores report filters (FILTER(ALL(...))): keep it out of dashboard filter scope.",
    "Total at a coarser grain (ALL)": "Takes a total with some filters or groupings removed (ALL / REMOVEFILTERS / "
                                      "ALLSELECTED on columns or a lookup table): a window over the insight's rows "
                                      "in SQL (Insight SQL tab).",
    "Time intelligence": "Uses time-intelligence functions: rebuild with a date table (period offsets in SQL).",
}


@dataclass
class Options:
    read_data: bool = False
    view_prefix: str = "vw_"
    incorta: bool = False            # also write the Incorta build package (<slug>_incorta_outputs.zip)
    incorta_schema: str = ""         # physical schema name (default: the report name in capitals)
    incorta_check: bool = True       # run each Power Query MV on the rows saved in the .pbix (DuckDB, local)
    explain_llm: bool = False        # glossary + business meaning per measure from the Claude API (pbi_insights.llm)
    reconcile: str = ""              # with incorta: "desktop" (Power BI Desktop via MCP) or "saved" (earlier truth CSVs)
    decisions_dir: str = "decisions"  # recorded decisions: <dir>/<target>/<file stem>.json (git-ignored)
    targets: tuple[str, ...] = ()    # registered build targets to write (pbi_insights.targets); incorta=True adds incorta

    def __post_init__(self):
        self.targets = tuple(self.targets)
        if self.incorta and "incorta" not in self.targets:
            self.targets += ("incorta",)


def decisions_file(decisions_dir: str | Path, target: str, stem: str) -> Path:
    """The recorded decisions of one report for one target: <dir>/<target>/<stem>.json; the old place <dir>/<stem>.json
    is read only when the new one does not exist, with a warning (tools/migrate_decisions.py --move moves it)."""
    new, old = Path(decisions_dir) / target / f"{stem}.json", Path(decisions_dir) / f"{stem}.json"
    if new.is_file() or not old.is_file():
        return new
    log.warning("recorded decisions read from the old place (%s/<report>.json): run tools/migrate_decisions.py "
                "--move to keep them under %s/%s/", Path(decisions_dir).name, Path(decisions_dir).name, target)
    return old


def _reconcile(plan: dict, data: dict, out: Path, stem: str, mode: str) -> None:
    """Power BI truth vs the emulated Incorta build; warnings carry counts only (rows stay in the CSV files and the
    workbook)."""
    from .reconcile import run_reconcile
    from .validation.compare import ACCEPTED, MATCH, NOT_RUN
    try:
        counts = run_reconcile(plan, data, out, stem, mode=mode)
    except Exception as ex:  # noqa: BLE001 - the package is still written
        log.exception("Reconcile failed")
        data["summary"].setdefault("warnings", []).append(f"Reconcile with Power BI not run ({type(ex).__name__}).")
        return
    off = sum(n for k, n in counts.items() if not k.startswith(MATCH) and k not in (NOT_RUN, ACCEPTED))
    warns = data["summary"].setdefault("warnings", [])
    if off:
        warns.append(f"Reconcile: {off} insight(s) do not match Power BI (Reconciliation sheet of the Incorta Workbook).")
    if counts.get(NOT_RUN):
        why = plan["summary"].get("reconcile_truth") or ""
        warns.append(f"Reconcile: {counts[NOT_RUN]} insight(s) not run"
                     + (f" ({why})." if why.startswith(NOT_RUN) else "."))


@dataclass
class Result:
    workbook: Path | None = None
    json_path: Path | None = None
    summary: dict = field(default_factory=dict)
    warnings: list = field(default_factory=list)
    data: dict | None = None
    incorta_zip: Path | None = None


def _jsonable(o):
    if dataclasses.is_dataclass(o) and not isinstance(o, type):
        if type(o).__module__.endswith(".ir"):
            return to_json(o)                     # the IR contract (contracts/ir.schema.json)
        return {f.name: _jsonable(getattr(o, f.name)) for f in dataclasses.fields(o)}
    if isinstance(o, dict):
        return {str(k): _jsonable(v) for k, v in o.items() if not str(k).startswith("_")}
    if isinstance(o, (list, tuple, set)):
        return [_jsonable(x) for x in o]
    if isinstance(o, Path):
        return str(o)
    if isinstance(o, (str, int, float, bool)) or o is None:
        return o
    return repr(o)


def _measure_extras(m: dict) -> None:
    tr = m["translation"]
    notes = list(tr.notes)
    note = next((v for k, v in PATTERN_NOTES.items() if m["pattern"].startswith(k)), None)
    if note and m["pattern"] not in (PTD_PATTERN, AGO_PATTERN):   # a translated one needs no generic note
        notes.append(note)
    if m["pattern"] == PTD_PATTERN:
        for ye in dict.fromkeys(n.year_end for n in walk(tr.ir) if ptd_ready(n) and n.year_end):
            notes.append(T("period_to_date", "fiscal_note", year_end=ye, start=fiscal_start(ye)))
    if tr.is_alias and m["depends_on"]:
        notes.append(f"Same value as [{m['depends_on'][0]}]: reuse that measure under a new name.")
    notes += [f"REVIEW: {r}" for r in tr.reviews]
    m["notes"] = notes
    m["fingerprint"] = fingerprint(tr.ir)        # the IR's shape, no names or literals


def analyze(path: str | Path, options: Options | None = None, progress=None) -> dict:
    """Run extraction + analysis and return one dictionary with everything the workbook needs."""
    options = options or Options()
    say = progress or (lambda i, msg: None)
    t0 = time.time()
    bundle = PbixFileSource().open(path, progress=say)    # steps 0-3
    report, model, sources = bundle.report, bundle.model, bundle.sources
    src_dialect = source_dialect(sources)
    dialect = SQL_DIALECT
    say(4, "Translating DAX measures and calculated columns to SQL")
    planner = Planner(report, model, dialect=dialect, view_prefix=options.view_prefix)
    say(5, "Planning each insight and generating reference SQL")
    plans = planner.plan_report()
    usage: dict[str, list] = {}
    for p in plans:
        for ln in p.get("lineage", []):
            if ln["kind"] == "Measure" and p["id"] not in usage.setdefault(ln["measure"], []):
                usage[ln["measure"]].append(p["id"])
    measures = planner.measure_rows(usage)
    for m in measures:
        _measure_extras(m)
    model_cols = {(c["table"], c["column"]): c for c in model.get("columns", [])}
    for c in model.get("columns", []):
        if c.get("auto_date"):
            continue
        c["db_source"] = column_source(c["table"], c["column"], model_cols, sources, planner.translator)
        c["target"] = f"{planner.naming.view(c['table'])}.{c['column']}"
        if c.get("dax"):
            tr = planner.translator.calc_column(c["table"], c["column"], inline_calc=True)
            home = c["table"]
            rnd = Renderer(src_dialect, col_fn=lambda x, home=home: column(
                x.column, None if x.table == home else planner.naming.view(x.table)),
                lookup_fn=lookup_subquery(planner.naming.view))
            try:
                c["sql"] = rnd.r(tr.ir).sql(dialect=src_dialect) if tr.ir is not None else ""
            except Exception:  # noqa: BLE001
                c["sql"] = ""
            c["sql_status"], c["sql_reviews"], c["explanation"] = tr.status, tr.reviews, tr.explanation
            c["ref_columns"] = planner.translator.calc_column(c["table"], c["column"]).column_refs
    views = [build_view(t, model, sources, planner.translator, planner.naming)
             for t in model.get("tables", []) if not t.get("auto_date")]
    checks, check_warnings = None, []
    if options.read_data:
        say(6, "Profiling the saved data and test-running the SQL")
        try:
            checks = data_checks(model, report, plans, options.view_prefix, progress=lambda msg: say(6, msg))
        except Exception as ex:  # noqa: BLE001 - Check data is optional: the Incorta build and the workbook still come
            log.exception("Check data failed")
            why = f"Check data failed ({error_text(ex)}): the saved data was not profiled or test-run."
            checks = {"tables": [], "columns": [], "findings": [], "test_run": {}, "note": why}
            check_warnings.append(why)
    findings = build_findings(report, model, sources, measures, plans, planner.graph, checks)
    decisions = build_decisions(findings)
    data_plans = [p for p in plans if p["approach"] != "Static"]
    runs = (checks or {}).get("test_run", {})
    summary = {
        "file": Path(path).name, "file_size_mb": round(Path(path).stat().st_size / 1_048_576, 2),
        "report_format": report.get("format"), "model_source": model.get("source"), "sql_dialect": dialect,
        "source_dialect": src_dialect, "tabs": len(report.get("pages", [])), "visuals": len(report.get("visuals", [])),
        "data_insights": len(data_plans), "static_items": len(plans) - len(data_plans),
        "tables": len([t for t in model.get("tables", []) if not t.get("auto_date")]),
        "auto_date_tables": len([t for t in model.get("tables", []) if t.get("auto_date")]),
        "relationships": len([r for r in model.get("relationships", []) if not r.get("auto_date")]),
        "measures": len(measures), "measures_in_scope": len([m for m in measures if m["scope"] != "Not used"]),
        "measures_translated": len([m for m in measures if m["translation"].status.startswith("Translated")]),
        "measures_review": len([m for m in measures if m["translation"].reviews]),
        "calculated_columns": len([c for c in model.get("columns", []) if c.get("dax") and not c.get("auto_date")]),
        "insights_review": len([p for p in data_plans if p["approach"] == "Needs review"]),
        "findings_high": len([f for f in findings if f["severity"] == "High"]), "findings": len(findings),
        "sql_test_runs": len([r for r in runs.values() if r["status"] == "Runs"]) if runs else None,
        "sql_test_errors": len([r for r in runs.values() if r["status"] == "Error"]) if runs else None,
        "seconds": round(time.time() - t0, 1), "generated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
        "version": __version__, "warnings": report.get("warnings", []) + model.get("warnings", []) + check_warnings,
    }
    # the analysis is the same whatever targets are asked for, so they stay out of its options
    opts = {k: v for k, v in dataclasses.asdict(options).items() if k != "targets"}
    data = {"summary": summary, "options": opts, "report": report, "model": model,
            "sources": sources, "measures": measures, "plans": plans, "views": views, "findings": findings,
            "decisions": decisions, "checks": checks, "graph": planner.graph, "naming": planner.naming,
            "ir_version": IR_VERSION, "provenance": bundle.provenance}
    errors: list[dict] = []
    try:                                          # optional enrichment (AGENTS.md "Errors"): the run goes on
        tabs = TabModel(data)
    except Exception as e:                        # noqa: BLE001 - recorded in pattern_match_errors, never silent
        tabs = None
        errors.append({"step": "tab_model", "error": type(e).__name__})
        log.warning("pattern matching skipped: the tab model could not be built (%s)", type(e).__name__)
    data["pattern_matches"] = tabs.pattern_matches(errors) if tabs else {}    # library patterns, no home
    data["pattern_match_errors"] = sorted(errors, key=lambda e: (e.get("step", ""), e.get("measure", ""),
                                                                 e["error"]))       # always there, [] when none failed
    if errors and tabs:
        log.warning("pattern matching failed on %d measure(s) or column(s): see pattern_match_errors", len(errors))
    return data


def run(path: str | Path, out_dir: str | Path, options: Options | None = None, progress=None) -> Result:
    from .report.workbook import write_workbook

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    say = progress or (lambda i, msg: None)
    options = options or Options()
    data = analyze(path, options, progress)
    stem = Path(path).stem
    zips: dict[str, Path] = {}
    for name in options.targets:
        target = targets.get(name)          # KeyError for a target that is not registered
        try:
            plan = target.plan(data, {"schema": options.incorta_schema, "report_name": stem,
                                      "check_data": options.incorta_check, "progress": say})
            target.apply_decisions(plan, decisions_file(options.decisions_dir, name, stem))
            data["summary"].setdefault("warnings", []).extend(target.warnings(plan))
            if options.reconcile:
                say(8, "Reconciling every insight with Power BI")
                _reconcile(plan, data, out, stem, options.reconcile)
            say(8, f"Writing the {target.title} build package")
            pkg = target.write_package(plan, data, out, stem)
            data[name] = plan
            data["summary"][name] = target.summary(plan, pkg)
            data["summary"].setdefault("warnings", []).extend(pkg["warnings"])
            zips[name] = pkg["zip"]
        except Exception as ex:  # noqa: BLE001 - the workbook is still written
            log.exception("%s package failed", target.title)
            zips.pop(name, None)
            data.pop(name, None)
            data["summary"].pop(name, None)
            data["summary"].setdefault("warnings", []).append(
                f"{target.title} package not built ({type(ex).__name__}: {ex}). The workbook is complete; "
                f"send this message to the tool's maintainer.")
        else:
            target.advise(data)            # the target's own wording, in data[name]["advice"]
    if options.explain_llm:
        say(9, "Writing business meanings (AI)")
        try:
            from .llm.explain import explain

            llm = explain(data, path, out, say=lambda msg: say(9, msg))
            data["llm"] = llm
            m = llm["meanings"]["counts"]
            data["summary"]["llm"] = {"glossary_terms": len(llm["glossary"].get("terms", [])),
                                      "measures_explained": m.get("written", 0),
                                      "confidence": {c: m.get(c, 0) for c in ("high", "medium", "low")},
                                      "reused": llm["reused"], "cost": llm["cost"]}
            data["summary"].setdefault("warnings", []).extend(llm["warnings"])
        except Exception as ex:  # noqa: BLE001 - the workbook is written as without --explain-llm
            log.warning("business meanings not added: %s: %s", type(ex).__name__, ex)
            data.pop("llm", None)
            data["summary"].pop("llm", None)
            data["summary"].setdefault("warnings", []).append(
                f"Business meanings not added ({type(ex).__name__}: {ex}). The workbook is the same as without "
                f"--explain-llm.")
    say(10, "Writing the Excel workbook")
    wb_path = out / f"{stem}_migration_inventory.xlsx"
    write_workbook(data, wb_path)
    json_path = out / f"{stem}_inventory.json"
    payload = {k: v for k, v in data.items() if k not in ("graph", "naming")}
    json_path.write_text(json.dumps(_jsonable(payload), indent=1, default=str), encoding="utf-8")
    handle = data["model"].get("_handle")
    data["model"].pop("_handle", None)
    del handle
    return Result(workbook=wb_path, json_path=json_path, summary=data["summary"],
                  warnings=data["summary"].get("warnings", []), data=data, incorta_zip=zips.get("incorta"))
