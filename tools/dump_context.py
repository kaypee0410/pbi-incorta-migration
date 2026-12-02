"""Write a project map of a Power BI file: the names and definitions a person (or an assistant) needs to understand
the report, without any data.

    python tools/dump_context.py samples/MyReport.pbix [--out outputs]

Runs pipeline.analyze (no data reading) and writes <out>/<stem>_project_map.json with:
  tables          name, description, Power Query connector / server / database / source tables
  columns         table, name, type, description
  measures        name, table, folder, description, format string, DAX, measures used (direct and all),
                  columns used, visuals that show it
  measure_order   the measures in dependency order (a measure comes after every measure it uses)
  pages           name, page filters, slicers (field and the selection saved in the report), and each visual's
                  title with the measures and columns it uses and the slicer fields on its page ("slicers_on_page":
                  every slicer on the same page; slicers synced from other pages and edited visual interactions
                  are not read)
  report_filters, relationships, rls_roles (role names only)
  candidates      every uppercase token of 2-6 letters and every recurring word part found in these names,
                  each with the places it appears (input for a glossary)

Metadata only: no data rows, no Power Query or native SQL text (an 'Enter data' table keeps its rows in the M),
no RLS filter expressions, no connection strings, no row counts.
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from pbi_insights.analyze.dax_parser import DaxSyntaxError, parse_dax, walk as ast_walk  # noqa: E402
from pbi_insights.analyze.dax_translate import ModelIndex  # noqa: E402
from pbi_insights.analyze.planner import created_columns, measure_dependencies  # noqa: E402
from pbi_insights.pipeline import Options, analyze  # noqa: E402

# A name split into word parts: "NetAmountPY" -> Net, Amount, PY; "YTD_Amount %" -> YTD, Amount
# Uppercase letters joined by "/" or "&" stay whole: "NET O/S QTY" -> NET, O/S, QTY; "P&L" -> P&L
WORD_PART = re.compile(r"[A-Z]{1,6}(?:[/&][A-Z]{1,6})+(?![A-Za-z])|[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+")
UPPER_TOKEN = re.compile(r"[A-Z]{2,6}|[A-Z]{1,6}(?:[/&][A-Z]{1,6})+")


def ref(table: str | None, name: str | None) -> str:
    return f"{table}[{name}]" if table else f"[{name}]"


# ------------------------------------------------------------------------------------------------ sections
def tables_section(model: dict, sources: dict) -> list[dict]:
    out = []
    for t in model.get("tables", []):
        if t.get("auto_date"):
            continue
        src = sources.get(t["name"]) or {}
        m, sql = src.get("m") or {}, src.get("sql") or {}
        source_tables = list(dict.fromkeys([*(m.get("source_objects") or []), *(sql.get("objects") or [])]))
        out.append({
            "name": t["name"], "description": t.get("description") or "", "hidden": bool(t.get("hidden")),
            "calculated": bool(t.get("calculated")),
            "power_query": {"connector": m.get("connector"), "source_kind": m.get("source_kind"),
                            "server": m.get("server"), "database": m.get("database"),
                            "native_sql": bool(m.get("native_query")), "source_tables": source_tables} if m else None,
        })
    return out


def columns_section(model: dict) -> list[dict]:
    return [{"table": c["table"], "name": c["column"], "type": c.get("data_type"),
             "kind": "calculated" if c.get("dax") else (c.get("column_type") or "data"),
             "description": c.get("description") or "", "hidden": bool(c.get("hidden")),
             "folder": c.get("display_folder") or ""}
            for c in model.get("columns", []) if not c.get("auto_date")]


def resolve(idx: ModelIndex, name: str, home: str):
    """A bare [Name]: a measure if one has that name, else a column of the home table, else the only column of that
    name in the model. Uses ModelIndex.resolve when the translator has it, so both always agree."""
    if hasattr(idx, "resolve"):
        return idx.resolve(name, home)
    if idx.measure(name):
        return "measure", idx.measure(name)
    hit = idx.column(home, name)
    if hit:
        return "column", hit
    cands = [k for k in idx.columns if k[1].lower() == str(name).lower()]
    return ("column", cands[0]) if len(cands) == 1 else None


def direct_columns(dax: str, idx: ModelIndex, home: str) -> list[str]:
    """Columns the measure's own DAX names (not the ones reached through other measures)."""
    try:
        ast = parse_dax(dax or "")
    except DaxSyntaxError:
        return []
    created, out = created_columns(ast), []
    for n in ast_walk(ast):
        hit = None
        if n[0] == "col":
            hit = idx.column(n[1], n[2])
        elif n[0] == "ref" and str(n[1]).lower() not in created:
            kind, what = resolve(idx, n[1], home) or (None, None)    # the translator's rule for a bare [Name]
            hit = what if kind == "column" else None
        if hit and ref(*hit) not in out:
            out.append(ref(*hit))
    return out


