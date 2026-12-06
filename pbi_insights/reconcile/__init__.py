"""Reconcile every insight of the Incorta plan with Power BI.

TRUTH: the open Power BI Desktop model of the report answers one SUMMARIZECOLUMNS per insight and variant
(truth.py); the results are saved under outputs/<stem>_truth/<insight>__<variant>.csv (mode "saved" reads those
files again, without Desktop). CANDIDATE: the Incorta build emulated in DuckDB on the rows saved in the .pbix
(emulate.py). COMPARE: per insight and variant on the grouping values (compare.py); the insight's "Reconciled" cell
is its worst variant.

Variants: "none" (no slicer selection), then each dashboard filter of the tab with its first value (the smallest
non-blank value in Power BI).

Rows stay in the CSV files and the build-plan workbook: the summary, the warnings and the log carry counts and key
names only (the AI layer reads the summary).
"""
from __future__ import annotations

import json
import logging
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from ..incorta.decisions import accepted
from ..incorta.plan import ident
from .compare import NOT_RUN, compare, kind, read_csv, worst, write_csv
from .formula import NotRun
from .truth import NOT_CONNECTED, Desktop, dax_query, first_value_query

log = logging.getLogger(__name__)
NO_VARIANT = "none"
NOT_RUN_MARK = ".notrun"                 # <insight>__<variant>.notrun: why the truth run skipped that variant


@dataclass
class Limits:
    """Run limits (settings of the corpus reconcile): variants per insight ("none" included; 0 = all), seconds per
    Power BI query (0 = the client's default), minutes per report (0 = none). What a limit skips is Not run."""
    max_variants: int = 0
    query_timeout: float = 0
    report_minutes: float = 0

    def deadline(self, start: float) -> float | None:
        return start + self.report_minutes * 60 if self.report_minutes else None


def _variant_name(f: dict) -> str:
    return f"{ident(f['table'])}_{ident(f['column'])}"


def _safe(s: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in str(s))


def _plans(data: dict) -> dict:
    return {p["id"]: p for p in data.get("plans", []) if isinstance(p, dict) and p.get("id")}


def _blocked(vp: dict) -> str:
    """A visual whose query cannot be rebuilt exactly (a filter the planner skipped): the reason, else ''."""
    for r in vp.get("reviews") or []:
        if vp.get("topn") and str(r).startswith(("Top N ", "Bottom N ")):
            continue                                  # carried into the insight and emulated
        low = str(r).lower()
        if "filter" in low and ("top n" in low or "topn" in low or "measure" in low or "not translated" in low
                                or "manual sql" in low):
            return f"the visual has a filter the plan does not carry ({r})"
    return ""


