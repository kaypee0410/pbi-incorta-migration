"""Corpus regression: the planner's output for every Power BI file in samples/, saved once (golden) and compared later.

    python tools/corpus.py golden          # run every samples/*.pbix, write tests/corpus/_golden/<file>.json
    python tools/corpus.py check           # run again, compare with the golden files (exit 1 on a difference)
    python tools/corpus.py table           # the summary table of the golden files (no data values)
    python tools/corpus.py hits            # pattern hit report (library pattern ids per report)
    python tools/corpus.py reasons         # todo / MV measures by rule id and DAX functions (outputs/pattern_hits/)
    python tools/corpus.py stable          # run twice with two PYTHONHASHSEED values, compare (exit 1 on a difference)
    python tools/corpus.py evidence        # library evidence per rule from the golden files and the corpus reconcile
                                           # results (outputs/pattern_hits/reconcile/): each pattern's `verified`
    python tools/corpus.py reconcile [--refresh | --saved]
                                           # each file through Power BI Desktop, one at a time (truth CSVs kept:
                                           # a finished file is not asked again unless --refresh; --saved compares
                                           # from the saved CSVs only), then the evidence and
                                           # outputs/pattern_hits/reconcile.md (settings: .env.example)
    golden / check / stable take --layer incorta (default) | analysis: the analysis layer is the target-neutral
    pipeline.analyze output (without graph / naming / _ keys), in tests/corpus/_golden/analysis/.

The output is the Incorta build plan (homes, tab classes, schema prereqs, Incorta formulas, MV SQL, checks, decisions)
after build_plan + classify_tabs, as canonical JSON, or the crash (step, error type, message). Volatile values (the
time of the run, today's date) are left out. tests/corpus/_golden/ is git-ignored: it holds client names and DAX.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import sys
import traceback
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
SAMPLES = ROOT / "samples"
GOLDEN = ROOT / "tests" / "corpus" / "_golden"
SETTINGS_ENV = ("INCORTA_RESULT_SETS", "INCORTA_MULTI_FACT", "TAB_MV_REUSE_MIN", "PERIOD_MV_MAX_ROWS")
LAYERS = ("incorta", "analysis")          # the Incorta build plan; the target-neutral pipeline.analyze output


def sample_files(folder: Path = SAMPLES) -> list[Path]:
    return sorted(p for ext in ("*.pbix", "*.pbit") for p in folder.glob(ext))


def _canon(o):
    from pbi_insights.pipeline import _jsonable
    return json.loads(json.dumps(_jsonable(o), sort_keys=True, default=str))


def _strip_volatile(plan: dict) -> dict:
    plan.pop("generated_at", None)
    for d in plan.get("decisions") or []:
        d.pop("date", None)
    return plan


def _strip_volatile_analysis(a: dict) -> dict:
    """The run's time and duration; analysis decisions are rows (lists), so only dict items can carry a date."""
    for k in ("generated_at", "seconds"):
        (a.get("summary") or {}).pop(k, None)
    a.pop("generated_at", None)
    for d in a.get("decisions") or []:
        if isinstance(d, dict):
            d.pop("date", None)
    return a


def _crash(ex: Exception, step: str) -> dict:
    tb = traceback.extract_tb(ex.__traceback__)
    where = next((f"{Path(f.filename).name}:{f.name}" for f in reversed(tb) if "pbi_insights" in f.filename), "")
    return {"step": step, "type": type(ex).__name__, "message": str(ex)[:500], "where": where}


def _empty(name: str, layer: str) -> dict:
    out = {"file": name, "status": "runs", "crash": None}
    out.update({"summary": {}, "plan": None} if layer == "incorta" else {"analysis": None})
    return out


def run_layers(path: str | Path, check_data: bool = True, layers=LAYERS) -> dict[str, dict]:
    """One file, parsed once -> {layer: result}. incorta: {"file", "status": "runs" | "crash", "crash": {step, type,
    message, where}, "summary", "plan"}; analysis: {"file", "status", "crash", "analysis"} (pipeline.analyze without
    graph / naming / _ keys, volatile values left out). A crash in analyze is recorded in every layer."""
    for k in SETTINGS_ENV:                    # the defaults, whatever the developer's .env says
        os.environ.pop(k, None)
    from pbi_insights.incorta.plan import build_plan
    from pbi_insights.pipeline import Options, analyze
    path = Path(path)
    outs = {layer: _empty(path.name, layer) for layer in layers}
    try:
        data = analyze(path, Options())
    except Exception as ex:  # noqa: BLE001 - a crash is part of the golden output
        for out in outs.values():
            out["status"], out["crash"] = "crash", _crash(ex, "analyze")
        return outs
    if "analysis" in outs:                    # before build_plan, which may add to `data`
        out = outs["analysis"]
        try:
            out["analysis"] = _strip_volatile_analysis(_canon(
                {k: v for k, v in data.items() if k not in ("graph", "naming") and not str(k).startswith("_")}))
        except Exception as ex:  # noqa: BLE001
            out["status"], out["crash"] = "crash", _crash(ex, "analysis_json")
    if "incorta" in outs:
        out, step = outs["incorta"], "analyze"
        try:
            s = data["summary"]
            out["summary"] = {"tabs": s.get("tabs"), "data_insights": s.get("data_insights"),
                              "measures": s.get("measures"), "warnings": list(s.get("warnings") or [])}
            step = "build_plan"
            plan = build_plan(data, report_name=path.stem, check_data=check_data, classify=True)
            out["plan"] = _strip_volatile(_canon(plan))
        except Exception as ex:  # noqa: BLE001 - a crash is part of the golden output
            out["status"], out["crash"] = "crash", _crash(ex, step)
    return outs