def measures_section(data: dict, direct: dict, idx: ModelIndex, visuals_by_measure: dict) -> list[dict]:
    out = []
    for m in data["measures"]:
        out.append({
            "name": m["name"], "table": m["table"], "folder": m.get("display_folder") or "",
            "description": m.get("description") or "", "format_string": m.get("format_string") or "",
            "hidden": bool(m.get("hidden")), "dax": m.get("dax") or "",
            "measures_used": direct.get(m["name"], []), "measures_used_all": m.get("depends_on", []),
            "columns_used": direct_columns(m.get("dax"), idx, m["table"]),
            "base_columns": m.get("base_columns", []),
            "scope": m.get("scope"), "visuals": visuals_by_measure.get(m["name"], []),
        })
    return out


def measure_order(names: list[str], direct: dict) -> dict:
    """Level 0 uses no other measure; level n uses measures of lower levels only. Cycles are listed apart."""
    level: dict[str, int] = {}
    pending = {n: [d for d in direct.get(n, []) if d in direct] for n in names}
    while True:
        ready = [n for n, ds in pending.items() if all(d in level for d in ds)]
        if not ready:
            break
        for n in ready:
            level[n] = 1 + max((level[d] for d in pending[n]), default=-1)
            del pending[n]
    order = sorted(level, key=lambda n: (level[n], n.lower()))
    return {"order": [{"name": n, "level": level[n], "uses": direct.get(n, [])} for n in order],
            "cycles": sorted(pending)}


def filter_item(f: dict) -> dict:
    return {"level": f.get("level"), "field": ref(f.get("table"), f.get("field")), "field_kind": f.get("field_kind"),
            "type": f.get("filter_type"), "condition": f.get("condition"), "applied": f.get("applied")}


def slicer_item(v: dict) -> dict:
    """A slicer: the field(s) it filters and the selection saved in the report (same condition text as filters)."""
    fields = list(dict.fromkeys(ref(f.get("table"), f["field"]) for f in v.get("fields") or [] if f.get("field")))
    return {"id": v["id"], "title": v.get("title") or "", "type": v.get("visual_type"), "mode": v.get("slicer_mode"),
            "field": fields[0] if fields else None, "fields": fields,
            "selection": (v.get("slicer_selection") or {}).get("condition")}


def pages_section(report: dict) -> tuple[list[dict], dict]:
    by_page: dict[str, list] = defaultdict(list)
    visuals_by_measure: dict[str, list] = defaultdict(list)
    slicers: dict[str, list] = defaultdict(list)
    for v in report.get("visuals", []):
        if v.get("is_slicer"):
            slicers[v["page"]].append(slicer_item(v))
    for v in report.get("visuals", []):
        fields = v.get("fields") or []
        measures = list(dict.fromkeys(
            [f["field"] for f in fields if f.get("kind") == "Measure"]
            + [f["field"] for f in v.get("visual_filters") or [] if f.get("field_kind") == "Measure" and f.get("field")]))
        columns = list(dict.fromkeys(
            (f"{f['agg']}({ref(f.get('table'), f['field'])})" if f.get("agg") else ref(f.get("table"), f["field"]))
            for f in fields if f.get("kind") != "Measure"))
        for name in measures:
            visuals_by_measure[name].append(v["id"])
        by_page[v["page"]].append({
            "id": v["id"], "title": v.get("title") or "", "type": v.get("visual_type"),
            "decorative": bool(v.get("decorative")), "measures": measures, "columns": columns,
            "filters": [filter_item(f) for f in v.get("visual_filters") or []],
            "slicers_on_page": [] if v.get("decorative") else list(dict.fromkeys(
                s["field"] for s in slicers.get(v["page"], []) if s["id"] != v["id"] and s["field"])),
        })
    pages = [{"name": p["name"], "prefix": p.get("prefix"), "hidden": bool(p.get("hidden")),
              "filters": [filter_item(f) for f in p.get("filters") or []], "slicers": slicers.get(p["name"], []),
              "visuals": by_page.get(p["name"], [])}
             for p in report.get("pages", [])]
    return pages, visuals_by_measure


