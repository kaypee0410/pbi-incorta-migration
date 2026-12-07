"""The Incorta Workbook (spec: Outputs): <slug>_incorta_workbook.xlsx in the Incorta package, an Overview (counts and
build order) and the build sheets in build order. The migration workbook (report/workbook.py) has none of them."""
from __future__ import annotations

from openpyxl import Workbook
from openpyxl.styles import Font

from ..report.workbook import WRAP, _set, _sheet
from .plan import group_checks

# The Incorta Workbook's sheets in build order (after its Overview). A sheet whose part of the plan is absent (no
# Power Query steps, no tab classification, no reconcile) is left out, as before.
SHEETS = ["Decision Log", "Incorta Source Map", "Power Query Lineage", "Incorta Formula Columns", "Schema Prereqs",
          "Incorta MVs", "Incorta Joins", "Incorta Business Schema", "Presentation Variables",
          "Incorta Dashboard Filters", "Incorta Tabs", "Incorta Insights", "Incorta Measures", "Manual Checks",
          "Manual Check Detail", "Reconciliation"]


def _notes(x) -> str:
    return "\n".join(x) if isinstance(x, (list, tuple)) else (x or "")


def _decision_log(wb, plan: dict, files: dict) -> None:
    from ..library import lib
    from .decisions import NOT_APPLIED, not_applied_text
    _sheet(wb, "Decision Log",
           ["ID", "Key", "Round", "Topic", "Decision", "Options", "Recommendation", "Reason", "Owner", "Date",
            "Status", "Source"],
           [[d["id"], d.get("key", ""), d["round"], d["topic"], d["decision"], d["options"], d["recommendation"],
             d["reason"], d["owner"], d["date"], d["status"], d["source"]] for d in plan["decisions"]]
           + [["-", k, "", lib().decision_text("not_applied_topic"), not_applied_text(k), "", "",
               lib().decision_text("not_applied_reason"), "", "", NOT_APPLIED, "Recorded"]
              for k in plan.get("decisions_not_applied") or []],
           [40, 200, 50, 170, 300, 380, 120, 420, 90, 80, 90, 90], wrap=(2, 4, 5, 6, 8))


def _source_map(wb, plan: dict, files: dict) -> None:
    _sheet(wb, "Incorta Source Map",
           ["Power BI table", "Schema", "Incorta table", "Insights read", "Kind", "Data source", "Source (file / object)",
            "Dataset SQL", "Load filter", "Power Query filters", "Key", "Columns to load", "Columns not loaded",
            "Load type", "Rows in .pbix", "Status", "Notes"],
           [[s["pbi_table"], s["schema"], s["incorta_table"], s["reads_as"], s["kind"], s["data_source"], s["source"],
             s["dataset_sql"], s["load_filter"], s["power_query_filters"], s["key"], s["columns_to_load"],
             s["columns_not_loaded"], s["load_type"], s["rows"], s["status"], _notes(s["notes"])]
            for s in plan["source_map"]],
           [150, 120, 130, 130, 170, 140, 160, 260, 260, 220, 160, 300, 220, 70, 80, 90, 320],
           wrap=(5, 6, 7, 10, 12, 13, 17), code=(8, 9), nums={15: "#,##0"})


def _power_query_lineage(wb, plan: dict, files: dict) -> None:
    if plan.get("pq_lineage"):
        _sheet(wb, "Power Query Lineage",
               ["Level", "Power BI query", "Role", "Source", "Physical table", "MV", "Reads (Incorta)", "Read by (queries)",
                "Steps", "Translation", "SQL file", "Check on saved rows", "Rows (MV / Power BI)", "Check detail",
                "File selection", "Notes"],
               [[x["depth"], x["query"], x["role"], x["source"], x["physical"], x["mv"], ", ".join(x["reads"]),
                 ", ".join(x["feeds"]), x["steps"], x["translation"], files.get(x["mv"] or x["physical"], ""),
                 x.get("check", ""), x.get("check_rows", ""), x.get("check_detail", ""), "\n".join(x["file_steps"]),
                 _notes(x["notes"] + x["untranslated"])] for x in plan["pq_lineage"]],
               [45, 200, 90, 220, 170, 190, 260, 220, 50, 100, 230, 100, 110, 420, 300, 360],
               wrap=(4, 7, 8, 14, 15, 16))


def _formula_columns(wb, plan: dict, files: dict) -> None:
    _sheet(wb, "Incorta Formula Columns",
           ["Power BI table", "Incorta table", "Column", "Home", "Incorta formula", "Power BI DAX", "Purpose",
            "Status", "Notes"],
           [[f["table"], f["incorta_table"], f["incorta_column"], f["home"], f["formula"], f["dax"], f["purpose"],
             f["status"], _notes(f["notes"])] for f in plan["formula_columns"]],
           [130, 140, 160, 170, 420, 380, 260, 90, 320], wrap=(7, 9), code=(5, 6))