def run_one(path: str | Path, check_data: bool = True, layer: str = "incorta") -> dict:
    """One file -> the result of one layer (see run_layers)."""
    return run_layers(path, check_data, (layer,))[layer]


def _run_all(files, workers: int, check_data: bool, seed: str | None = None, layer: str = "incorta") -> list[dict]:
    """Each file in its own worker process. `seed` sets PYTHONHASHSEED for the workers (the `stable` command runs two
    seeds and compares); None leaves the environment as it is: the output must not depend on the string hash."""
    old = os.environ.get("PYTHONHASHSEED")
    if seed is not None:
        os.environ["PYTHONHASHSEED"] = str(seed)
    try:
        with cf.ProcessPoolExecutor(max_workers=max(1, workers)) as ex:
            futs = {ex.submit(run_one, str(f), check_data, layer): f for f in files}
            res = {}
            for fut in cf.as_completed(futs):
                f = futs[fut]
                try:
                    res[f] = fut.result()
                except Exception as e:  # noqa: BLE001 - the worker died (memory ...)
                    res[f] = {**_empty(f.name, layer), "status": "crash",
                              "crash": {"step": "process", "type": type(e).__name__, "message": str(e)[:500],
                                        "where": ""}}
                print(f"  done {f.name}: {res[f]['status']}", flush=True)
            return [res[f] for f in files]
    finally:
        if seed is not None:
            if old is None:
                os.environ.pop("PYTHONHASHSEED", None)
            else:
                os.environ["PYTHONHASHSEED"] = old


def golden_path(name: str, layer: str = "incorta") -> Path:
    return (GOLDEN / "analysis" if layer == "analysis" else GOLDEN) / f"{name}.json"


def write_golden(results: list[dict], layer: str = "incorta") -> None:
    for r in results:
        p = golden_path(r["file"], layer)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(r, indent=1, sort_keys=True, ensure_ascii=False), encoding="utf-8")


def diff(a, b, path: str = "", out: list | None = None, limit: int = 20) -> list[str]:
    """The first `limit` paths where a and b differ."""
    out = [] if out is None else out
    if len(out) >= limit:
        return out
    if type(a) is not type(b):
        out.append(f"{path}: {type(a).__name__} != {type(b).__name__}")
    elif isinstance(a, dict):
        for k in sorted(set(a) | set(b)):
            if k not in a or k not in b:
                out.append(f"{path}/{k}: {'missing in golden' if k not in a else 'missing now'}")
            else:
                diff(a[k], b[k], f"{path}/{k}", out, limit)
    elif isinstance(a, list):
        if len(a) != len(b):
            out.append(f"{path}: {len(a)} items in golden, {len(b)} now")
        for i, (x, y) in enumerate(zip(a, b)):
            diff(x, y, f"{path}[{i}]", out, limit)
    elif a != b:
        out.append(f"{path}: {str(a)[:160]!r} != {str(b)[:160]!r}")
    return out


def compare(result: dict, layer: str = "incorta") -> list[str]:
    g = golden_path(result["file"], layer)
    if not g.exists():
        return [f"no golden file for {result['file']}"]
    return diff(json.loads(g.read_text(encoding="utf-8")), result)


# ------------------------------------------------------------------------------------------ the table
def row(r: dict) -> dict:
    s, plan = r.get("summary") or {}, r.get("plan") or {}
    tabs = plan.get("tab_closure", {}).get("tabs", []) if plan else []
    homes = (plan.get("summary") or {}).get("measures_by_home") or {}
    warns = list(s.get("warnings") or []) + list((plan.get("tab_closure") or {}).get("warnings") or [])
    return {"report": r["file"], "status": "runs" if r["status"] == "runs" else
            f"crash ({r['crash']['type']} in {r['crash']['step']})",
            "tabs": s.get("tabs", ""), "data_insights": s.get("data_insights", ""), "measures": s.get("measures", ""),
            "by_home": ", ".join(f"{k} {v}" for k, v in sorted(homes.items(), key=lambda kv: -kv[1])),
            "todos": sum(len(t.get("todos") or []) for t in tabs) if plan else "",
            "warnings": len(warns)}


