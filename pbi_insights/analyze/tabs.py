"""Tab model: for each report page (tab), its data visuals, their grouping columns and the measures they bind (fields
and visual-level filters, implicit aggregates included), slicers and page / report filters, the tab grain (grouping,
slicer and filter columns), the path a filter takes to each aggregated table and each table's role (fact, dimension,
unrelated). `usage` gives each measure its tab context (one entry per visual whose measure closure holds it); the shape
detectors (analyze/shapes.py) read it, and `pattern_matches` lists the library patterns of every measure and
calculated column in that context. A target classifies the tabs on top of this model (its own tab analyzer).

Metadata only: names, DAX, filter conditions as Power BI saved them. No data rows. The input is the dictionary
pipeline.analyze() returns; nothing here reads the file again.
"""
from __future__ import annotations

import dataclasses
import logging
import re

from ..library import T
from .dax_parser import DaxSyntaxError
from .dax_translate import ModelIndex
from .ir import CorrAgg, aggs_in, walk as ir_walk
from .planner import measure_dependencies
from .shapes import Shapes

log = logging.getLogger(__name__)


# ------------------------------------------------------------------------------------------ small helpers
def slugify(name: str, used: set | None = None) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", str(name or "").lower()).strip("-") or "tab"
    slug, n = base, 2
    while used is not None and slug in used:
        slug, n = f"{base}-{n}", n + 1
    if used is not None:
        used.add(slug)
    return slug


def col_text(table, column) -> str:
    return f"{table}[{column}]"


def ordered_closure(roots: list[str], deps: dict) -> list[str]:
    """roots and every measure they reference, each after its dependencies (a cycle is cut where it closes)."""
    out, done = [], set()

    def visit(name, stack):
        if name in done or name in stack:
            return
        stack.add(name)
        for d in deps.get(name, []):
            visit(d, stack)
        stack.discard(name)
        done.add(name)
        out.append(name)

    for r in roots:
        visit(r, set())
    return out


def filter_entry(f: dict, idx: ModelIndex) -> dict:
    kind = f.get("field_kind") or ""
    if kind == "Measure":
        name = idx.measure(f.get("field"))
        field, resolved = [f.get("table"), name or f.get("field")], bool(name)
    else:
        res = idx.column(f.get("table"), f.get("field"))
        field, resolved = (list(res) if res else [f.get("table"), f.get("field")]), bool(res)
    return {"level": f.get("level") or "", "field": field, "field_kind": kind, "resolved": resolved,
            "filter_type": f.get("filter_type") or "", "applied": bool(f.get("applied")),
            "condition": f.get("condition") or T("tab_class", "no_condition")}


def _ref(name: str) -> str:
    return name if name.endswith("]") else f"[{name}]"


