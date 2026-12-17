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

# translator notes (analyze/dax_translate.py): (start, the neutral note's ending, its Incorta ending)
TRANSLATOR_NOTE_ADVICE = (
    ("LOOKUPVALUE fails when", "the MAX of the matches.",
     "the MAX of the matches and Incorta lookup() needs a key on the search column(s)."),
    ("RANKX over ALLSELECTED", "the slicers leave.", "the slicers leave; the Incorta rank does the same."),
    ("the period reads SELECTEDVALUE(", "no anchor (blank).", "no anchor (blank); Incorta reads the insight's dates"),
    ("the date filter reads SELECTEDVALUE(", "no anchor (blank).",
     "no anchor (blank); Incorta reads the insight's date"),
)


def note_advice(text: str) -> str:
    """A translator note in Incorta's wording (TRANSLATOR_NOTE_ADVICE); any other note unchanged."""
    for start, end, inc in TRANSLATOR_NOTE_ADVICE:
        if text.startswith(start) and text.endswith(end):
            return text.removesuffix(end) + inc
    return text


def incorta_advice(data: dict) -> dict:
    """Today's Incorta wording of the shared (neutral) text: finding title -> recommendation, open decision topic ->
    options, measure -> its pattern and translator notes that have one (joined); only the entries that have one,
    sorted. The shared text is not changed."""
    from ...pipeline import PATTERN_NOTES
    notes = {PATTERN_NOTES[k]: PATTERN_NOTES[k].removesuffix(end) + inc for k, (end, inc) in NOTE_ADVICE.items()}
    findings = {f["finding"]: FINDING_ADVICE[f["finding"]] for f in data.get("findings") or [] if f["finding"] in FINDING_ADVICE}
    decisions = {d[1]: DECISION_ADVICE[d[1]] for d in data.get("decisions") or [] if d[1] in DECISION_ADVICE}
    measure_notes = {}
    for m in data.get("measures") or []:
        advised = [notes.get(n) or note_advice(n) for n in m.get("notes") or [] if n in notes or note_advice(n) != n]
        if advised:
            measure_notes[m["name"]] = " ".join(advised)
    return {"decisions": dict(sorted(decisions.items())), "findings": dict(sorted(findings.items())),
            "measure_notes": dict(sorted(measure_notes.items()))}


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
        data[self.name]["advice"] = incorta_advice(data)

    def gaps(self, node, functions=()) -> list[str]:
        from .capabilities import gaps
        return gaps(node, functions)

    def emulator(self, plan: dict, frames: dict) -> object | None:
        from .emulate import Emulator
        return Emulator(plan, frames)
