"""Tab closure: for each report page (tab), what an Incorta build of that tab needs, and its class:

  static      no measures (text, images, slicers only)
  direct      every measure has a direct Incorta home (schema / insight formula, lookup, level-based, rank, time
              series); facts combined in one visual share a dimension used on the tab
  result-set  direct, except measures that need an insight over a result set
  tab-mv      a measure whose home is an MV, facts in one visual with no shared dimension (or INCORTA_MULTI_FACT=mv),
              or one result-set measure used by TAB_MV_REUSE_MIN visuals or more. why_mv names the measures and rule.

Each measure's home comes from incorta_homes.HomeEngine (the rule table). Per tab:
  * the data visuals, their grouping columns and the measures they bind (fields and visual-level filters, implicit
    aggregates included), with the dependency closure in evaluation order (dependencies first);
  * facts (many-side tables that measures aggregate), dimensions (one-side tables: grouping, slicers, filters, and
    one-side tables a measure counts) and unrelated aggregated tables;
  * slicers and page / report filters, the tab grain (grouping, slicer and filter columns) and the path a slicer or
    filter takes to each fact;
  * schema_prereqs: what to build in the schema before the insights (source_mv: a table built with Power Query
    steps; schema_join: a multi-column TREATAS; key_flag / scope_flag: a TREATAS over a key set; base_table:
    CROSSFILTER(..., Both); alias_table: USERELATIONSHIP). They never change a measure's home or the tab class. A
    key-only TREATAS(VALUES(X[k]), Y[k]) is a key_flag on Y unless the tab's slicers, filters or grain filter both X
    and Y: then a scope_flag on k + those columns (each mapped to the table's own column), with a check;
  * per visual, the home of each measure it shows (measure_homes): a per-entity iterator (SUMX / AVERAGEX over
    VALUES / SUMMARIZE) whose keys the visual groups by (same column, or the two ends of a relationship) runs over
    one entity per cell, so that visual needs no result set. A measure's tab_home is the latest over its visuals,
    and the class comes from the visuals;
  * checks (tab-level points to verify) and one TODO at most per measure, so TODOs never outnumber measures.

Metadata only: names, DAX, filter conditions as Power BI saved them. No data rows. The input is the dictionary
pipeline.analyze() returns; nothing here reads the file again.
"""
from __future__ import annotations

import logging
import re
from collections import Counter

from ..library import T, lib
from .dax_parser import DaxSyntaxError
from .dax_translate import ModelIndex
from .incorta_homes import (DIRECT_HOMES, TODO, Home, HomeEngine, IncortaSettings, _snake, later,
                             RULE_BY_ID, kept_grouping, level_based_check, rank_of, removed_filters)
from .ir import CorrAgg, aggs_in, walk as ir_walk
from .planner import measure_dependencies

log = logging.getLogger(__name__)

