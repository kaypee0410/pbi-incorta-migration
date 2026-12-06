"""Library evidence: per rule (pattern id), what the corpus run and the reconcile results show.

    verified: {tests: [...], reports_hit, measures_hit, reconciled_match, reconciled_differs}

reports_hit     corpus reports where the rule matched a measure, a visual / insight or a plan item (a parameter
                prompt, a never-blank decision, a tab class, a formula column)
measures_hit    model measures it matched, summed over the reports
reconciled_*    reconciled insights built on it (the visual's rule ids, as the hit report counts them) whose worst
                variant is a Match (blank shown as 0 included) / Differs, Missing rows or Extra rows; Not run and
                Accepted difference count in neither

Filled by `python tools/corpus.py evidence` (never by hand): the counts are numbers only, no report, tab, measure or
insight name. A rule with reports_hit < 2 and no reconciled match is a candidate (Library.candidate); the build plan
marks the insights that use one.
"""
from __future__ import annotations

import re
from pathlib import Path

from . import lib
from .hits import measure_rules, visual_rules

KEYS = ("reports_hit", "measures_hit", "reconciled_match", "reconciled_differs")
_MATCH = ("Match",)                                             # "Match", "Match (blank shown as 0)"
_DIFFER = ("Differs", "Missing rows", "Extra rows")


def _engine_ids(plan: dict) -> dict[str, set]:
    """measure -> the engine-only ids its build-plan row carries (inherits, blocked, cycle ...): rule entries too."""
    out: dict[str, set] = {}
    for m in plan.get("measures") or []:
        ids = {m.get("rule")} if m.get("rule") else set()
        if m.get("blocked_by"):
            ids.add("blocked")
        out[m["measure"]] = ids
    return out


def _items(plan: dict) -> dict[str, int]:
    """Plan-level hits that are neither a measure nor a visual."""
    L = lib()
    out = {"parameter_prompt": len(plan.get("parameter_prompts") or []),
           "tab_class": sum(1 for t in (plan.get("tab_closure") or {}).get("tabs") or [] if t.get("class"))}
    topic = re.compile("^" + ".+".join(map(re.escape, re.split(r"\{[^}]*\}", L.template("never_blank", "topic"))))
                       + "$")
    out["never_blank"] = sum(1 for d in plan.get("decisions") or [] if topic.match(str(d.get("topic") or "")))
    for f in plan.get("formula_columns") or []:
        pid = "calc_column_agg" if str(f.get("home") or "").startswith("MV") else "calc_column_row"
        out[pid] = out.get(pid, 0) + 1
    out["calendar_period_count"] = len(plan.get("calendar_columns") or [])
    return {k: v for k, v in out.items() if v}


def report_rules(plan: dict) -> dict:
    """One plan -> {"measures": {pid: {measure}}, "insights": {pid: {insight id}}, "items": {pid: n}}."""
    by_measure, _ = measure_rules(plan)
    engine = _engine_ids(plan)
    measures: dict[str, set] = {}
    for mn in sorted(set(by_measure) | set(engine)):
        for pid in by_measure.get(mn, set()) | engine.get(mn, set()):
            measures.setdefault(pid, set()).add(mn)
    insights: dict[str, set] = {}
    for vid, ids in visual_rules(plan, by_measure).items():
        for pid in ids:
            insights.setdefault(pid, set()).add(vid)
    return {"measures": measures, "insights": insights, "items": _items(plan)}


def collect(plans: dict[str, dict], reconciled: dict[str, dict[str, str]] | None = None,
            reconciled_plans: dict[str, dict] | None = None) -> dict[str, dict]:
    """plans: report -> its build plan (the corpus run); reconciled: report -> {insight id: Reconciled cell};
    reconciled_plans: report -> the plan the reconcile ran on (its insight ids; default the corpus plan).
    -> pattern id -> {reports_hit, measures_hit, reconciled_match, reconciled_differs}, every library pattern."""
    ev = {pid: dict.fromkeys(KEYS, 0) for pid in lib().patterns}
    for rep, plan in sorted(plans.items()):
        if not plan:
            continue
        r = report_rules(plan)
        for pid in set(r["measures"]) | set(r["insights"]) | set(r["items"]):
            if pid in ev:
                ev[pid]["reports_hit"] += 1
        for pid, ms in r["measures"].items():
            if pid in ev:
                ev[pid]["measures_hit"] += len(ms)
    for rep, cells in sorted((reconciled or {}).items()):
        plan = (reconciled_plans or {}).get(rep) or plans.get(rep)
        if not plan:
            continue
        by_insight: dict[str, set] = {}
        for pid, ids in report_rules(plan)["insights"].items():
            for i in ids:
                by_insight.setdefault(i, set()).add(pid)
        for iid, cell in sorted(cells.items()):
            cell = str(cell or "")
            key = "reconciled_match" if cell.startswith(_MATCH) else \
                "reconciled_differs" if cell.startswith(_DIFFER) else None
            if key is None:
                continue
            for pid in by_insight.get(iid, set()):
                if pid in ev:
                    ev[pid][key] += 1
    return ev


_ID = re.compile(r"^  - id: ([a-z0-9_]+)\s*$")
_VERIFIED = re.compile(r"^(\s+)verified: \{(.*)\}\s*$")


def write_library(ev: dict[str, dict], root: Path | None = None) -> list[str]:
    """Write each pattern's counts into its `verified:` line (the tests list kept). -> the files changed."""
    import yaml
    root = Path(root or lib().root)
    changed = []
    for path in sorted((root / "patterns").glob("*.yaml")):
        lines = path.read_text(encoding="utf-8").split("\n")
        pid, out, dirty = None, [], False
        for ln in lines:
            m = _ID.match(ln)
            if m:
                pid = m.group(1)
            v = _VERIFIED.match(ln)
            if v and pid in ev:
                cur = yaml.safe_load("{" + v.group(2) + "}") or {}
                tests = cur.get("tests") or []
                parts = ([f"tests: [{', '.join(tests)}]"] if tests else []) + [f"{k}: {ev[pid][k]}" for k in KEYS]
                new = f"{v.group(1)}verified: {{{', '.join(parts)}}}"
                dirty |= new != ln
                ln = new
            out.append(ln)
        if dirty:
            path.write_text("\n".join(out), encoding="utf-8")
            changed.append(path.name)
    return changed


def evidence_markdown(ev: dict[str, dict]) -> str:
    """The evidence per rule: one row per pattern id, candidates marked. Numbers only."""
    L = lib()
    rows = sorted(ev.items(), key=lambda kv: (-kv[1]["reports_hit"], -kv[1]["measures_hit"], kv[0]))
    out = ["| rule | reports_hit | measures_hit | reconciled_match | reconciled_differs | status |",
           "|---|---|---|---|---|---|"]
    for pid, e in rows:
        out.append(f"| {pid} | {e['reports_hit']} | {e['measures_hit']} | {e['reconciled_match']} | "
                   f"{e['reconciled_differs']} | {L.rule_status(pid, e)} |")
    n = sum(1 for pid, e in ev.items() if L.rule_status(pid, e) == "candidate")
    out += ["", f"{len(ev)} rules, {n} candidates (reports_hit < 2 and no reconciled match)."]
    return "\n".join(out) + "\n"