# ------------------------------------------------------------------------------------------ the tabs
class TabModel:
    def __init__(self, data: dict):
        self.data = data
        self.report, self.model, self.graph = data["report"], data["model"], data["graph"]
        self.idx = ModelIndex(self.model)
        self.deps = measure_dependencies(self.model, self.idx)
        self.engine = self._engine()
        self._pages: dict = {}
        self.rows = {m["name"]: m for m in data.get("measures", [])}
        self.plans = {p["id"]: p for p in data.get("plans", []) if p.get("id")}
        self.engine.usage = self.usage()          # before any match: the engine caches per measure

    def _engine(self) -> Shapes:
        """The shape detectors the tabs use (a target's tab analyzer gives its home engine, a Shapes too)."""
        return Shapes(self.model, self.graph, self.deps)

    # ---- measures --------------------------------------------------------------------------------------
    def agg_tables(self, name: str) -> list[str]:
        """Tables the measure aggregates, its dependencies included: the IR's aggregates (the translator inlines
        referenced measures) and, for what it could not translate, the tables its DAX closure scans."""
        out = []
        tr = (self.rows.get(name) or {}).get("translation")
        if tr is not None and tr.ir is not None:
            out += [a.table for a in aggs_in(tr.ir, into_scalar=True)]
            out += [n.table for n in ir_walk(tr.ir) if isinstance(n, CorrAgg)]
        for d in ordered_closure([name], self.deps):
            m = self.idx.measures.get(d) or {}
            ast = self.engine.ast(d, m.get("dax") or "")
            if not isinstance(ast, DaxSyntaxError):
                out += self.engine.scanned_tables(ast, m.get("table") or "")
        return [t for t in dict.fromkeys(out) if t]

    # ---- one visual ------------------------------------------------------------------------------------
    def visual_entry(self, v: dict) -> dict:
        plan = self.plans.get(v.get("id"), {})
        measures, implicit, notes = [], [], []
        for ln in plan.get("lineage", []):
            if ln.get("kind") == "Measure" and ln.get("measure") and ln["measure"] not in measures:
                measures.append(ln["measure"])
        for f in v.get("fields") or []:
            if f.get("kind") == "Column" and f.get("agg"):
                res = self.idx.column(f.get("table"), f.get("field"))
                implicit.append({"name": f.get("display_name") or T("tab_class", "implicit_name", agg=f["agg"], field=f.get("field")), "agg": f["agg"],
                                 "column": list(res) if res else [f.get("table"), f.get("field")],
                                 "agg_tables": [res[0]] if res else [], "resolved": bool(res)})
            elif f.get("kind") == "Measure" and not self.idx.measure(f.get("field")):
                notes.append(T("tab_class", "measure_missing", measure=f.get("field")))
        vfilters = []
        for f in v.get("visual_filters") or []:
            if f.get("field_kind") == "Measure":
                name = self.idx.measure(f.get("field"))
                if name and name not in measures:
                    measures.append(name)
            vfilters.append(filter_entry(f, self.idx))
        groups = [[d.table, d.column] for d in plan.get("dims", []) if getattr(d, "table", None)]
        levels = []                                 # automatic date levels it groups by: (table, column, level)
        for f in v.get("fields") or []:
            res = self.idx.column(f.get("table"), f.get("field")) if f.get("date_level") else None
            if res and [res[0], res[1], f["date_level"]] not in levels:
                levels.append([res[0], res[1], f["date_level"]])
        tables = [t for name in measures for t in self.agg_tables(name)] + [t for im in implicit for t in im["agg_tables"]]
        return {"id": v.get("id"), "title": v.get("title") or "", "visual_type": v.get("visual_type"),
                "grouping": groups, "levels": levels, "measures": measures, "implicit_measures": implicit,
                "filters": vfilters,
                "agg_tables": [t for t in dict.fromkeys(tables) if t], "notes": notes}

    # ---- paths -------------------------------------------------------------------------------------------
    def path(self, table: str, fact: str) -> dict:
        """How a filter on `table` reaches the rows of `fact`: the many -> one chain from the fact, or why not."""
        if table == fact:
            return {"status": "same table", "hops": []}
        if table in self.graph.expanded(fact):
            hops = [f"{c}[{cc}] -> {p}[{pc}]" for c, cc, p, pc in self.graph.join_edges(fact, {table})]
            return {"status": "reaches", "hops": hops}
        out = {"status": "does not reach", "hops": []}
        rev = self.graph.reverse_entry(self.graph.expanded(fact))
        if rev:
            out["note"] = T("filter_reach", "path_note", entry=rev)
        return out

    def role(self, t: str) -> str:
        if self.graph.is_fact(t):
            return "fact"
        if self.graph.is_dimension(t):
            return "dimension"
        return "unrelated"

    # ---- one tab -----------------------------------------------------------------------------------------
    def page_context(self, page: dict) -> dict:
        """The tab's data visuals, slicers, page / report filters, grain and dashboard filter columns, computed once
        (the usage pre-pass and tab() share them)."""
        key = page.get("name")
        if key in self._pages:
            return self._pages[key]
        name = page["name"]
        visuals = [v for v in self.report.get("visuals", []) if v.get("page") == name]
        data_visuals = [self.visual_entry(v) for v in visuals if not v.get("decorative") and not v.get("is_slicer")]
        slicers = []
        for v in visuals:
            if not v.get("is_slicer"):
                continue
            cols = [f for f in v.get("fields") or [] if f.get("kind") == "Column"]
            for f in cols[:1] or [{}]:
                res = self.idx.column(f.get("table"), f.get("field"))
                sel = v.get("slicer_selection") or {}
                slicers.append({"visual": v.get("id"), "title": v.get("title") or "",
                                "field": list(res) if res else [f.get("table"), f.get("field")],
                                "resolved": bool(res), "condition": sel.get("condition") or T("tab_class", "no_saved_selection")})
        filters = [filter_entry(f, self.idx) for f in page.get("filters") or []]
        filters += [filter_entry(f, self.idx) for f in self.report.get("report_filters") or []]

        # grain
        grain: dict[tuple, list] = {}

        def add_grain(col, source):
            if col and col[0] and col[1]:
                src = grain.setdefault(tuple(col), [])
                if source not in src:
                    src.append(source)
        for v in data_visuals:
            for g in v["grouping"]:
                add_grain(g, "grouping")
            for f in v["filters"]:
                if f["field_kind"] != "Measure" and f["resolved"]:
                    add_grain(f["field"], "visual filter")
        for s in slicers:
            if s["resolved"]:
                add_grain(s["field"], "slicer")
        for f in filters:
            if f["field_kind"] != "Measure" and f["resolved"]:
                add_grain(f["field"], f"{f['level'].lower()} filter")
        grain_list = [{"table": t, "column": c, "sources": src} for (t, c), src in grain.items()]
        # dashboard filters (slicers, page and report filters) apply to every visual; a visual filter to its visual
        dash_cols = [k for k, src in grain.items() if any(s not in ("grouping", "visual filter") for s in src)]

        self._pages[key] = {"data_visuals": data_visuals, "slicers": slicers, "filters": filters, "grain": grain,
                            "grain_list": grain_list, "dash_cols": dash_cols}
        return self._pages[key]

    def usage(self) -> dict[str, list[dict]]:
        """measure -> one context per data visual whose measure closure holds it: its grouping columns and the
        filter columns it sees (the tab's slicers, page and report filters, its own visual filters). The home engine
        reads it (many-to-many crossing, selector cases)."""
        out: dict[str, list[dict]] = {}
        for page in self.report.get("pages", []):
            try:
                pc = self.page_context(page)
            except Exception:  # noqa: BLE001 - tab() reports the page; its measures get no usage
                log.exception("usage of tab %s", page.get("name"))
                continue
            for v in pc["data_visuals"]:
                own = {tuple(f["field"]) for f in v["filters"] if f["field_kind"] != "Measure" and f["resolved"]}
                u = {"tab": page.get("name"), "visual": v["id"],
                     "grouping": frozenset(tuple(g) for g in v["grouping"]),
                     "levels": frozenset(tuple(x) for x in v.get("levels") or ()),
                     "filters": frozenset(set(pc["dash_cols"]) | own)}
                for n in ordered_closure(v["measures"], self.deps):
                    out.setdefault(n, []).append(u)
        return out

    # ---- patterns ----------------------------------------------------------------------------------------
    def pattern_matches(self, errors: list | None = None) -> dict[str, list[dict]]:
        """Measure or Table[Column] -> the library patterns its DAX matches in its tab context (Shapes.match:
        pattern_id, family, evidence; no home), in model order: the measures, then the calculated columns.

        With `errors` (a list), an item whose detectors raise is left out and {measure, error type} is appended to it
        (optional enrichment, AGENTS.md "Errors"); without it the error propagates."""
        items = [(name, m.get("dax") or "", m.get("table") or "", False) for name, m in self.idx.measures.items()]
        items += [(f"{t}[{c}]", col["dax"], t, True) for (t, c), col in self.idx.columns.items()
                  if col.get("dax") and not col.get("auto_date")]
        out: dict[str, list[dict]] = {}
        for key, dax, home, column in items:
            try:
                usage = () if column else self.engine.usage.get(key, ())
                out[key] = [dataclasses.asdict(x) for x in self.engine.match(
                    self.engine.ast(key, dax), home, column=column, usage=usage, name="" if column else key)]
            except Exception as e:                # noqa: BLE001 - recorded per item, never silent
                if errors is None:
                    raise
                errors.append({"measure": key, "error": type(e).__name__})
        return out