IMPLICIT_FN = lib().implicit                 # visual aggregate -> (DAX function, Incorta function): functions.yaml
CLASSES = lib().tab_classes                  # targets/incorta/capabilities.yaml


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
class TabAnalyzer:
    def __init__(self, data: dict, settings: IncortaSettings | None = None):
        self.data = data
        self.report, self.model, self.graph = data["report"], data["model"], data["graph"]
        self.settings = settings or IncortaSettings.from_env()
        self.idx = ModelIndex(self.model)
        self.deps = measure_dependencies(self.model, self.idx)
        self.engine = HomeEngine(self.model, self.graph, self.deps, data.get("sources"), self.settings)
        self._pages: dict = {}
        self.rows = {m["name"]: m for m in data.get("measures", [])}
        self.plans = {p["id"]: p for p in data.get("plans", []) if p.get("id")}
        self.engine.usage = self.usage()          # before any home: the engine caches homes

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

    def ignore_spec(self, v: dict, ignore: frozenset, homes: dict, by_name: dict) -> dict | None:
        """The result set of a visual whose measures ignore a slicer / filter (ignore_filter).

        Result set: the dashboard filters on the removed columns are NOT applied; it groups by the kept columns first
        (groupBy needs the leading ones), then the visual's other columns, then the removed filtered columns; it holds
        the base measures and, per base measure inside a removal, a total column <leaf>_All = sum(<leaf>,
        groupBy(<kept columns>)). The insight on the result set groups by the visual's columns, applies the removed-
        column filters only to choose rows and reads the totals as max(<leaf>_All). A visual with no grouping on the
        removed columns whose measures all ignore them (a KPI card) applies those filters nowhere. Measures that use
        an ignore_filter measure are computed in the same insight."""
        if not ignore:                       # a measure another result-set rule decides keeps its own design
            return None
        grouping = [tuple(g) for g in v["grouping"]]
        removed = list(dict.fromkeys(c for n in sorted(ignore) for c in v["ignore"][n]["removed"]))
        moved = [n for n, h in homes.items() if n in ignore or h.home == "result_set" and h.rule == "inherits"
                 and self._origin_name_in(n, ignore, homes)]
        kept = list(dict.fromkeys(g for n in sorted(ignore) for g in v["ignore"][n]["group_by"]))
        totals = []
        for n in sorted(ignore):
            for leaf in self.removal_leaves(n) or [n]:
                t = next((x for x in totals if x["leaf"] == leaf and x["group_by"] == v["ignore"][n]["group_by"]), None)
                if t is None:
                    totals.append({"leaf": leaf, "group_by": v["ignore"][n]["group_by"], "for": [n],
                                   "own": leaf == n})
                elif n not in t["for"]:
                    t["for"].append(n)
        base = []
        for n in ordered_closure(moved, self.deps):
            if n not in moved and not self.deps.get(n) and n not in base:
                base.append(n)
        for n in moved:
            if not self.deps.get(n):
                base.append(T("ignore_filter", "base_measure", measure=n))
        shown = list(v["measures"]) + [im["name"] for im in v["implicit_measures"]]
        nowhere = all(n in moved for n in shown) and not any(c in grouping for c in removed)
        cols = ", ".join(col_text(*c) for c in removed)
        check = T("ignore_filter", "total_unchanged", columns=cols)
        for n in ignore:
            by_name[n]["checks"].append(f"{v['id']}: {check}")
            by_name[n]["needs_check"] = True
        return {"measures": moved, "origins": sorted(ignore), "removed": removed,
                "result_set_group": list(dict.fromkeys(kept + grouping + removed)), "base_measures": base,
                "totals": totals, "insight_group": grouping, "filters_nowhere": nowhere,
                "group_by": {n: v["ignore"][n]["group_by"] for n in sorted(ignore)}, "check": check}

    def removal_leaves(self, name: str) -> list[str]:
        """The base (leaf) measures inside the measure's CALCULATE(..., ALL / REMOVEFILTERS / ALLEXCEPT): each gets
        a total column in the result set. [] when the CALCULATE aggregates columns directly."""
        from .dax_parser import walk as ast_walk
        from .incorta_homes import REMOVAL_FNS
        dax = (self.idx.measures.get(name) or {}).get("dax") or ""
        ast = self.engine.ast(name, dax)
        if isinstance(ast, DaxSyntaxError):
            return []
        refs = []
        for n in ast_walk(ast):
            if n[0] == "func" and n[1] == "CALCULATE" and n[2] and any(
                    a[0] == "func" and a[1] in REMOVAL_FNS and a[1] != "ALLSELECTED" for a in n[2][1:]):
                refs += [self.idx.measure(x[1]) for x in ast_walk(n[2][0]) if x[0] == "ref" and self.idx.measure(x[1])]
        refs = list(dict.fromkeys(refs))
        return [x for x in ordered_closure(refs, self.deps) if not self.deps.get(x)]

    def _origin_name_in(self, name: str, ignore: frozenset, homes: dict) -> bool:
        """`name` inherits its result_set from a measure in `ignore` (through its dependencies)."""
        return bool(set(ordered_closure([name], self.deps)) & ignore)

    def measure_entry(self, name: str, bound: bool) -> dict:
        m = self.idx.measures.get(name) or {}
        tr = (self.rows.get(name) or {}).get("translation")
        h = self.engine.measure_home(name)
        return {"name": name, "kind": "measure", "table": m.get("table"), "bound": bound, "dax": m.get("dax") or "",
                "depends_on": list(self.deps.get(name, [])), "agg_tables": self.agg_tables(name),
                "translation": getattr(tr, "status", "") or "", **h.as_dict(), "_home": h}

    def implicit_entry(self, im: dict) -> dict:
        """Implicit aggregate (a column in Values): sum() / distinct() ..., or later when the column is calculated."""
        fn, inc = IMPLICIT_FN.get(im["agg"], (str(im["agg"]).upper(), T("unclassified", "implicit_function")))
        known = im["agg"] in IMPLICIT_FN and im["resolved"]
        rule = RULE_BY_ID["distinct_count" if fn == "DISTINCTCOUNT" else "aggregate" if known else "unclassified"]
        h = Home(im["name"], rule.home if known else TODO, rule.id, inc,
                 T("tab_class", "implicit_reason") if known else T("unclassified", "implicit_reason"),
                 not known, [] if known else [T("unclassified", "implicit_reason")],
                 own_home=RULE_BY_ID["aggregate"].home)
        ch = self.engine.column_home(*im["column"]) if im["resolved"] else None
        if ch:
            h.reads, h.blocked_by = self.engine._passed([], [ch])
            h.prereqs = [{"type": "mv_read", "function": "", "tables": [r["mv"]], "columns": [], "text": "",
                          "measure_read": r["ref"], "reason": T("mv_read", "reason_column", ref=r["ref"], mv=r["mv"])}
                         for r in h.reads]
        if ch and ch.home not in ("mv", TODO) and rank_of(ch.home) > rank_of(h.home):
            h.home, h.rule, h.inherited_from = ch.home, "inherits", ch.name
            h.incorta_function = T("inherits", "function", ref=ch.name)
            h.reason = T("inherits", "implicit_reason", column=ch.name, home=ch.home)
        return {"name": im["name"], "kind": "implicit", "table": im["column"][0], "bound": True,
                "dax": f"{fn}({col_text(*im['column'])})", "depends_on": [], "agg_tables": im["agg_tables"],
                "translation": "", **h.as_dict(), "_home": h}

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

    def tab(self, page: dict, slug: str) -> dict:
        name = page["name"]
        pc = self.page_context(page)
        data_visuals, slicers, filters = pc["data_visuals"], pc["slicers"], pc["filters"]
        grain, grain_list, dash_cols = pc["grain"], pc["grain_list"], pc["dash_cols"]

        # measures: closure (dependencies first) + implicit aggregates
        bound = list(dict.fromkeys(m for v in data_visuals for m in v["measures"]))
        order = ordered_closure(bound, self.deps)
        measures = [self.measure_entry(n, n in bound) for n in order]
        seen_implicit = set()
        for v in data_visuals:
            for im in v["implicit_measures"]:
                if im["name"] not in seen_implicit:
                    seen_implicit.add(im["name"])
                    measures.append(self.implicit_entry(im))
        by_name = {m["name"]: m for m in measures}
        closure_of = {v["id"]: set(ordered_closure(v["measures"], self.deps)) | {im["name"] for im in
                                                                               v["implicit_measures"]}
                      for v in data_visuals}

        # filter removals per visual: a removal that clears a slicer / filter the visual sees -> ignore_filter
        # (a result set without that filter); otherwise level_based, checked for the groupBy order
        removals_of = {}
        for m in measures:
            if m["kind"] == "measure" and "filter_removal" in m["rules_matched"]:
                dax = (self.idx.measures.get(m["name"]) or {}).get("dax") or ""
                removals_of[m["name"]] = self.engine.removals(self.engine.ast(m["name"], dax), m["table"] or "")
        for v in data_visuals:
            grouping = [tuple(g) for g in v["grouping"]]
            own = [tuple(f["field"]) for f in v["filters"] if f["field_kind"] != "Measure" and f["resolved"]]
            fcols = list(dict.fromkeys(dash_cols + own))
            v["ignore"] = {}
            for mname, rms in removals_of.items():
                if mname not in closure_of[v["id"]]:
                    continue
                for r in rms:
                    hit = removed_filters(r, grouping, fcols, self.graph)
                    if hit:
                        e = v["ignore"].setdefault(mname, {"removed": [], "group_by": kept_grouping(r, grouping,
                                                                                                self.graph)})
                        e["removed"] += [h for h in hit if h not in e["removed"]]
                    why = level_based_check(r, grouping, fcols, self.graph)
                    if why:
                        by_name[mname]["checks"].append(f"{v['id']}: {why}")
        # ranks: RANKX(ALL(col)) in a visual with other grouping columns ranks within them (they stay filtered)
        for m in measures:
            if m["kind"] != "measure" or "rank" not in m["rules_matched"]:
                continue
            dax = (self.idx.measures.get(m["name"]) or {}).get("dax") or ""
            for r in self.engine.rank_tables(self.engine.ast(m["name"], dax), m["table"] or ""):
                for v in data_visuals:
                    if m["name"] not in closure_of[v["id"]]:
                        continue
                    within = kept_grouping(r, [tuple(g) for g in v["grouping"]], self.graph)
                    if within:
                        m["checks"].append(T("rank", "within", visual=v["id"],
                                             columns=", ".join(col_text(*c) for c in within)))
        for m in measures:
            m["checks"] = list(dict.fromkeys(m["checks"]))
            m["needs_check"] = bool(m["checks"])

        # per visual: which per-entity iterators collapse (one entity per cell), and each measure's home there
        keys_of = {m["name"]: self.engine.entity_keys(m["name"]) for m in measures
                   if m["kind"] == "measure" and "per_entity" in m["rules_matched"]}
        for v in data_visuals:
            grouping = [tuple(g) for g in v["grouping"]]
            collapse = frozenset(o for o, keys in keys_of.items() if o in closure_of[v["id"]] and keys
                                 and all(self.covered(k, grouping) for ks in keys for k in ks))
            v["collapsed"] = sorted(collapse)
            ignore = frozenset(v["ignore"])
            vh = {m["name"]: (self.engine.measure_home(m["name"], collapse=collapse, ignore=ignore)
                              if m["kind"] == "measure" else m["_home"])
                  for m in measures if m["name"] in closure_of[v["id"]]}
            v["measure_homes"] = {n: h.home for n, h in vh.items()}
            v["measure_rules"] = {n: h.rule for n, h in vh.items()}
            v["ignore_filter"] = self.ignore_spec(v, frozenset(n for n in ignore if vh[n].rule == "ignore_filter"),
                                                  vh, by_name)
            for n in ignore:
                if vh[n].rule != "ignore_filter":     # its own result set (TOPN ...) must leave the filter out too
                    cols = ", ".join(col_text(*c) for c in v["ignore"][n]["removed"])
                    by_name[n]["checks"].append(T("ignore_filter", "own_result_set", visual=v["id"], columns=cols))
                    by_name[n]["needs_check"] = True
        for m in measures:
            vis = [v for v in data_visuals if m["name"] in v["measure_homes"]]
            m["tab_home"], m["tab_rule"] = m["home"], m["rule"]
            for v in vis:
                h, r = v["measure_homes"][m["name"]], v["measure_rules"][m["name"]]
                if v is vis[0] or later(m["tab_home"], h) != m["tab_home"]:      # the latest home over its visuals
                    m["tab_home"], m["tab_rule"] = h, r
            if m["tab_rule"] == "ignore_filter":
                m["tab_reason"] = RULE_BY_ID["ignore_filter"].reason
            m["collapsed_on"] = [v["id"] for v in data_visuals if m["name"] in v["collapsed"]]
            m["ignore_filter_on"] = [v["id"] for v in data_visuals if (v.get("ignore_filter") or {}).get(
                "measures") and m["name"] in v["ignore_filter"]["measures"]]

        # facts, dimensions
        agg = list(dict.fromkeys(t for v in data_visuals for t in v["agg_tables"]))
        facts = [t for t in agg if self.role(t) == "fact"]
        unrelated = [t for t in agg if self.role(t) == "unrelated"]
        dims = list(dict.fromkeys([t for (t, _c) in grain if t not in facts]
                                  + [t for t in agg if self.role(t) == "dimension"]))

        prereqs = self.schema_prereqs(order, facts + dims + unrelated + [t for t in agg if t not in facts + dims],
                                      measures, list(grain))
        checks, why_mv = [], []
        # several facts in one visual
        for v in data_visuals:
            vf = [t for t in v["agg_tables"] if t in facts]
            vd = [t for t in v["agg_tables"] if self.role(t) == "dimension"]
            if vf and vd:
                checks.append(T("multi_fact", "mixed_grain", visual=v["id"], dims=", ".join(vd), facts=", ".join(vf)))
            if len(vf) < 2:
                continue
            common = set.intersection(*[self.graph.expanded(f) - {f} for f in vf])
            used = {t for (t, _c) in grain}
            shared = sorted(common & used) if used else sorted(common)
            vm = sorted(closure_of[v["id"]] & {m["name"] for m in measures if set(m["agg_tables"]) & set(vf)})
            if not shared:
                why_mv.append({"rule": "no_shared_dimension", "measures": vm,
                               "reason": T("multi_fact", "no_shared_dimension", visual=v["id"], facts=", ".join(vf))})
            elif self.settings.multi_fact == "mv":
                why_mv.append({"rule": "multi_fact", "measures": vm,
                               "reason": T("multi_fact", "multi_fact_mv", visual=v["id"], facts=", ".join(vf))})
            else:
                checks.append(T("multi_fact", "tab_check", visual=v["id"], facts=", ".join(vf),
                                shared=", ".join(shared)))
        for t in unrelated:
            checks.append(T("tab_class", "unrelated", table=t))
        paths = []
        for kind, items in (("slicer", slicers), ("filter", filters)):
            for it in items:
                if not it["resolved"] or it.get("field_kind") == "Measure":
                    continue
                t, c = it["field"]
                for fact in facts:
                    p = {"from": kind, "field": [t, c], "fact": fact, **self.path(t, fact)}
                    paths.append(p)
                    same = self.idx.column(fact, c) if kind == "slicer" else None
                    if p["status"] == "does not reach" and same:
                        checks.append(T("filter_reach", "tab_slicer_ignored", column=col_text(t, c), fact=fact,
                                        same=col_text(*same)))
                    elif p["status"] == "does not reach":
                        checks.append(T("filter_reach", "tab_not_filtered", kind=kind, column=col_text(t, c), fact=fact,
                                        note=T("filter_reach", "tab_not_filtered_note", note=p["note"])
                                        if p.get("note") else ""))
        for f in filters:
            if not f["resolved"]:
                checks.append(T("filter_reach", "tab_filter_unresolved", level=f["level"], column=col_text(*f["field"])))
        for s in slicers:
            if not s["resolved"]:
                checks.append(T("filter_reach", "tab_slicer_unresolved", visual=s["visual"],
                                column=col_text(*s["field"])))
        todo_names = [m["name"] for m in measures if m["tab_home"] == TODO]
        if todo_names:
            checks.append(T("needs_design", "tab_decide", measures=", ".join(_ref(n) for n in todo_names)))

        # MV homes -> why_mv, by origin
        for m in measures:                   # an own mv home; the measures that read it from its MV follow it
            if m["tab_home"] == "mv":
                readers = [x["name"] for x in measures if any(r["ref"] == m["name"] for r in x.get("reads") or [])]
                why_mv.append({"rule": m.get("tab_rule", m["rule"]), "measures": [m["name"]] + readers,
                               "reason": m.get("tab_reason", m["reason"])})
        # result-set reuse
        # (an ignore_filter result set belongs to one visual: it does not count as reuse)
        rs_origins = [m["name"] for m in measures if m["own_home"] == "result_set" and m["rule"] != "inherits"]
        for o in rs_origins:
            n = sum(1 for v in data_visuals if any(h == "result_set" and (x == o or self._origin_name(x) == o)
                                                  for x, h in v["measure_homes"].items()))
            if self.settings.result_sets and n >= self.settings.reuse_min:
                why_mv.append({"rule": "result_set_reuse", "measures": [o],
                               "reason": T("result_set_reuse", "reason", measure=_ref(o), n=n,
                                           reuse_min=self.settings.reuse_min)})

        if not measures:
            klass = "static" if not data_visuals else "direct"
        elif why_mv:
            klass = "tab-mv"
        elif any(m["tab_home"] == "result_set" for m in measures):
            klass = "result-set"
        else:
            klass = "direct"
        for m in measures:
            m.pop("_home", None)
        tab = {"name": name, "slug": slug, "prefix": page.get("prefix"), "hidden": bool(page.get("hidden")),
               "class": klass, "visuals": data_visuals, "measures": measures, "closure_order": order,
               "facts": facts, "dims": dims, "unrelated": unrelated, "slicers": slicers, "filters": filters,
               "grain": grain_list, "paths": paths, "schema_prereqs": prereqs,
               "checks": list(dict.fromkeys(checks)), "why_mv": why_mv}
        tab["reasons"] = reasons(tab)
        tab["todos"] = todos(tab)
        return tab

    def schema_prereqs(self, order: list[str], tables: list[str], measures: list[dict],
                       grain: list[tuple] = ()) -> list[dict]:
        """Relationship-function prerequisites of the closure's measures (key flags scoped by the tab's grain), then a
        source_mv per table of the tab built with Power Query steps and a calc_table_mv per DAX calculated table a
        measure of the tab aggregates. One entry per (type, tables, columns), with the
        measures that need it."""
        out: dict[tuple, dict] = {}
        by_name = {m["name"]: m for m in measures}

        def add(p, names):
            key = (p["type"], tuple(p["tables"]), tuple(tuple(c) for c in p["columns"]))
            e = out.setdefault(key, {**{k: v for k, v in p.items()
                                        if k not in ("text", "function", "key_only", "calc_note")}, "measures": []})
            e["measures"] += [n for n in names if n not in e["measures"]]
        for name in order:
            for p in self.engine.measure_home(name).prereqs:
                if p.get("key_only"):
                    p, check = self.scope_key_flag(p, grain)
                    m = by_name.get(name)
                    if check and m is not None and check not in m["checks"]:
                        m["checks"].append(check)
                        m["needs_check"] = True
                add(p, [name])
        for t in dict.fromkeys(tables):
            users = [m["name"] for m in measures if t in m["agg_tables"]]
            why = self.engine.source_mv(t)
            if why:
                add({"type": "source_mv", "tables": [t], "columns": [],
                     "reason": T("source_mv", "reason", table=t, why=why)}, users)
            calc = self.engine.calc_table_mv(t)
            if calc and users:
                add({"type": "calc_table_mv", "tables": [t], "columns": [], "reason": calc}, users)
        return list(out.values())

    def own_column(self, table: str, g: tuple):
        """The column of `table` through which a filter on column g reaches it: g itself, or the table's own
        foreign key on its many -> one path to g's table. None when g does not filter the table."""
        t, c = g
        if t == table:
            return (table, c)
        if t not in self.graph.expanded(table):
            return None
        first = next((e for e in self.graph.join_edges(table, {t}) if e[0] == table), None)
        return (table, first[1]) if first else None

    def scope_key_flag(self, p: dict, grain) -> tuple[dict, str]:
        """A key-only flag (TREATAS(VALUES(X[k]), Y[k])) on this tab: a scope_flag on k + the columns through which
        the tab's slicers, filters and grain filter both X and Y, with a check; unchanged (exact) when there are none."""
        x, y = p["x"], p["y"]
        key = [list(c) for c in p["pairs"][0]]
        pairs, via = [], []
        for g in grain:
            xc, yc = self.own_column(x, g), self.own_column(y, g)
            pr = [list(xc), list(yc)] if xc and yc else None
            if not pr or pr == key:
                continue
            via.append(col_text(*g))
            if pr not in pairs:
                pairs.append(pr)
        if not pairs:
            return p, ""
        flag = T("scope_flag", "flag", x=_snake(x))
        cond = " and ".join(f"{a[0]}[{a[1]}] = {b[0]}[{b[1]}]" for a, b in [key] + pairs)
        q = {**p, "type": "scope_flag", "columns": [c for pr in [key] + pairs for c in pr], "pairs": [key] + pairs,
             "column": f"{y}[{flag}]", "scope_from": via,
             "reason": T("scope_flag", "tab_reason", flag=flag, y=y, x=x, condition=cond, columns=", ".join(via),
                         calc_note=p.get("calc_note", ""))}
        return q, T("scope_flag", "tab_scope", text=p["text"], columns=", ".join(via))

    def covered(self, key: tuple, grouping: list[tuple]) -> bool:
        """Does the visual's grouping fix this iterator key: the same column, or the other end of a relationship."""
        return tuple(key) in grouping or any(self.engine._relationship(g, key) for g in grouping)

    def _origin_name(self, name: str) -> str:
        return self._origin({"name": name})

    def _origin(self, m: dict) -> str:
        """The measure or column a home was inherited from, followed to the end of the chain."""
        name, seen = m["name"], set()
        while name not in seen:
            seen.add(name)
            if name.endswith("]") and self.idx.column(*name[:-1].split("[", 1)):
                return name
            h = self.engine.measure_home(name) if not name.endswith("]") else None
            if not h or h.rule != "inherits" or not h.inherited_from:
                return name
            name = h.inherited_from
        return name

    def run(self) -> dict:
        used: set = set()
        tabs = []
        for page in self.report.get("pages", []):
            slug = slugify(page.get("name"), used)
            try:
                tabs.append(self.tab(page, slug))
            except Exception as ex:  # noqa: BLE001 - one tab must not stop the others
                log.exception("tab %s could not be analysed", page.get("name"))
                err = f"{type(ex).__name__}: {ex}"
                tabs.append({"name": page.get("name"), "slug": slug, "prefix": page.get("prefix"), "class": "tab-mv",
                             "visuals": [], "measures": [], "closure_order": [], "facts": [], "dims": [],
                             "schema_prereqs": [],
                             "unrelated": [], "slicers": [], "filters": [], "grain": [], "paths": [],
                             "checks": [T("tab_class", "not_analysed_check", error=err)],
                             "why_mv": [{"rule": T("tab_class", "not_analysed_rule"), "measures": [],
                                         "reason": T("tab_class", "not_analysed_reason", error=err)}],
                             "reasons": [T("tab_class", "not_analysed_short", error=err)], "todos": []})
        homes, checks, prereqs, blocked, reads = {}, set(), set(), set(), set()
        for t in tabs:
            for m in t["measures"]:
                h = m.get("tab_home", m["home"])
                homes[m["name"]] = later(homes[m["name"]], h) if m["name"] in homes else h
                if m["needs_check"]:
                    checks.add(m["name"])
                if m.get("blocked_by"):
                    blocked.add(m["name"])
                if m.get("reads"):
                    reads.add(m["name"])
            for p in t["schema_prereqs"]:
                prereqs.add((p["type"], tuple(p["tables"]), tuple(tuple(c) for c in p["columns"])))
        s = self.settings
        return {"file": (self.data.get("summary") or {}).get("file"),
                "version": (self.data.get("summary") or {}).get("version"),
                "settings": {"INCORTA_RESULT_SETS": "on" if s.result_sets else "off",
                             "INCORTA_MULTI_FACT": s.multi_fact, "TAB_MV_REUSE_MIN": s.reuse_min,
                             "PERIOD_MV_MAX_ROWS": s.period_mv_max_rows},
                "warnings": list(s.warnings),
                "counts": {"tabs": len(tabs), **{c: sum(t["class"] == c for t in tabs) for c in CLASSES},
                           "measures": len(homes), "measures_by_home": dict(Counter(homes.values())),
                           "needs_check": len(checks),
                           "measure_status": measure_status(homes, blocked, reads),
                           "prereqs_by_type": dict(Counter(k[0] for k in sorted(prereqs)))},
                "tabs": tabs}


