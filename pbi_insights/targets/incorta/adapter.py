"""Incorta behind the TargetAdapter interface: calls today's build_plan, classify_tabs, decisions.apply and
write_package, in that order; no module moves."""
from __future__ import annotations

import collections
from pathlib import Path


# finding title -> its recommendation with the Incorta advice (analyze/findings.py writes the neutral text)
FINDING_ADVICE = {
    "Row-level security roles":
        "Re-implement security in the target tool (Incorta session variables and security filters).",
    "Measures mixing fact and dimension grains":
        "On a flat joined dataset the dimension part is repeated per fact row. Use the two-step SQL in the Insight SQL "
        "tab (an insight-grain MV in Incorta).",
    "Measures that ignore filters": "Exclude them from dashboard filters (Incorta: a groupBy() level-based measure).",
}
DECISION_ADVICE = {    # open decision topic -> its options with the Incorta advice
    "Security model": "Rebuild RLS in Incorta",
    "Where the logic lives": "SQL views at the source, or in Incorta (MVs and formulas)",
}
NOTE_ADVICE = {    # pattern (pipeline.PATTERN_NOTES) -> (the neutral note's ending, its Incorta wording)
    "Mixed grain (fact + dimension)": ("(Insight SQL tab).", "(Insight SQL tab, an insight-grain MV in Incorta)."),
    "Filter-independent (ALL)": ("scope.", "scope (Incorta: a groupBy() level-based measure)."),
    "Total at a coarser grain (ALL)": ("(Insight SQL tab).", "(Insight SQL tab), a groupBy() level-based measure in Incorta."),
}


class IncortaAdapter:
    name = "incorta"
    title = "Incorta"

    def plan(self, data: dict, settings: dict) -> dict:
        from ...incorta.plan import build_plan, classify_tabs
        say = settings.get("progress") or (lambda i, msg: None)
        say(7, "Planning the Incorta build (rules from the build spec)")
        plan = build_plan(data, schema=settings.get("schema") or None, report_name=settings["report_name"],
                          check_data=settings.get("check_data", True), classify=False)
        say(8, "Classifying tabs for Incorta")
        classify_tabs(plan)
        return plan

    def apply_decisions(self, plan: dict, path: Path) -> int:
        from ...incorta.decisions import apply
        return apply(plan, path)

    def warnings(self, plan: dict) -> list[str]:
        from ...incorta.decisions import warnings as decision_warnings
        return (decision_warnings(plan) + list(plan.get("rule_errors") or [])
                + list((plan.get("tab_closure") or {}).get("warnings") or []))

    def write_package(self, plan: dict, data: dict, out_dir: Path, stem: str) -> dict:
        from ...incorta.package import write_package
        pkg = write_package(plan, data, out_dir, stem=stem)
        plan["files"], plan["build_steps"] = pkg["sql_files"], pkg["build_steps"]
        return pkg

    def summary(self, plan: dict, package: dict) -> dict:
        s = plan["summary"]
        return {"package": package["zip"].name, "schema": s["schema"], "mvs": s["mvs"], "joins": s["joins"],
                "formula_columns": s["formula_columns"], "measures_needing_design": s["measures_needing_design"],
                "power_query_mvs": s.get("power_query_mvs", 0), "tab_classes": s.get("tab_classes", {}),
                "measures_by_home": s.get("measures_by_home", {}), "schema_prereqs": s.get("schema_prereqs", {}),
                "reconciled": s.get("reconciled", {}),
                "checks": dict(collections.Counter(c["status"] for c in plan.get("pq_checks") or []))}

    def advise(self, data: dict) -> None:
        for f in data.get("findings") or []:
            f["recommendation"] = FINDING_ADVICE.get(f["finding"], f["recommendation"])
        data["decisions"] = [(d[0], d[1], DECISION_ADVICE.get(d[1], d[2]), *d[3:]) for d in data.get("decisions") or []]
        from ...pipeline import PATTERN_NOTES
        notes = {PATTERN_NOTES[k]: PATTERN_NOTES[k].removesuffix(end) + inc for k, (end, inc) in NOTE_ADVICE.items()}
        for m in data.get("measures") or []:
            m["notes"] = [notes.get(n, n) for n in m.get("notes") or []]

    def emulator(self, plan: dict, frames: dict) -> object | None:
        from ...reconcile.emulate import Emulator
        return Emulator(plan, frames)