def run_reconcile(plan: dict, data: dict, out_dir, stem: str, mode: str = "desktop", frames: dict | None = None,
                  client=None, progress=None, limits: Limits | None = None, clock=time.monotonic,
                  unavailable: str = "") -> dict:
    """Fill plan["reconciliation"] (one row per insight and variant), each insight's "reconciled" and
    plan["summary"]["reconciled"] (counts per result). mode: "desktop" (query Power BI Desktop) or "saved" (the
    truth CSVs of an earlier run). `limits`: variants per insight, query timeout, minutes per report (Desktop): a
    variant past a limit is Not run with the limit as reason (saved next to the CSVs, so mode "saved" says the same).
    `unavailable`: why there is no truth at all (Desktop did not open the file): every insight Not run with it."""
    limits = limits or Limits()
    deadline = limits.deadline(clock())
    time_limit = f"{NOT_RUN}: report time limit ({limits.report_minutes:g} min)"
    qt = limits.query_timeout or None
    out = Path(out_dir) / f"{_safe(stem)}_truth"
    vplans = _plans(data)
    data_ins = [i for i in plan["insights"] if i.get("reconciled") != "-" and i["id"] in vplans
                and (vplans[i["id"]].get("measures") or [])]
    rows: list[dict] = []
    plan["reconciliation"] = rows
    model_measures = {m["name"] for m in (data.get("model") or {}).get("measures", [])}

    # ---- truth source ------------------------------------------------------------------------------------------
    desktop, why_not = None, ""
    variants: dict = {}
    if unavailable:
        why_not = f"{NOT_RUN}: {unavailable}"
    elif mode == "saved":
        vf = out / "_variants.json"
        if vf.exists():
            variants = json.loads(vf.read_text(encoding="utf-8"))
        else:
            why_not = f"{NOT_RUN}: no saved Power BI truth ({out.name}/_variants.json)"
    else:
        desktop, reason = Desktop.open(stem, client)
        if desktop is None:
            why_not = NOT_CONNECTED
            log.info("reconcile: Power BI Desktop not connected (%s)", reason)
        else:
            out.mkdir(parents=True, exist_ok=True)
            for f in plan.get("dashboard_filters") or []:
                name = _variant_name(f)
                if name in variants.get(f["tab"], {}):
                    continue
                if deadline is not None and clock() > deadline:
                    break
                try:
                    _, vals = desktop.query(first_value_query(f["table"], f["column"]), qt)
                    value = vals[0][0] if vals else None
                except Exception as ex:  # noqa: BLE001 - this variant is Not run
                    log.info("reconcile: no first value for %s[%s] (%s)", f["table"], f["column"], type(ex).__name__)
                    value = None
                if value is not None:
                    variants.setdefault(f["tab"], {})[name] = {"table": f["table"], "column": f["column"],
                                                               "field": f.get("field"), "value": value}
            (out / "_variants.json").write_text(json.dumps(variants, indent=1, default=str), encoding="utf-8")

    # ---- candidate: the emulated build -------------------------------------------------------------------------
    emu, emu_why = None, ""
    if frames is None:
        from ..analyze.profile import load_frames
        tables = {t["name"] for t in (data.get("model") or {}).get("tables", [])}
        frames, _ = load_frames(data.get("model") or {}, tables)
    if not why_not:
        if not frames:
            emu_why = f"{NOT_RUN}: no rows saved in the file to emulate the build"
        else:
            try:
                from .emulate import Emulator
                emu = Emulator(plan, frames)
            except Exception as ex:  # noqa: BLE001
                emu_why = f"{NOT_RUN}: emulation failed ({type(ex).__name__})"
                log.info("reconcile: emulation failed (%s)", type(ex).__name__)

    # ---- per insight and variant ---------------------------------------------------------------------------------
    accepts = accepted(plan)
    for i in data_ins:
        vp = vplans[i["id"]]
        acc = accepts.get(i["id"]) or []
        accept = {"id": ", ".join(a["id"] for a in acc), "measures": [m for a in acc for m in a["measures"]],
                  "ranks": {k: v for a in acc for k, v in a["ranks"].items()}} if acc else None
        res: list[str] = []
        vlist = [(NO_VARIANT, None)] + [(n, v) for n, v in (variants.get(i["tab"]) or {}).items()]
        if why_not:
            vlist = vlist[:1]
        over = len(vlist) - limits.max_variants if limits.max_variants and len(vlist) > limits.max_variants else 0
        for vn, (vname, slicer) in enumerate(vlist):
            row = {"insight": i["id"], "tab": i["tab"], "title": i["title"], "variant": vname,
                   "filter": f"{slicer['table']}[{slicer['column']}] = {slicer['value']}" if slicer else "(none)",
                   "result": "", "rows_truth": "", "rows_incorta": "", "keys": "", "notes": ""}
            rows.append(row)
            if progress:
                progress(f"Reconciling {i['id']} ({vname})")
            reason = why_not or emu_why or _blocked(vp)
            if not reason and over and vn >= limits.max_variants:
                reason = f"{NOT_RUN}: variant limit ({limits.max_variants} per insight)"
                if desktop is not None:                  # a saved run says the same
                    out.joinpath(f"{_safe(i['id'])}__{_safe(vname)}{NOT_RUN_MARK}").write_text(reason,
                                                                                            encoding="utf-8")
            if reason:
                row["result"] = reason if reason.startswith(NOT_RUN) else f"{NOT_RUN}: {reason}"
                res.append(row["result"])
                continue
            path = out / f"{_safe(i['id'])}__{_safe(vname)}.csv"
            mark = path.with_suffix(NOT_RUN_MARK)
            try:
                header = [f"{d.table}[{d.column}]" for d in vp["dims"]] + [m.name for m in vp["measures"]]
                if desktop is not None:
                    if deadline is not None and clock() > deadline:
                        mark.write_text(time_limit, encoding="utf-8")
                        raise NotRun(time_limit[len(NOT_RUN) + 2:])
                    try:
                        _, truth = desktop.query(dax_query(vp, model_measures, slicer), qt)
                    except NotRun as ex:
                        if str(ex).startswith("query timeout"):
                            mark.write_text(f"{NOT_RUN}: {ex}", encoding="utf-8")
                        raise
                    write_csv(path, header, truth)
                    if mark.exists():
                        mark.unlink()
                elif path.exists():
                    _, truth = read_csv(path)
                elif mark.exists():
                    raise NotRun(mark.read_text(encoding="utf-8")[len(NOT_RUN) + 2:])
                else:
                    raise NotRun(f"no saved Power BI truth for this variant ({path.name})")
                _, cand, notes = emu.run(i, vp, slicer)
                c = compare(len(vp["dims"]), truth, cand, [m.name for m in vp["measures"]], accept)
                row.update(result=c["result"], rows_truth=c["rows_truth"], rows_incorta=c["rows_incorta"], off=c["off"],
                           keys="; ".join(c["keys"]), notes="; ".join([c["detail"]] * bool(c["detail"]) + notes))
            except NotRun as ex:
                row["result"] = f"{NOT_RUN}: {ex}"
            except Exception as ex:  # noqa: BLE001 - one insight never stops the run
                row["result"] = f"{NOT_RUN}: {type(ex).__name__}: {str(ex).splitlines()[0][:200]}"
            res.append(row["result"])
        i["reconciled"] = worst(res)
    if desktop is not None:
        desktop.close()
    counts = Counter(kind(i["reconciled"]) for i in data_ins)
    plan["summary"]["reconciled"] = dict(counts)
    plan["summary"]["reconcile_truth"] = "Power BI Desktop" if desktop is not None else (
        "saved truth CSVs" if mode == "saved" and not why_not else why_not)
    log.info("reconcile: %d insights, %d variants: %s", len(data_ins), len(rows),
             ", ".join(f"{k} {v}" for k, v in counts.items()))
    return plan["summary"]["reconciled"]