def measure_status(homes: dict, blocked, reads) -> dict:
    """Own todo, blocked (uses a todo measure), own mv, reads from an MV: counted separately (they overlap)."""
    return {"own_todo": sum(h == TODO for h in homes.values()), "blocked": len(set(blocked) & set(homes)),
            "own_mv": sum(h == "mv" for h in homes.values()), "reads_mv": len(set(reads) & set(homes))}


def reasons(tab: dict) -> list[str]:
    k = tab["class"]
    if k == "static":
        return [T("tab_class", "reason_static")]
    if k == "tab-mv":
        return [T("tab_class", "reason_why_mv", reason=w["reason"], rule=w["rule"]) for w in tab["why_mv"]]
    homes = Counter(m.get("tab_home", m["home"]) for m in tab["measures"])
    text = ", ".join(f"{n} {h}" for h, n in sorted(homes.items(), key=lambda x: rank_of(x[0])))
    if k == "result-set":
        rs = [_ref(m["name"]) for m in tab["measures"] if m.get("tab_home", m["home"]) == "result_set"
              and m.get("tab_rule", m["rule"]) != "inherits"]
        return [T("tab_class", "reason_result_set", measures=", ".join(rs)), T("tab_class", "reason_homes", homes=text)]
    if not tab["measures"]:
        return [T("tab_class", "reason_listing")]
    return [T("tab_class", "reason_direct", homes=text)]