def relationships_section(model: dict) -> list[dict]:
    return [{"from": ref(r["from_table"], r["from_column"]), "to": ref(r["to_table"], r["to_column"]),
             "cardinality": f"{r.get('from_cardinality')}-to-{r.get('to_cardinality')}",
             "cross_filter": r.get("cross_filter"), "active": r.get("active")}
            for r in model.get("relationships", []) if not r.get("auto_date")]


# ------------------------------------------------------------------------------------------------ candidates
def name_places(out: dict) -> list[tuple[str, str]]:
    """(place, name) for every name in the map."""
    places = [(f"table: {t['name']}", t["name"]) for t in out["tables"]]
    places += [(f"column: {ref(c['table'], c['name'])}", c["name"]) for c in out["columns"]]
    places += [(f"measure: {ref(m['table'], m['name'])}", m["name"]) for m in out["measures"]]
    places += [(f"folder: {f}", f) for f in sorted({x["folder"] for x in out["measures"] + out["columns"]} - {""})]
    for p in out["pages"]:
        places.append((f"page: {p['name']}", p["name"]))
        places += [(f"visual: {v['id']}", v["title"]) for v in p["visuals"] if v["title"] and not v["decorative"]]
    for t in out["tables"]:
        for s in (t["power_query"] or {}).get("source_tables", []):
            places.append((f"source: {t['name']} <- {s}", s))
    places += [(f"role: {r}", r) for r in out["rls_roles"]]
    return places


def candidates(out: dict) -> dict:
    upper: dict[str, list] = defaultdict(list)
    parts: dict[str, list] = defaultdict(list)
    spelling: dict[str, dict] = defaultdict(lambda: defaultdict(int))
    for place, name in name_places(out):
        seen_upper, seen_part = set(), set()
        for w in WORD_PART.findall(str(name)):
            if UPPER_TOKEN.fullmatch(w) and w not in seen_upper:
                seen_upper.add(w)
                upper[w].append(place)
            key = w.lower()
            if len(key) >= 2 and key not in seen_part:
                seen_part.add(key)
                parts[key].append(place)
                spelling[key][w] += 1
    return {
        "uppercase_tokens": [{"token": t, "count": len(p), "places": p}
                             for t, p in sorted(upper.items(), key=lambda kv: (-len(kv[1]), kv[0]))],
        "word_parts": [{"part": max(spelling[k], key=spelling[k].get), "count": len(p), "places": p}
                       for k, p in sorted(parts.items(), key=lambda kv: (-len(kv[1]), kv[0])) if len(p) >= 2],
    }


# ------------------------------------------------------------------------------------------------ main
def project_map(path: Path) -> dict:
    data = analyze(path, Options(read_data=False, incorta=False))
    model, report = data["model"], data["report"]
    idx = ModelIndex(model)
    direct = measure_dependencies(model, idx)
    pages, visuals_by_measure = pages_section(report)
    out = {
        "file": path.name, "generated_at": data["summary"]["generated_at"], "version": data["summary"]["version"],
        "note": "Metadata only: no data rows, no M or native SQL text, no RLS filters, no connection strings.",
        "tables": tables_section(model, data["sources"]),
        "columns": columns_section(model),
        "measures": measures_section(data, direct, idx, visuals_by_measure),
        "measure_order": measure_order([m["name"] for m in data["measures"]], direct),
        "pages": pages,
        "report_filters": [filter_item(f) for f in report.get("report_filters") or []],
        "relationships": relationships_section(model),
        "rls_roles": sorted({r["role"] for r in model.get("roles", []) if r.get("role")}),
        "warnings": data["summary"].get("warnings", []),
    }
    out["candidates"] = candidates(out)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("file", type=Path, help=".pbix, .pbit or .bim")
    ap.add_argument("--out", type=Path, default=ROOT / "outputs", help="folder for <stem>_project_map.json")
    a = ap.parse_args(argv)
    logging.disable(logging.WARNING)
    try:
        result = project_map(a.file)
    finally:
        logging.disable(logging.NOTSET)
    a.out.mkdir(parents=True, exist_ok=True)
    dest = a.out / f"{a.file.stem}_project_map.json"
    dest.write_text(json.dumps(result, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    c = result["candidates"]
    print(f"{dest}: {len(result['tables'])} tables, {len(result['columns'])} columns, "
          f"{len(result['measures'])} measures, {len(result['pages'])} pages, "
          f"{len(c['uppercase_tokens'])} uppercase tokens, {len(c['word_parts'])} recurring word parts"
          + (f", {len(result['measure_order']['cycles'])} measures in a cycle" if result["measure_order"]["cycles"] else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