def _schema_prereqs(wb, plan: dict, files: dict) -> None:
    if plan.get("tabs") is not None:
        _sheet(wb, "Schema Prereqs",
               ["Type", "Tables", "Columns", "Flag column", "Reason", "Measures", "Tabs", "Run order", "Rule evidence"],
               [[p["type"], ", ".join(p["tables"]), ", ".join(f"{t}[{c}]" for t, c in p["columns"]), p.get("column", ""),
                 p["reason"], ", ".join(p["measures"]), ", ".join(p["tabs"]), " -> ".join(p.get("run_order") or []),
                 p.get("rule_evidence", "")]
                for p in plan.get("schema_prereqs") or []],
               [100, 200, 320, 240, 460, 260, 220, 300, 240], wrap=(2, 3, 5, 6, 7, 8, 9))


def _mvs(wb, plan: dict, files: dict) -> None:
    _sheet(wb, "Incorta MVs",
           ["Schema", "MV", "Kind", "Grain", "Language", "Reads", "Key", "Insights served", "Reason", "Rule",
            "SQL file", "SQL", "Status", "Notes"],
           [[plan["summary"]["schema"], m["name"], m["kind"], m["grain"], m["language"], ", ".join(m["reads"]),
             m["key"], ", ".join(m["serves"]), m["reason"], m["rule"], files.get(m["name"], ""), m["sql"],
             m["status"], _notes(list(m.get("notes") or []) + list(m.get("reviews") or []))]
            for m in plan["mvs"]],
           [120, 150, 170, 160, 80, 200, 100, 220, 320, 160, 220, 520, 90, 320], wrap=(6, 8, 9, 14), code=(12,))


def _joins(wb, plan: dict, files: dict) -> None:
    _sheet(wb, "Incorta Joins",
           ["ID", "Child table", "Child columns", "Parent table", "Parent columns", "Join type", "Parent key unique",
            "Types match", "Alias", "Power BI relationship", "Status", "Notes"],
           [[j.get("id"), j.get("child"), ", ".join(j.get("child_columns") or []), j.get("parent"),
             ", ".join(j.get("parent_columns") or []), j.get("type"), j.get("key_unique"), j.get("types_match"),
             j.get("alias"), j.get("pbi_relationship"), j.get("status"), _notes(j.get("notes"))]
            for j in plan["joins"]],
           [40, 190, 170, 190, 170, 140, 220, 140, 120, 300, 90, 380], wrap=(7, 10, 12))


def _business_schema(wb, plan: dict, files: dict) -> None:
    _sheet(wb, "Incorta Business Schema",
           ["Business schema", "View", "Column", "Label", "Kind", "Source", "Formula", "Hidden", "Sort by", "Status"],
           [[b["business_schema"], b["view"], b["column"], b["label"], b["kind"], b["source"], b["formula"],
             b["hidden"], b["sort_by"], b["status"]] for b in plan["business_schema"]],
           [150, 140, 170, 170, 130, 300, 420, 60, 120, 90], code=(7,))


def _presentation_variables(wb, plan: dict, files: dict) -> None:
    _sheet(wb, "Presentation Variables",
           ["Name", "Reference", "Type", "Bound to", "Values", "Default", "Kind", "Dashboard filters", "Measures",
            "Notes"],
           [[v["name"], v["reference"], v.get("type", ""), v["bound_to"], v.get("values", ""), v["default"], v["kind"],
             _notes(v.get("filters")), ", ".join(v["measures"]), _notes(v.get("notes"))]
            for v in plan.get("presentation_variables") or []],
           [160, 160, 70, 180, 260, 120, 120, 300, 300, 420], wrap=(5, 8, 9, 10))


def _dashboard_filters(wb, plan: dict, files: dict) -> None:
    _sheet(wb, "Incorta Dashboard Filters",
           ["Tab", "Filter", "Power BI field", "From visual", "Type", "Condition", "Presentation variable", "Applies to",
            "Notes"],
           [[f["tab"], f["field"], f.get("pbi_field", ""), f.get("visual", ""), f.get("type", ""),
             f.get("condition", ""), f.get("pv", ""), f.get("applies_to", ""), _notes(f.get("notes"))]
            for f in plan.get("dashboard_filters") or []],
           [150, 260, 200, 70, 260, 300, 160, 160, 420], wrap=(2, 5, 6, 9))