def todos(tab: dict) -> list[str]:
    """One line at most per measure: its home needs work (todo, mv, result_set from its own DAX) or a check."""
    out = []
    for m in tab["measures"]:
        rule = m.get("tab_rule", m["rule"])
        own = rule != "inherits" and m.get("tab_home", m["home"]) in (TODO, "mv", "result_set")
        blocked = m.get("blocked_by") or []
        if not own and not m["needs_check"] and not blocked:
            continue
        parts = []
        if own:
            parts.append(T("tab_class", "todo_own", home=m.get("tab_home", m["home"]), rule=rule,
                           reason=m.get("tab_reason", m["reason"])))
        if blocked:
            parts.append(T("blocked", "todo_line", refs=", ".join(_ref(b) for b in blocked)))
        parts += m["checks"]
        out.append(f"{_ref(m['name'])} " + "; ".join(dict.fromkeys(parts)))
    return out


def tab_closure(data: dict, settings: IncortaSettings | None = None) -> dict:
    """pipeline.analyze() output -> {file, version, settings, counts, tabs: [...]}, JSON-ready."""
    return TabAnalyzer(data, settings).run()


# ------------------------------------------------------------------------------------------ the brief
def _cols(items) -> str:
    return ", ".join(col_text(*c) for c in items) or "-"