def print_table(results: list[dict]) -> None:
    cols = ["report", "status", "tabs", "data_insights", "measures", "by_home", "todos", "warnings"]
    rows = [row(r) for r in results]
    print("| " + " | ".join(cols) + " |")
    print("|" + "---|" * len(cols))
    for x in rows:
        print("| " + " | ".join(str(x[c]) for c in cols) + " |")


RESULTS = ROOT / "outputs" / "pattern_hits" / "reconcile"          # one <stem>.json per reconciled file


def _settings():
    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env", override=False)
    except ImportError:
        pass
    from pbi_insights.reconcile.corpus import Settings
    return Settings.from_env()


def _prep(path: Path) -> dict:
    """The corpus reconcile's plan: decisions/incorta/<stem>.json applied (the folder of this project)."""
    from pbi_insights.reconcile.corpus import prepare
    return prepare(path, ROOT / "decisions")


def _results(files: list[Path], saved_only_missing: bool = True) -> dict:
    """report file name -> its corpus reconcile result: the saved one, else (a file with saved truth) the comparison
    run again from the saved CSVs."""
    from pbi_insights.reconcile import _safe
    from pbi_insights.reconcile.corpus import load_results, run_corpus
    have = load_results(RESULTS)
    todo = [f for f in files if f.name not in have
            and (ROOT / "outputs" / f"{_safe(f.stem)}_truth" / "_variants.json").is_file()]
    if todo and saved_only_missing:
        for r in run_corpus(todo, ROOT / "outputs", _settings(), saved=True, prep=_prep, results_dir=RESULTS):
            have[r.report] = r
    return {f.name: have[f.name] for f in files if f.name in have}


def evidence(files: list[Path], write: bool = True, results: dict | None = None) -> dict:
    """Per rule: reports_hit / measures_hit from the golden plans, the reconciled counts from the corpus reconcile
    results (outputs/pattern_hits/reconcile/); written into library/patterns/*.yaml (`verified`). Counts only."""
    from pbi_insights.library.evidence import collect, evidence_markdown, write_library
    plans = {}
    for f in files:
        g = golden_path(f.name)
        if g.is_file():
            plans[f.name] = (json.loads(g.read_text(encoding="utf-8")).get("plan"))
    results = _results(files) if results is None else results
    ev = collect(plans, {name: r.records for name, r in results.items() if not r.error})
    changed = write_library(ev) if write else []
    out = ROOT / "outputs" / "pattern_hits"
    out.mkdir(parents=True, exist_ok=True)
    (out / "evidence.md").write_text(evidence_markdown(ev), encoding="utf-8")
    print(f"{len(plans)} reports, {len(results)} reconciled; library files changed: {', '.join(changed) or 'none'}"
          f"; table: {out / 'evidence.md'}")
    return ev


def reconcile(files: list[Path], refresh: bool = False, saved: bool = False) -> int:
    """The corpus reconcile (pbi_insights/reconcile/corpus.py): one file at a time through Power BI Desktop (or the
    saved truth), then the evidence written into the library and outputs/pattern_hits/reconcile.md."""
    import os
    from pbi_insights.reconcile import _safe
    from pbi_insights.reconcile.corpus import DesktopLauncher, finished, load_results, report_markdown, run_corpus
    from pbi_insights.reconcile.truth import McpClient
    st = _settings()
    client = None
    need = not saved and any(refresh or not finished(ROOT / "outputs" / f"{_safe(f.stem)}_truth") for f in files)
    if need:
        cmd = os.environ.get("PBI_CHECK_MCP_CMD", "").strip()
        if not cmd:
            print("PBI_CHECK_MCP_CMD is not set (.env): the files without saved truth are Not run")
        else:
            try:
                client = McpClient(cmd, os.environ.get("PBI_CHECK_MCP_ARGS", ""), timeout=st.query_timeout or 180)
            except Exception as ex:  # noqa: BLE001
                print(f"the MCP server did not start ({type(ex).__name__}): the files without saved truth are Not run")
        print(f"Power BI Desktop: {st.exe}; open timeout {st.open_timeout:g} s, {st.max_variants or 'all'} variants "
              f"per insight, query timeout {st.query_timeout:g} s, {st.report_minutes:g} min per report")
    try:
        run_corpus(files, ROOT / "outputs", st, client, DesktopLauncher(st.exe), refresh, saved, prep=_prep,
                   results_dir=RESULTS)
    finally:
        if client is not None:
            client.close()
    allr = load_results(RESULTS)
    every = sample_files(SAMPLES)
    results = {f.name: allr[f.name] for f in every if f.name in allr}
    ev = evidence(every, results=results)
    text = report_markdown([results[k] for k in results], ev)
    out = ROOT / "outputs" / "pattern_hits" / "reconcile.md"
    out.write_text(text, encoding="utf-8")
    print(text.split("\n## Evidence per rule")[0])
    print(f"report: {out}")
    return 0