def _tabs(wb, plan: dict, files: dict) -> None:
    if plan.get("tabs") is not None:
        _sheet(wb, "Incorta Tabs",
               ["Tab", "Class", "Facts", "Dimensions", "Grain", "Why MV", "Checks", "TODOs"],
               [[t["tab"], t["class"], ", ".join(t["facts"]), ", ".join(t["dims"]), ", ".join(t["grain"]),
                 _notes(t["why_mv"]), _notes(t["checks"]), _notes(t["todos"])] for t in plan["tabs"]],
               [170, 90, 200, 220, 320, 360, 460, 460], wrap=(3, 4, 5, 6, 7, 8))


def _insights(wb, plan: dict, files: dict) -> None:
    _sheet(wb, "Incorta Insights",
           ["ID", "Dashboard", "Tab", "Tab class", "Title", "Power BI visual", "Incorta visualization", "Base table",
            "Dimensions", "Measures", "Result set", "Insight formulas", "Filters", "Sort", "Drill", "Objects used",
            "Expected rows", "Reconciled", "Status", "Rule evidence", "Notes"],
           [[i["id"], i["dashboard"], i["tab"], i.get("tab_class", ""), i["title"], i["pbi_visual"], i["visualization"],
             i["base_table"] or i.get("base_text", ""), i["dimensions"], i["measures"], i.get("result_set", ""),
             "\n".join(f"{f['measure']} = {f['formula']}" for f in i["formulas"]),
             i["filters"], i["sort"], i["drill"], i["objects"], i["expected_rows"], i["reconciled"], i["status"],
             i.get("rule_evidence", ""), _notes(i["notes"])] for i in plan["insights"]],
           [60, 140, 150, 90, 220, 150, 170, 170, 260, 300, 320, 420, 200, 160, 200, 260, 70, 80, 90, 220, 360],
           wrap=(5, 9, 10, 11, 13, 16, 20, 21), code=(12,), nums={17: "#,##0"})


def _measures(wb, plan: dict, files: dict) -> None:
    _sheet(wb, "Incorta Measures",
           ["Measure", "Power BI table", "Business view", "Incorta name", "Home", "Incorta function", "Rule",
            "Placement", "Incorta formula", "Joins used", "Expanded formula", "Power BI DAX", "Pattern", "Used by",
            "Used via", "Format", "Status", "Decision", "Checks", "Schema prereqs", "Notes"],
           [[m["measure"], m["pbi_table"], m["view"], m["incorta_name"], m.get("home"), m.get("incorta_function", ""),
             m.get("rule", ""), m.get("placement", ""), m["formula"], m.get("joins_used") or "-",
             m["formula_expanded"] if m["formula_expanded"] != m["formula"] else "", m["dax"], m["pattern"],
             ", ".join(m["used_by"]), ", ".join(m["used_via"]), m["format"], m["status"], m.get("decision", ""),
             _notes(m.get("checks")), _notes([f"{p['type']}: {p.get('column') or ', '.join(p['tables'])}"
                                              for p in m.get("prereqs") or []]), _notes(m["notes"])]
            for m in plan["measures"]],
           [170, 130, 120, 160, 110, 200, 120, 220, 420, 320, 360, 380, 170, 160, 160, 110, 90, 70, 360, 240, 360],
           wrap=(6, 8, 10, 14, 15, 19, 20, 21), code=(9, 11, 12))


def _manual_checks(wb, plan: dict, files: dict) -> None:
    groups = plan.get("manual_check_groups") or group_checks(plan["manual_checks"])
    _sheet(wb, "Manual Checks",
           ["ID", "Risk", "Rule", "Cause", "Count", "Affected insights / measures", "Impact", "Required action",
            "Checks (Manual Check Detail)"],
           [[g["id"], g["risk"], g["rule"], g["cause"], g["count"], g["affected"], g["impact"], g["action"],
             ", ".join(g["checks"])] for g in groups],
           [50, 60, 110, 380, 50, 380, 300, 360, 160], wrap=(4, 6, 7, 8, 9), nums={5: "#,##0"})


def _manual_check_detail(wb, plan: dict, files: dict) -> None:
    groups = plan.get("manual_check_groups") or group_checks(plan["manual_checks"])
    group_of = {c: g["id"] for g in groups for c in g["checks"]}
    _sheet(wb, "Manual Check Detail",
           ["ID", "Group", "Object", "Issue", "Impact", "Risk", "Required action"],
           [[c["id"], group_of.get(c["id"], ""), c["object"], c["issue"], c["impact"], c["risk"], c["action"]]
            for c in plan["manual_checks"]],
           [50, 50, 240, 420, 300, 60, 380], wrap=(3, 4, 5, 7))