def _md(s) -> str:
    return str(s or "").replace("|", "\\|").replace("\n", " ")


def brief_md(tab: dict, file: str = "") -> str:
    L = [f"# Tab brief: {tab['name']}", ""]
    if file:
        L += [f"Source: `{file}` · metadata only (no data rows).", ""]
    L += [f"**Class: {tab['class']}**", ""]
    if tab["class"] == "tab-mv":
        L += ["**Why this tab needs an MV:** " + "; ".join(f"{w['reason']} ({', '.join(_ref(x) for x in w['measures'])})"
                                                            if w["measures"] else w["reason"] for w in tab["why_mv"]), ""]
    L += [f"- {r}" for r in tab["reasons"]] + [""]
    if tab["checks"]:
        L += ["Checks:"] + [f"- {c}" for c in tab["checks"]] + [""]

    L += ["## Build first", ""]
    if not tab["schema_prereqs"]:
        L.append("Nothing: the insights can be built on the schema as it is.")
    for p in tab["schema_prereqs"]:
        what = _cols(p["columns"]) if p["columns"] else ", ".join(p["tables"])
        users = ", ".join(_ref(n) for n in p["measures"]) or "-"
        L.append(f"- **{p['type']}** {what}: {p['reason']} (for {users})"
                 + (f". Run order: {' -> '.join(p['run_order'])}" if p.get("run_order") else ""))
    L.append("")

    L += ["## Visuals", ""]
    if not tab["visuals"]:
        L.append("No data visuals.")
    else:
        L += ["| ID | Title | Type | Grouping | Measures | Tables aggregated |", "|---|---|---|---|---|---|"]
        for v in tab["visuals"]:
            ms = [f"[{m}]" for m in v["measures"]] + [im["name"] for im in v["implicit_measures"]]
            L.append(f"| {v['id']} | {_md(v['title'])} | {v['visual_type']} | {_cols(v['grouping'])} | "
                     f"{_md(', '.join(ms)) or '-'} | {', '.join(v['agg_tables']) or '-'} |")
        vf = [(v["id"], f) for v in tab["visuals"] for f in v["filters"]]
        if vf:
            L += ["", "Visual-level filters:"] + [f"- {vid}: {col_text(*f['field'])} {f['condition']}" for vid, f in vf]
    L.append("")

    L += ["## Incorta home", ""]
    if not tab["measures"]:
        L.append("No measures.")
    else:
        L += ["| Measure | Home | Incorta function | Rule | Check? |", "|---|---|---|---|---|"]
        for m in tab["measures"]:
            rule = m["rule"] + (f" ({_ref(m['inherited_from'])})" if m["inherited_from"] else "")
            home = m["home"] if m.get("tab_home", m["home"]) == m["home"] else \
                f"{m['tab_home']} on this tab ({m['home']} from the DAX)"
            L.append(f"| {_md(_ref(m['name']))} | {home} | {_md(m['incorta_function'])} | {_md(rule)} | "
                     f"{'yes' if m['needs_check'] else '-'} |")
    L.append("")

    L += ["## Measures (dependencies first)", ""]
    if not tab["measures"]:
        L.append("No measures.")
    for m in tab["measures"]:
        role = "implicit aggregate" if m["kind"] == "implicit" else ("bound by a visual" if m["bound"] else "dependency")
        L += [f"### {_ref(m['name'])} ({role})", "",
              f"Home {m['home']} · {m['reason']} · aggregates {', '.join(m['agg_tables']) or '-'} · "
              f"uses {', '.join(f'[{d}]' for d in m['depends_on']) or 'no other measure'}"
              + (f" · one entity per cell on {', '.join(m['collapsed_on'])} (the grouping holds every key of the "
                 f"iterator): an insight formula there" if m.get("collapsed_on") else ""), "",
              "```dax", m["dax"].strip() or "(empty)", "```", ""]

    L += ["## Facts and dimensions", ""]
    L.append(f"- Facts: {', '.join(tab['facts']) or '(none)'}")
    L.append(f"- Dimensions: {', '.join(tab['dims']) or '(none)'}")
    if tab["unrelated"]:
        L.append(f"- Unrelated (no relationship): {', '.join(tab['unrelated'])}")
    L += ["", "## Grain", "", "The grouping, slicer and filter columns used on the tab.", ""]
    L += [f"- {col_text(g['table'], g['column'])} ({', '.join(g['sources'])})" for g in tab["grain"]] or ["- (none)"]

    L += ["", "## Slicers and filters", ""]
    for s in tab["slicers"]:
        saved = s["condition"] != T("tab_class", "no_saved_selection")
        L.append(f"- Slicer {s['visual']} on {col_text(*s['field'])}: "
                 + (f"default filter value {s['condition']} (the selection saved in the file, which users change; "
                    f"not a filter on the data)" if saved else "no default filter value"))
    for f in tab["filters"]:
        L.append(f"- {f['level']} filter on {col_text(*f['field'])}: {f['condition']}" + ("" if f["applied"] else " (not set)"))
    if not tab["slicers"] and not tab["filters"]:
        L.append("- (none)")

    L += ["", "## Slicer and filter paths to each fact", ""]
    if not tab["paths"]:
        L.append("- (none)")
    for p in tab["paths"]:
        line = f"- {p['from']} {col_text(*p['field'])} -> {p['fact']}: {p['status']}"
        if p["hops"]:
            line += " via " + " ; ".join(p["hops"])
        if p.get("note"):
            line += f" ({p['note']})"
        L.append(line)

    L += ["", "## TODO", ""] + ([f"- [ ] {t}" for t in tab["todos"]] or ["- (none)"]) + [""]
    return "\n".join(L)