def load_golden() -> list[dict]:
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(GOLDEN.glob("*.json"))]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("command", choices=["golden", "check", "table", "hits", "reasons", "stable", "evidence",
                                        "reconcile"])
    ap.add_argument("--refresh", action="store_true", help="reconcile: ask Power BI again even with saved truth")
    ap.add_argument("--saved", action="store_true", help="reconcile: compare from the saved truth only (no Desktop)")
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--no-check-data", action="store_true", help="skip the DuckDB layer checks on the saved rows")
    ap.add_argument("--only", default="", help="only files whose name contains this text")
    ap.add_argument("--samples", default=str(SAMPLES), help="folder of the Power BI files (default: samples/)")
    ap.add_argument("--golden", default="", help="golden folder (default: tests/corpus/_golden/)")
    ap.add_argument("--seeds", default="1,2", help="stable: the two PYTHONHASHSEED values (default 1,2)")
    ap.add_argument("--layer", choices=LAYERS, default="incorta",
                    help="golden / check / stable: the Incorta build plan (default) or the target-neutral analysis "
                         "(tests/corpus/_golden/analysis/)")
    args = ap.parse_args(argv)
    global GOLDEN
    if args.golden:
        GOLDEN = Path(args.golden)
    files = [f for f in sample_files(Path(args.samples)) if args.only.lower() in f.name.lower()]
    if args.command == "table":
        print_table(load_golden())
        return 0
    if args.command == "evidence":
        evidence(files)
        return 0
    if args.command == "reconcile":
        return reconcile(files, args.refresh, args.saved)
    if args.command in ("hits", "reasons"):    # from the golden files (a fresh run for a file without one)
        from pbi_insights.library.hits import hit_report, hits_markdown, reasons_markdown, reasons_report
        results = [json.loads(golden_path(f.name).read_text(encoding="utf-8")) if golden_path(f.name).is_file()
                   else None for f in files]
        todo = [f for f, r in zip(files, results) if r is None]
        fresh = iter(_run_all(todo, args.workers, not args.no_check_data) if todo else [])
        results = [r if r is not None else next(fresh) for r in results]
        out = ROOT / "outputs" / "pattern_hits"
        out.mkdir(parents=True, exist_ok=True)
        if args.command == "reasons":
            reports = [reasons_report(r) for r in results]
            (out / "todo_mv_reasons.md").write_text(reasons_markdown(reports), encoding="utf-8")
            (out / "todo_mv_reasons.json").write_text(json.dumps(reports, indent=1, ensure_ascii=False),
                                                      encoding="utf-8")
            print(f"wrote {out / 'todo_mv_reasons.md'} and todo_mv_reasons.json (outputs/ is git-ignored)")
            return 0
        reports = [hit_report(r) for r in results]
        (out / "pattern_hits.md").write_text(hits_markdown(reports), encoding="utf-8")
        # sorted keys: the pattern counts are Counters filled from sets (their tie order follows the hash seed);
        # the lists keep their order (reports in file order, unmatched in model order, functions already sorted)
        (out / "pattern_hits.json").write_text(json.dumps(reports, indent=1, ensure_ascii=False, sort_keys=True),
                                               encoding="utf-8")
        print(f"wrote {out / 'pattern_hits.md'} and pattern_hits.json (client material: outputs/ is git-ignored)")
        return 0
    if not files:
        print("no .pbix / .pbit in samples/")
        return 0
    if args.command == "stable":
        s1, s2 = args.seeds.split(",")
        a = _run_all(files, args.workers, not args.no_check_data, seed=s1, layer=args.layer)
        b = _run_all(files, args.workers, not args.no_check_data, seed=s2, layer=args.layer)
        bad = 0
        for x, y in zip(a, b):
            d = diff(x, y)
            print(f"{x['file']}: {'stable' if not d else 'DEPENDS ON THE HASH SEED'}")
            for line in d:
                print(f"    {line}")
            bad += bool(d)
        return 1 if bad else 0
    results = _run_all(files, args.workers, not args.no_check_data, layer=args.layer)
    if args.command == "golden":
        write_golden(results, args.layer)
        if args.layer == "incorta":
            print_table(results)
        else:
            print(f"{len(results)} analysis files written, {sum(r['status'] == 'crash' for r in results)} crash(es)")
        return 0
    bad = 0
    for r in results:
        d = compare(r, args.layer)
        print(f"{r['file']}: {'identical' if not d else 'DIFFERS'}")
        for line in d:
            print(f"    {line}")
        bad += bool(d)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
