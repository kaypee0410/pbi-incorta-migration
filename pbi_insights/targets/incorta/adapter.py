"""Incorta behind the TargetAdapter interface: calls today's build_plan, classify_tabs, decisions.apply and
write_package, in that order; no module moves."""
from __future__ import annotations

import collections
from pathlib import Path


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

    def emulator(self, plan: dict, frames: dict) -> object | None:
        from ...reconcile.emulate import Emulator
        return Emulator(plan, frames)