def write_tabs(closure: dict, out_dir) -> dict:
    """Write <out_dir>/tab-closure.json and <out_dir>/<tab-slug>/brief.md. Returns {"json": path, "briefs": [...],
    "warnings": [...]}; a brief that cannot be written becomes a warning (and a brief saying so), never a stop."""
    import json
    from pathlib import Path

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    jpath = out / "tab-closure.json"
    jpath.write_text(json.dumps(closure, indent=1, ensure_ascii=False, default=str), encoding="utf-8")
    briefs, warnings = [], list(closure.get("warnings") or [])
    for tab in closure.get("tabs", []):
        d = out / tab["slug"]
        d.mkdir(exist_ok=True)
        try:
            text = brief_md(tab, closure.get("file") or "")
        except Exception as ex:  # noqa: BLE001
            log.exception("brief for %s failed", tab.get("name"))
            warnings.append(f"Brief for tab {tab.get('name')!r} not written ({type(ex).__name__}: {ex})")
            text = f"# Tab brief: {tab.get('name')}\n\nNot written ({type(ex).__name__}: {ex}). See tab-closure.json.\n"
        (d / "brief.md").write_text(text, encoding="utf-8")
        briefs.append(d / "brief.md")
    return {"json": jpath, "briefs": briefs, "warnings": warnings}