def _reconciliation(wb, plan: dict, files: dict) -> None:
    if plan.get("reconciliation"):
        _sheet(wb, "Reconciliation",
               ["Insight", "Tab", "Title", "Variant", "Dashboard filter", "Result", "Power BI rows", "Incorta rows",
                "First keys", "Notes"],
               [[r["insight"], r["tab"], r["title"], r["variant"], r["filter"], r["result"], r["rows_truth"],
                 r["rows_incorta"], r["keys"], r["notes"]] for r in plan["reconciliation"]],
               [60, 150, 220, 140, 220, 260, 80, 80, 260, 360], wrap=(3, 5, 6, 9, 10), nums={7: "#,##0", 8: "#,##0"})


WRITERS = {
    'Decision Log': _decision_log,
    'Incorta Source Map': _source_map,
    'Power Query Lineage': _power_query_lineage,
    'Incorta Formula Columns': _formula_columns,
    'Schema Prereqs': _schema_prereqs,
    'Incorta MVs': _mvs,
    'Incorta Joins': _joins,
    'Incorta Business Schema': _business_schema,
    'Presentation Variables': _presentation_variables,
    'Incorta Dashboard Filters': _dashboard_filters,
    'Incorta Tabs': _tabs,
    'Incorta Insights': _insights,
    'Incorta Measures': _measures,
    'Manual Checks': _manual_checks,
    'Manual Check Detail': _manual_check_detail,
    'Reconciliation': _reconciliation,
}


def add_incorta_sheets(wb, plan: dict, files: dict | None = None) -> None:
    """Every Incorta sheet, in build order (SHEETS)."""
    files = files or {}
    for name in SHEETS:
        WRITERS[name](wb, plan, files)


def write_incorta_workbook(plan: dict, path, files: dict | None = None, overview: list | None = None):
    wb = Workbook()
    ws = wb.active
    ws.title = "Overview"
    s = plan["summary"]
    rows = [("Incorta Workbook", f"{s['report']}"), ("Generated", plan["generated_at"]), ("Rules", plan["spec"]),
            ("Physical schema", s["schema"]), ("Business schema", s["business_schema"]),
            ("Dashboard", f"{s['dashboard']} ({len(s['tabs'])} tabs: {', '.join(s['tabs'])})"),
            ("Tables loaded", s["tables_loaded"]), ("Materialized views", s["mvs"]), ("Joins", s["joins"]),
            ("Physical formula columns", s["formula_columns"]), ("Business view formulas", s["business_view_formulas"]),
            ("Insight formulas", s["insight_formulas"]), ("Measures in scope", s["measures"]),
            ("Measures needing a decision", s["measures_needing_design"]), ("Insights", s["insights"]),
            ("Dashboard filters", s["dashboard_filters"]),
            ("Filter x insight pairs not reached (before / after the fix)",
             f"{s.get('filter_reach_fails_before', 0)} / {s.get('filter_reach_fails', 0)}"),
            ("Insights reconciled with Power BI",
             ", ".join(f"{k} {v}" for k, v in sorted((s.get("reconciled") or {}).items(), key=lambda kv: -kv[1]))
             + (f" (truth: {s['reconcile_truth']})" if s.get("reconcile_truth") else "") or "not run (--reconcile)"),
            ("Decisions to settle", s["decisions"]),
            ("Manual checks (grouped rows / checks)",
             f"{s.get('manual_check_groups', s['manual_checks'])} / {s['manual_checks']}"),
            ("Complexity", s["complexity"]),
            ("Tabs by Incorta class", ", ".join(f"{k} {v}" for k, v in (s.get("tab_classes") or {}).items()) or "-"),
            ("Measures by home", ", ".join(f"{k} {v}" for k, v in sorted((s.get("measures_by_home") or {}).items(),
                                                                          key=lambda kv: -kv[1])) or "-"),
            ("Schema prerequisites", ", ".join(f"{k} {v}" for k, v in sorted((s.get("schema_prereqs") or {}).items()))
             or "none")]
    _set(ws, 1, 1, "Incorta Workbook", font=Font(bold=True, size=12))
    for r, (k, v) in enumerate(rows[1:], start=3):
        _set(ws, r, 1, k, font=Font(bold=True))
        _set(ws, r, 2, v, WRAP)
    r = len(rows) + 4
    _set(ws, r, 1, "Build order", font=Font(bold=True, size=12))
    for i, step in enumerate(overview or [], start=1):
        _set(ws, r + i, 1, f"Step {i}", font=Font(bold=True))
        _set(ws, r + i, 2, step, WRAP)
    ws.column_dimensions["A"].width = 30
    ws.column_dimensions["B"].width = 120
    add_incorta_sheets(wb, plan, files)
    wb.properties.title = f"{s['report']} Incorta Workbook"
    wb.properties.creator = "PBI Extraction Insights"
    wb.save(path)
    return path
