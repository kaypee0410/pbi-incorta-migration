"""Library evidence: per rule (pattern id), what the corpus run and the corpus reconcile show.

    verified: {tests: [...], reports_hit, measures_hit, reconciled_match, reconciled_accepted, reconciled_unexplained,
               reconciled_not_run}

reports_hit             corpus reports where the rule matched a measure, a visual / insight or a plan item (a parameter
                        prompt, a never-blank decision, a tab class, a formula column, a date table, a schema
                        prerequisite, a tab MV reason)
measures_hit            model measures it matched, summed over the reports
reconciled_match        reconciled insights built on it whose worst variant is a Match (blank shown as 0 included)
reconciled_accepted     ... an Accepted difference (a recorded decision covers every difference)
reconciled_unexplained  ... Differs / Missing rows / Extra rows: counted for the rules of the measures that differ
                        (and the measures they use) and the insight's own rules (MV, base, Base Fields)
reconciled_not_run      ... Not run (the reason's emulator gap is kept in the reconcile report, not in the library)

Status (Library.rule_status): candidate (reports_hit < 2, no reconciled match), seen (2+ reports, no reconciled
match), verified (a reconciled match, no unexplained difference), disputed (an unexplained difference); engine for
the engine mechanisms (inherits, blocked ...).

Filled by `python tools/corpus.py evidence` / `reconcile` (never by hand): the counts are numbers only, no report,
tab, measure or insight name.
"""
from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

from . import lib
from .hits import insight_rules, measure_deps, measure_rules

KEYS = ("reports_hit", "measures_hit", "reconciled_match", "reconciled_accepted", "reconciled_unexplained",
        "reconciled_not_run")
BUCKET = {"Match": "reconciled_match", "Match (blank shown as 0)": "reconciled_match",
          "Accepted difference": "reconciled_accepted", "Differs": "reconciled_unexplained",
          "Missing rows": "reconciled_unexplained", "Extra rows in Incorta": "reconciled_unexplained",
          "Not run": "reconciled_not_run"}
# tab MV reasons (tabs.py why_mv rule) that are not pattern ids themselves
_WHY = {"no_shared_dimension": "multi_fact", "multi_fact_measure": "multi_fact"}


def _engine_ids(plan: dict) -> dict[str, set]:
    """measure -> the engine-only ids its build-plan row carries (inherits, blocked, needs_design ...)."""
    out: dict[str, set] = {}
    for m in plan.get("measures") or []:
        ids = {m.get("rule")} if m.get("rule") else set()
        if m.get("blocked_by"):
            ids.add("blocked")
        if m.get("status") == "Needs design":
            ids.add("needs_design")
        out[m["measure"]] = ids
    return out


def _items(plan: dict) -> dict[str, int]:
    """Plan-level hits that are neither a measure nor a visual."""
    L = lib()
    tabs = (plan.get("tab_closure") or {}).get("tabs") or []
    out = Counter({"parameter_prompt": len(plan.get("parameter_prompts") or []),
                   "tab_class": sum(1 for t in tabs if t.get("class")),
                   "date_table": len(plan.get("date_tables") or []),
                   "calendar_period_count": len(plan.get("calendar_columns") or [])})
    topic = re.compile("^" + ".+".join(map(re.escape, re.split(r"\{[^}]*\}", L.template("never_blank", "topic"))))
                       + "$")
    out["never_blank"] = sum(1 for d in plan.get("decisions") or [] if topic.match(str(d.get("topic") or "")))
    for f in plan.get("formula_columns") or []:
        out["calc_column_agg" if str(f.get("home") or "").startswith("MV") else "calc_column_row"] += 1
    for p in plan.get("schema_prereqs") or []:
        out[p.get("type")] += 1
    for t in tabs:
        for w in t.get("why_mv") or []:
            out[_WHY.get(w.get("rule"), w.get("rule"))] += 1
    return {k: v for k, v in out.items() if v and k in L.patterns}


def report_rules(plan: dict) -> dict:
    """One plan -> {"measures": {pid: {measure}}, "insights": {pid: {insight id}}, "items": {pid: n}}."""
    by_measure, _ = measure_rules(plan)
    engine = _engine_ids(plan)
    measures: dict[str, set] = {}
    for mn in sorted(set(by_measure) | set(engine)):
        for pid in by_measure.get(mn, set()) | engine.get(mn, set()):
            measures.setdefault(pid, set()).add(mn)
    insights: dict[str, set] = {}
    for vid, r in insight_rules(plan, by_measure).items():
        for pid in set(r["insight"]).union(*r["measures"].values()):
            insights.setdefault(pid, set()).add(vid)
    return {"measures": measures, "insights": insights, "items": _items(plan)}


# ---- reconcile records -----------------------------------------------------------------------------------------
def _kind(cell: str) -> str:
    from ..validation.compare import kind
    return kind(str(cell or ""))


def records(plan: dict, cells: dict[str, str] | None = None) -> dict[str, dict]:
    """The reconciled insights of a plan -> {insight id: {"cell", "kind", "rules", "rules_differ", "gap"}}: `rules`
    every rule the insight is built on; `rules_differ` those an unexplained difference is laid on (the insight's own
    rules and the rules of the measures that differ and of the measures they use; all of them when the difference
    names no measure); `gap` the emulator gap of a Not run (reconcile/gaps.py). cells: insight id -> Reconciled cell
    (default: each insight's "reconciled" and the plan's reconciliation rows)."""
    from ..reconcile.gaps import gap
    by_measure, _ = measure_rules(plan)
    rules = insight_rules(plan, by_measure)
    deps = measure_deps(plan)
    rows: dict[str, list] = {}
    for r in plan.get("reconciliation") or []:
        rows.setdefault(r["insight"], []).append(r)
    if cells is None:
        cells = {i["id"]: i.get("reconciled") for i in plan.get("insights") or []
                 if i.get("reconciled") not in (None, "", "-", "Not yet")}
    out = {}
    for iid, cell in sorted(cells.items()):
        r = rules.get(iid) or {"measures": {}, "insight": set()}
        every = set(r["insight"]).union(*r["measures"].values())
        k = _kind(cell)
        rec = {"cell": str(cell), "kind": k, "rules": sorted(every), "rules_differ": [], "gap": ""}
        if BUCKET.get(k) == "reconciled_unexplained":
            off = {m for x in rows.get(iid, []) if BUCKET.get(_kind(x.get("result"))) == "reconciled_unexplained"
                   for m in x.get("off") or []}
            if off:
                ids = set(r["insight"])
                for m in off:
                    for d in {m} | deps.get(m, set()):
                        ids |= r["measures"].get(d) or by_measure.get(d) or set()
                rec["rules_differ"] = sorted(ids)
            else:
                rec["rules_differ"] = sorted(every)
        elif k == "Not run":
            rec["gap"] = gap(str(cell))
        out[iid] = rec
    return out


def collect(plans: dict[str, dict], reconciled: dict[str, dict[str, dict]] | None = None) -> dict[str, dict]:
    """plans: report -> its build plan (the corpus run); reconciled: report -> records() of its reconcile.
    -> pattern id -> the KEYS counts and "gaps" ({emulator gap: Not run insights}), every library pattern."""
    ev = {pid: {**dict.fromkeys(KEYS, 0), "gaps": Counter()} for pid in lib().patterns}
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
    for rep, recs in sorted((reconciled or {}).items()):
        for iid, rec in sorted(recs.items()):
            key = BUCKET.get(rec["kind"])
            if key is None:
                continue
            for pid in rec["rules_differ"] if key == "reconciled_unexplained" else rec["rules"]:
                if pid in ev:
                    ev[pid][key] += 1
                    if key == "reconciled_not_run":
                        ev[pid]["gaps"][rec["gap"]] += 1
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


STATUS_ORDER = ("disputed", "verified", "seen", "candidate", "engine")


def evidence_markdown(ev: dict[str, dict]) -> str:
    """The evidence per rule: one row per pattern id with its status and the emulator gaps of its Not run insights.
    Numbers and rule ids only."""
    L = lib()
    rows = sorted(ev.items(), key=lambda kv: (STATUS_ORDER.index(L.rule_status(kv[0], kv[1]) or "engine"),
                                              -kv[1]["reports_hit"], -kv[1]["measures_hit"], kv[0]))
    out = ["| rule | status | mark | reports | measures | match | accepted | unexplained | not run | not run: gaps |",
           "|---|---|---|---|---|---|---|---|---|---|"]
    for pid, e in rows:
        gaps = ", ".join(f"{g} {n}" for g, n in sorted((e.get("gaps") or {}).items(), key=lambda x: (-x[1], x[0])))
        out.append(f"| {pid} | {L.rule_status(pid, e)} | {L.mark_scope(pid)} | {e['reports_hit']} | "
                   f"{e['measures_hit']} | {e['reconciled_match']} | {e['reconciled_accepted']} | "
                   f"{e['reconciled_unexplained']} | {e['reconciled_not_run']} | {gaps} |")
    n = Counter(L.rule_status(pid, e) for pid, e in ev.items())
    out += ["", f"{len(ev)} rules: " + ", ".join(f"{n[s]} {s}" for s in STATUS_ORDER if n[s]) + "."]
    return "\n".join(out) + "\n"
