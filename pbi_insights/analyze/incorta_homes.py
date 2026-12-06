"""Incorta home of each measure and calculated column: the earliest Incorta layer that can compute it.

Homes, from earliest to latest (HOME_ORDER):
  schema_formula   physical schema formula column (row level only: Incorta allows no aggregation there)
  insight_formula  a formula in the insight's measure tray (sum, count, distinct, average, ratios, conditions)
  lookup           lookup() / descendantOf()
  level_based      sum(x, groupBy(...)): a total at a coarser grain
  rank             rank() / denseRank(groupBy, orderBy)
  time_series      ago() / toDate()
  result_set       an insight over a result set (Incorta 2024.1+, INCORTA_RESULT_SETS=on), else mv
  mv               a materialized view
  todo             a person decides (presentation variables, relationship functions it cannot map, anything
                   unclassified); wins over all

Schema prerequisites are not homes: TREATAS (schema_join), CROSSFILTER(..., Both) (base_table) and USERELATIONSHIP
(alias_table) add a prerequisite and a check, and the measure keeps the home of what they wrap (PREREQ_FNS). A TREATAS
whose source table already reaches the target through relationships adds nothing. TREATAS over a key set of table X
filtered by columns c1..cn, inside a CALCULATE that filters Y on the same columns (the same variables), is a row-level
semi-join: a scope_flag prerequisite (a 0/1 column in_<x>_scope on Y's source MV, EXISTS on key + c1..cn) replaces
it, and the measure takes the home of what remains (HomeEngine.scope_flags). A key-only TREATAS(VALUES(X[k]), Y[k]) is
always a flag too, never a join: key_flag (in_<x>_keys, exact, no check) here; each tab turns it into a scope_flag
when its slicers, filters or grain filter both X and Y (tabs.TabAnalyzer.scope_key_flag). A flag over a DAX calculated
table X reads X's MV, which runs before Y's (run_order). A table
built with Power Query steps beyond select / rename / filter is a source_mv prerequisite of the tabs that use it
(HomeEngine.source_mv), never a measure home.

Ignoring a dashboard filter (confirmed in practice): Incorta has no per-measure "ignore this dashboard filter". A
REMOVEFILTERS / ALL / ALLEXCEPT that clears a column a tab's slicer, page filter or the visual's own filter sets
takes the tab-context rule ignore_filter (home result_set): a result set grouped by the visual's columns plus the
removed filtered columns, without those dashboard filters, and an insight over it that applies them and computes the
total with sum(x, groupBy(...)). Without such a filter the removal stays level_based (tabs.TabAnalyzer).

RULES is the rule table, read from the pattern library (library/patterns/*.yaml, the entries with an `order`): a rule
matches a DAX function set (("fn", {...}), the detector's function groups in library/functions.yaml) or a named shape
detector (("shape", name), see SHAPES: the detectors stay in Python). A measure's home is the latest home among its own
matching rules, the measures it references and the calculated columns it reads. Every reason, check and detail text
comes from the library too. docs/PATTERN_LIBRARY.md says how to add a rule; docs/INCORTA_CAPABILITIES.md explains them.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field

from ..library import T, lib
from .dax_parser import DaxSyntaxError, parse_dax, walk as ast_walk
from .dax_translate import ModelIndex, _one_value_read

log = logging.getLogger(__name__)
_L = lib()

HOME_ORDER = _L.home_order
DIRECT_HOMES = set(_L.direct_homes)
TODO = _L.todo_home


# ------------------------------------------------------------------------------------------ settings
@dataclass(frozen=True)
class IncortaSettings:
    result_sets: bool = True          # INCORTA_RESULT_SETS=on: insights over result sets exist (Incorta 2024.1+)
    multi_fact: str = "stitch"        # INCORTA_MULTI_FACT=stitch | mv
    reuse_min: int = 3                # TAB_MV_REUSE_MIN: visuals sharing one result-set measure -> tab MV
    period_mv_max_rows: int = 50_000_000   # PERIOD_MV_MAX_ROWS: a bigger period MV -> a result set instead
    warnings: tuple = ()

    @classmethod
    def from_env(cls, env=None) -> "IncortaSettings":
        """The only place these settings are read. Invalid values fall back to the default, with a warning."""
        env = os.environ if env is None else env
        warn = []
        rs = str(env.get("INCORTA_RESULT_SETS", "on")).strip().lower()
        if rs not in ("on", "off"):
            warn.append(f"INCORTA_RESULT_SETS={rs!r} is not on/off: using on")
            rs = "on"
        mf = str(env.get("INCORTA_MULTI_FACT", "stitch")).strip().lower()
        if mf not in ("stitch", "mv"):
            warn.append(f"INCORTA_MULTI_FACT={mf!r} is not stitch/mv: using stitch")
            mf = "stitch"
        raw = str(env.get("TAB_MV_REUSE_MIN", "3")).strip()
        try:
            reuse = int(raw)
            if reuse < 1:
                raise ValueError
        except ValueError:
            warn.append(f"TAB_MV_REUSE_MIN={raw!r} is not a whole number >= 1: using 3")
            reuse = 3
        default_max = int(_L.param("prior_period_mv", "max_rows_default"))
        raw = str(env.get("PERIOD_MV_MAX_ROWS", default_max)).strip().replace("_", "")
        try:
            max_rows = int(raw)
            if max_rows < 1:
                raise ValueError
        except ValueError:
            warn.append(f"PERIOD_MV_MAX_ROWS={raw!r} is not a whole number >= 1: using {default_max}")
            max_rows = default_max
        return cls(result_sets=rs == "on", multi_fact=mf, reuse_min=reuse, period_mv_max_rows=max_rows,
                   warnings=tuple(warn))


# ------------------------------------------------------------------------------------------ the rule table
@dataclass(frozen=True)
class Rule:
    id: str
    dax_pattern: str
    home: str
    incorta_function: str
    reason: str
    needs_check: bool
    match: tuple                      # ("fn", frozenset of DAX functions) | ("shape", detector name)
    applies: frozenset = frozenset({"measure"})      # "measure" and / or "column" (dax_shape.applies_to)


def _rule(p: dict) -> Rule:
    """A rule-table pattern of the library -> Rule."""
    shape = p["dax_shape"]
    det = shape["detector"]
    if det["kind"] == "functions":
        match = ("fn", _L.groups(*det["groups"]))
    elif det["kind"] in ("shape", "context"):
        match = (det["kind"], det["name"])
    else:
        match = ("default",)
    return Rule(p["id"], shape["description"], p["home"], p["implementations"][0]["incorta"], p["reason"],
                bool(p["needs_check"]), match, frozenset(shape["applies_to"]))


# function sets of the detectors (library/functions.yaml groups)
SHIFT_FNS = tuple(sorted(_L.group("time_shift")))
TODATE_FNS = tuple(sorted(_L.group("to_date")))
WINDOW_FNS = tuple(sorted(_L.group("window")))
OTHER_TI_FNS = tuple(sorted(_L.group("other_time")))
REMOVAL_FNS = tuple(sorted(_L.group("removal")))
SELECTOR_FNS = tuple(sorted(_L.group("selector")))
TABLE_BUILD_FNS = tuple(sorted(_L.group("table_build")))
DISTINCT_FNS = tuple(sorted(_L.group("distinct_count")))
TABLE_VALUED_FNS = tuple(sorted(_L.group("table_valued")))
PATH_FNS = tuple(sorted(_L.group("path")))
AGG_FNS = _L.groups("aggregate", "iterator")        # = dax_translate AGG | ITER (tests/test_library.py)
ITER_FNS = _L.group("iterator")

RULES: tuple[Rule, ...] = tuple(_rule(p) for p in _L.rule_patterns())
RULE_BY_ID = {r.id: r for r in RULES}
DEFAULT_RULE = _rule(_L.default_pattern())
# relationship functions -> schema prerequisite (type, what to build). The measure keeps the home of what they wrap.
PREREQ_FNS = _L.prereqs
KNOWN_FNS = set(_L.known_functions)
ENTITY_TABLE_FNS = set(_L.group("entity_table"))
COMPUTED_TABLE_FNS = set(_L.group("computed_table"))
CALC_AGG_FNS = set(_L.group("calc_aggregating"))
SIMPLE_PQ = set(_L.param("source_mv", "simple_steps"))     # besides mquery.SIMPLE_STEPS: a load filter in Incorta
PARAM_TABLE_FNS = tuple(_L.param("parameter_table", "table_functions"))
INEQ = {"<", "<=", ">", ">="}
# automatic date / time levels (T[Date].[Level]) SELECTEDVALUE can read as one value
DATE_LEVELS = {"year": "Year", "quarter": "Quarter", "month": "Month", "day": "Day", "monthno": "MonthNo",
               "quarterno": "QuarterNo"}


# ------------------------------------------------------------------------------------------ results
@dataclass
class Match:
    rule: Rule
    detail: str = ""
    removal: dict | None = None       # filter_removal: {"function", "tables", "columns", "keep"}
    check: str = ""                   # why this match needs a check ("" = no check)


@dataclass
class Home:
    name: str                         # measure name or "Table[Column]"
    home: str
    rule: str                         # deciding rule id, or "inherits"
    incorta_function: str
    reason: str
    needs_check: bool = False
    checks: list = field(default_factory=list)
    matches: list = field(default_factory=list)       # every Match of its own DAX
    inherited_from: str = ""
    own_home: str = ""                # the home from its own DAX only (before inheritance)
    prereqs: list = field(default_factory=list)       # schema prerequisites of its own DAX
    # what it uses, directly or through other measures: mv measures / columns it reads from their MV
    # ({"ref", "mv", "columns": kept (t, c) or None for a calculated column, "column"}) and todo ones it waits for
    reads: list = field(default_factory=list)
    blocked_by: list = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"home": self.home, "incorta_function": self.incorta_function, "rule": self.rule,
                "reason": self.reason, "needs_check": self.needs_check, "checks": list(self.checks),
                "inherited_from": self.inherited_from, "own_home": self.own_home,
                "rules_matched": [m.rule.id for m in self.matches], "prereqs": [dict(p) for p in self.prereqs],
                "reads": [{"ref": r["ref"], "mv": r["mv"]} for r in self.reads], "blocked_by": list(self.blocked_by)}


def measure_mv(name: str) -> str:
    """<Y>_MV: the MV an mv measure (or the table of a calculated column built in an MV) is read from."""
    import re
    base = re.sub(r"[^A-Za-z0-9]+", "_", str(name).split("[")[0] if str(name).endswith("]") else str(name))
    key = "table_mv" if str(name).endswith("]") else "mv"
    return T("mv_read", key, **({"table": base.strip("_")} if key == "table_mv" else {"measure": base.strip("_")})
             ).upper()[:60]


def rank_of(home: str) -> int:
    return len(HOME_ORDER) + 1 if home == TODO else HOME_ORDER.index(home)


def later(a: str, b: str) -> str:
    return a if rank_of(a) >= rank_of(b) else b


# ------------------------------------------------------------------------------------------ the engine
class HomeEngine:
    """Homes for the measures and calculated columns of one model. `graph` is the RelGraph, `sources` the
    analyze_sources() output (optional: without it the Power Query rule never fires)."""

    def __init__(self, model: dict, graph, deps: dict | None = None, sources: dict | None = None,
                 settings: IncortaSettings | None = None):
        from .planner import measure_dependencies
        self.model, self.graph = model, graph
        self.idx = ModelIndex(model)
        self.deps = deps if deps is not None else measure_dependencies(model, self.idx)
        self.sources = sources or {}
        self.settings = settings or IncortaSettings()
        tables = {t["name"]: t for t in model.get("tables", [])}
        self.param_tables = {n for n, t in tables.items() if t.get("calculated") and any(
            k in str(t.get("calc_dax") or "").upper() for k in PARAM_TABLE_FNS)}
        self.calc_tables = {n for n, t in tables.items() if t.get("calculated")} - self.param_tables
        self._homes: dict[str, Home] = {}
        self._col_homes: dict[tuple, Home] = {}
        self._ast: dict[str, object] = {}
        self._scope: dict[int, tuple] = {}
        # measure -> [{"tab", "visual", "grouping": frozenset((t, c)), "filters": frozenset((t, c))}], one per visual
        # whose measure closure holds it (analyze/tabs.py TabAnalyzer.usage); empty: the measure is on no tab
        self.usage: dict[str, list[dict]] = {}
        # presentation variables the selector cases ii / iii need: (table, column) -> {name, kind, defaults, measures}
        self.pvs: dict[tuple, dict] = {}

    # ---- parsing -------------------------------------------------------------------------------------
    def ast(self, key: str, dax: str):
        if key not in self._ast:
            try:
                self._ast[key] = parse_dax(dax or "")
            except DaxSyntaxError as ex:
                self._ast[key] = DaxSyntaxError(str(ex))
        return self._ast[key]

    def _col(self, n, home: str):
        if isinstance(n, tuple) and n and n[0] == "col":
            return self.idx.column(n[1], n[2])
        if isinstance(n, tuple) and n and n[0] == "ref":
            return self.idx.column(home, n[1])
        return None

    def _table(self, n):
        if isinstance(n, tuple) and n and n[0] in ("table", "name"):
            return self.idx.table(n[1])
        return None

    def scanned_tables(self, ast, home: str) -> list[str]:
        """Tables the expression aggregates row by row (SUM(T[c]), COUNTROWS(T), SUMX(FILTER(T, ...), ...))."""
        out = []

        def scanned(n):
            t = self._table(n)
            if t:
                return t
            if isinstance(n, tuple) and n and n[0] == "func" and n[1] in (
                    {"FILTER", "CALCULATETABLE", "KEEPFILTERS", "RELATEDTABLE"} | set(REMOVAL_FNS)) and n[2]:
                return scanned(n[2][0])
            return None
        for n in ast_walk(ast):
            if n[0] == "func" and n[2] and n[1] in AGG_FNS | {"COUNTROWS", "DISTINCTCOUNT",
                                                                           "DISTINCTCOUNTNOBLANK", "COUNTBLANK"}:
                c = self._col(n[2][0], home)
                t = c[0] if c else scanned(n[2][0])
                if t and t not in out:
                    out.append(t)
        return out

    # ---- shape detectors (each returns a detail text, "" when the shape is absent) -----------------------
    def _measure_ref(self, n, created) -> bool:
        return n[0] == "ref" and str(n[1]).lower() not in created and bool(self.idx.measure(n[1]))

    def shape_per_entity(self, ast, ctx) -> str:
        its = self.per_entity_iters(ast, ctx["home"])
        return its[0][1] if its else ""

    def per_entity_iters(self, ast, home: str) -> list[tuple]:
        """(iterator node, detail) per SUMX / AVERAGEX ... evaluated per entity. A SUMX over scope combos is not one:
        with the scope flag it is a plain sum."""
        from .planner import created_columns
        if isinstance(ast, DaxSyntaxError):
            return []
        created = created_columns(ast)
        flags = self.scope_flags(ast, home)
        out = []
        for n in ast_walk(ast):
            if n[0] != "func" or n[1] not in ITER_FNS | {"COUNTROWS"} or not n[2]:
                continue
            first = n[2][0]
            inner = first
            while inner[0] == "func" and inner[1] in ("FILTER", "KEEPFILTERS", "CALCULATETABLE") and inner[2]:
                inner = inner[2][0]
            entity = inner[0] == "func" and inner[1] in ENTITY_TABLE_FNS
            computed = inner[0] == "func" and inner[1] in COMPUTED_TABLE_FNS
            var_table = inner[0] == "name" and not self._table(inner)
            per_row = any(self._measure_ref(x, created) or (x[0] == "func" and x[1] == "CALCULATE")
                          for b in n[2] for x in ast_walk(b))
            if n[1] == "COUNTROWS" and not per_row and not computed:
                continue                                  # COUNTROWS(VALUES(c)) is a distinct count
            if computed or var_table or (per_row and (entity or n[1] in ITER_FNS)):
                scope = next((f for f in flags if f["iter_node"] is n), None)
                if scope and n[1] == "SUMX":
                    continue
                if scope:
                    keys = self._table_keys(first, home, _vars(ast))
                    what = T("per_entity", "detail_scope", iterator=n[1], x=scope["x"],
                             keys=", ".join(f"{t}[{c}]" for t, c in keys) if keys
                             else T("per_entity", "detail_scope_default"))
                else:
                    what = T("per_entity", "detail", iterator=n[1], table=_text(first),
                             per_row=T("per_entity", "detail_per_row") if per_row else "")
                out.append((n, what))
        return out

    def entity_keys(self, name: str) -> list | None:
        """The key columns of each per-entity iterator of the measure's own DAX ([[(t, c), ...], ...]); None when it
        has none or a key cannot be read (VALUES(table), a computed table ...)."""
        canon = self.idx.measure(name) or name
        m = self.idx.measures.get(canon) or {}
        home = m.get("table") or ""
        ast = self.ast(canon, m.get("dax") or "")
        its = self.per_entity_iters(ast, home)
        if not its:
            return None
        variables, out = _vars(ast), []
        for n, _ in its:
            keys = self._table_keys(n[2][0], home, variables)
            if not keys:
                return None
            out.append(keys)
        return out

    def _table_keys(self, x, home: str, variables: dict, depth: int = 0) -> list | None:
        x = _resolve(x, variables)
        if depth > 10 or not isinstance(x, tuple) or x[0] != "func" or not x[2]:
            return None
        fn, args = x[1], x[2]
        if fn in ("FILTER", "KEEPFILTERS", "CALCULATETABLE", "ADDCOLUMNS"):
            return self._table_keys(args[0], home, variables, depth + 1)
        if fn in ("VALUES", "DISTINCT"):
            c = self._col(args[0], home) if len(args) == 1 else None
            return [c] if c else None
        if fn in ("SUMMARIZE", "GROUPBY", "SUMMARIZECOLUMNS"):
            cols = [a for a in (args[1:] if fn != "SUMMARIZECOLUMNS" else args) if a[0] == "col"]
            keys = [self._col(a, home) for a in cols]
            return keys if keys and all(keys) else None
        return None

    # ---- scope flags (the forecast-scope pattern) ------------------------------------------------------
    def scope_flags(self, ast, home: str) -> list[dict]:
        """TREATAS(<VALUES(X[key]) filtered by X[c1..cn] = v1..vn>, Y[key]) inside a CALCULATE that also filters
        Y[c'1..c'n] = v1..vn (the same variables, `=` or TREATAS): a row-level semi-join on key + scope columns. Each
        hit becomes a flag column in_<x>_scope on Y's source MV."""
        if isinstance(ast, DaxSyntaxError) or not isinstance(ast, tuple):
            return []
        hit = self._scope.get(id(ast))
        if hit is not None and hit[0] is ast:
            return hit[1]
        variables, out = _vars(ast), []
        for n, up in _walk_up(ast):
            if n[0] != "func" or n[1] != "TREATAS" or len(n[2]) != 2:
                continue
            y_key = self._col(n[2][1], home)
            keyset, x_filters = _resolve(n[2][0], variables), []
            if keyset[0] == "func" and keyset[1] == "CALCULATETABLE" and keyset[2]:
                keyset, x_filters = keyset[2][0], keyset[2][1:]
            if not (y_key and x_filters and keyset[0] == "func" and keyset[1] in ("VALUES", "DISTINCT")
                    and len(keyset[2]) == 1):
                continue
            x_key, calc = self._col(keyset[2][0], home), up[-1] if up else None
            if not x_key or not calc or calc[0] != "func" or calc[1] not in ("CALCULATE", "CALCULATETABLE"):
                continue
            x_bind = [self._binding(f, home, variables) for f in x_filters]
            if not all(x_bind) or any(b[1][0] != x_key[0] for b in x_bind):
                continue
            y_bind = {}
            for f in calc[2][1:]:
                b = None if f is n else self._binding(f, home, variables)
                if b and b[1][0] == y_key[0]:
                    y_bind.setdefault(b[0], b[1])
            if {b[0] for b in x_bind} - set(y_bind):
                continue                                  # Y is not filtered on every scope column
            x, y = x_key[0], y_key[0]
            pairs = [[list(c), list(y_bind[v])] for v, c, _src in x_bind]
            whole = [src for _v, _c, src in x_bind if src[0] == "func" and src[1] in TABLE_VALUED_FNS]
            ctx_cols = [f"{c[0]}[{c[1]}]" for src in whole for c in [self._col(src[2][0], home) if src[2] else None]
                        if c] or [f"{yc[0]}[{yc[1]}]" for _xc, yc in pairs]
            it = next((a for a in reversed(up) if a[0] == "func" and a[1] in ITER_FNS), None)
            flag = T("scope_flag", "flag", x=_snake(x))
            cond = " and ".join(f"{x}[{xc[1]}] = {y}[{yc[1]}]" for xc, yc in [[x_key, y_key]] + pairs)
            out.append({
                "x": x, "y": y, "flag": flag, "key": [list(x_key), list(y_key)], "pairs": pairs,
                "iterator": it[1] if it else "", "iter_node": it, "whole_context": bool(whole),
                "context_columns": ctx_cols, "text": _text(n),
                "consumed": {_text(n)} | {_text(f) for f in x_filters if f[0] == "func"},
                "reason": T("scope_flag", "reason", flag=flag, y=y, x=x, condition=cond),
                "detail": T("scope_flag", "detail", x=x, key=x_key[1], y=y, flag=flag,
                            columns=", ".join(f"{yc[0]}[{yc[1]}]" for _xc, yc in pairs),
                            iterator=T("scope_flag", "detail_iterator", iterator=it[1]) if it else "")})
        self._scope[id(ast)] = (ast, out)
        return out

    def _binding(self, f, home: str, variables: dict):
        """`T[c] = v` or `TREATAS(v, T[c])` with v a VAR -> (v, (T, c), the VAR's expression), else None."""
        if f[0] == "bin" and f[1] in ("=", "=="):
            for a, b in ((f[2], f[3]), (f[3], f[2])):
                c = self._col(a, home) if a[0] == "col" else None
                if c and b[0] == "name" and str(b[1]).lower() in variables:
                    return str(b[1]).lower(), c, variables[str(b[1]).lower()]
        if f[0] == "func" and f[1] == "TREATAS" and len(f[2]) == 2:
            v, c = f[2][0], self._col(f[2][1], home)
            if c and v[0] == "name" and str(v[1]).lower() in variables:
                return str(v[1]).lower(), c, _resolve(v, variables)
        return None

    def shape_scope_flag(self, ast, ctx) -> str:
        return "; ".join(dict.fromkeys(f["detail"] for f in self.scope_flags(ast, ctx["home"])))

    def scope_check(self, ast, home: str) -> str:
        whole = [f for f in self.scope_flags(ast, home) if f["whole_context"]]
        cols = list(dict.fromkeys(c for f in whole for c in f["context_columns"]))
        return T("scope_flag", "whole_context", columns=", ".join(cols)) if whole else ""

    def _distinct_counts(self, ast, home: str) -> list[tuple]:
        out = []
        for n in ast_walk(ast):
            if n[0] != "func" or not n[2]:
                continue
            if n[1] in DISTINCT_FNS:
                out.append((n, self._col(n[2][0], home)))
            elif n[1] == "COUNTROWS" and n[2][0][0] == "func" and n[2][0][1] in ("VALUES", "DISTINCT") \
                    and len(n[2][0][2]) == 1 and self._col(n[2][0][2][0], home):
                out.append((n, self._col(n[2][0][2][0], home)))
        return out

    def shape_distinct_count(self, ast, ctx) -> str:
        return ", ".join(dict.fromkeys(T("distinct_count", "detail_mapped", dax=_text(n), table=c[0], column=c[1])
                                       if c else _text(n)
                                       for n, c in self._distinct_counts(ast, ctx["home"])))

    def shape_running_total(self, ast, ctx) -> str:
        for f in self._filters(ast):
            if f["removal"] and len(f["ineq_cols"]) == 1:
                return T("running_total", "detail", table=_text(f["table"]), column=f["ineq_cols"][0])
        return ""

    def calendar_specs(self, ast, home: str) -> list:
        """The calendar period counts of the DAX (analyze/periods.py calendar_spec): COUNTROWS / SUMX over the date
        table's rows in the anchor's period, in the measure's own filter context (not inside another CALCULATE's
        expression, an iterator or a FILTER condition: the translator keeps those as they are)."""
        from .periods import calendar_spec, date_key
        if isinstance(ast, DaxSyntaxError):
            return []
        key = ("calendar", id(ast))
        if key in self._scope:
            return self._scope[key][1]
        variables = _vars(ast)
        inside = set()
        for n in ast_walk(ast):
            if n[0] != "func" or not n[2]:
                continue
            if n[1] == "CALCULATE" and len(n[2]) > 1:
                inside |= {id(x) for x in ast_walk(n[2][0])}
            elif n[1] in ITER_FNS or n[1] == "FILTER":
                inside |= {id(x) for a in n[2][1:] for x in ast_walk(a)}
        out = [s for n in ast_walk(ast) if n[0] == "func" and n[1] in ("CALCULATE", "COUNTROWS", "SUMX")
               and id(n) not in inside
               for s in [calendar_spec(n, lambda x: _resolve(x, variables), lambda x: self._col(x, home), self._table,
                                       lambda c: date_key(self.idx.model, c))] if s]
        self._scope[key] = (ast, out)
        return out

    def shape_calendar_period_count(self, ast, ctx) -> str:
        return "; ".join(dict.fromkeys(
            T("calendar_period_count", "detail_todate" if s.todate else "detail", part=s.part.lower(), table=s.table,
              rows=T("calendar_period_count", "rows_sum") if s.func == "SUM" else T("calendar_period_count", "rows"),
              attrs=T("calendar_period_count", "detail_attrs", conds=" && ".join(_text(c) for c in s.conds))
              if s.conds else "")
            for s in self.calendar_specs(ast, ctx["home"])))

    def period_specs(self, ast, home: str) -> list:
        """The hand-written period filters of the DAX (analyze/periods.py): period to date (manual_period_to_date)
        and the whole period n back (date_filter_shift), one per CALCULATE that is one."""
        from .periods import calculate_spec
        if isinstance(ast, DaxSyntaxError):
            return []
        key = ("periods", id(ast))
        if key in self._scope:
            return self._scope[key][1]
        variables = _vars(ast)
        counts = {s.node for s in self.calendar_specs(ast, home)}     # a calendar count is not a period of a measure
        out = [s for n in ast_walk(ast) if n[0] == "func" and n[1] == "CALCULATE" and id(n) not in counts
               for s in [calculate_spec(n[2], lambda x: _resolve(x, variables), lambda x: self._col(x, home),
                                        self._table)] if s]
        self._scope[key] = (ast, out)
        return out

    def _period_detail(self, specs: list, kind: str) -> str:
        return "; ".join(dict.fromkeys(
            T("manual_period_to_date", "detail", part=s.part, table=s.date[0], column=s.date[1],
              lag=T("manual_period_to_date", "detail_lag") if s.n else "",
              move=T("manual_period_to_date", "detail_move", months=s.move) if s.move else "")
            if kind == "todate" else
            T("date_filter_shift", "detail", n=s.n, part=s.part.lower(), table=s.date[0], column=s.date[1])
            for s in specs if s.kind == kind))

    def shape_manual_period_to_date(self, ast, ctx) -> str:
        return self._period_detail(self.period_specs(ast, ctx["home"]), "todate")

    def shape_date_filter_shift(self, ast, ctx) -> str:
        return self._period_detail(self.period_specs(ast, ctx["home"]), "ago")

    def shape_snapshot(self, ast, ctx) -> str:
        for f in self._filters(ast):
            by_table = {}
            for c in f["ineq_cols"]:
                by_table.setdefault(c.split("[")[0], set()).add(c)
            hit = next((cs for cs in by_table.values() if len(cs) >= 2), None)
            if hit:
                return T("snapshot", "detail", columns=" and ".join(sorted(hit)))
        return ""

    def _filters(self, ast) -> list[dict]:
        out = []
        for n in ast_walk(ast):
            if n[0] != "func" or n[1] != "FILTER" or len(n[2]) < 2:
                continue
            table, pred = n[2][0], n[2][1]
            removal = table[0] == "func" and table[1] in REMOVAL_FNS
            cols = []
            for x in ast_walk(pred):
                if x[0] == "bin" and x[1] in INEQ:
                    pairs = ((x[2], x[3]), (x[3], x[2]))
                elif x[0] == "func" and x[1] == "ISONORAFTER" and len(x[2]) >= 2:
                    pairs = ((x[2][0], x[2][1]),)          # ISONORAFTER(d, MAX(d), DESC): d <= MAX(d) (ASC: >=)
                else:
                    continue
                for side, other in pairs:
                    if side[0] == "col" and not _is_literal(other):
                        name = f"{side[1]}[{side[2]}]"
                        if name not in cols:
                            cols.append(name)
            out.append({"table": table, "removal": removal, "ineq_cols": cols})
        return out

    def shape_related_far(self, ast, ctx) -> str:
        for n in ast_walk(ast):
            if n[0] == "func" and n[1] == "RELATED" and n[2]:
                c = self._col(n[2][0], ctx["home"])
                if not c:
                    continue
                bases = ctx.get("scanned") or [ctx["home"]]
                if not any(c[0] in [p for p, _, _ in self.graph.parents.get(b, [])] or c[0] == b for b in bases):
                    return T("related_far", "detail", table=c[0], column=c[1], bases=", ".join(bases))
        return ""

    def m2m_crossings(self, scanned, usage) -> list[dict]:
        """Many-to-many relationships that a grouping column or filter of the measure's visuals crosses to reach a
        table it aggregates: {fact, near: (t, c), far: (t, c), columns: [(t, c)], key: only the far key crosses}.
        The far side reaches the fact only through the relationship (not in the fact's expanded table); a
        one-direction relationship filters from its 'to' table only."""
        out = []
        for r in self.graph.many_to_many:
            ends = ((r.get("from_table"), r.get("from_column")), (r.get("to_table"), r.get("to_column")))
            for f in scanned:
                exp = self.graph.expanded(f)
                for near, far in (ends, ends[::-1]):
                    if near[0] not in exp or far[0] in exp:
                        continue
                    if r.get("cross_filter") != "Both" and far[0] != r.get("to_table"):
                        continue
                    reach = self.graph.expanded(far[0])
                    cols = sorted({c for u in usage for c in u["grouping"] | u["filters"]
                                   if c[0] in reach and c[0] not in exp})
                    if cols and not any(x["near"] == near and x["far"] == far for x in out):
                        out.append({"fact": f, "near": near, "far": far, "columns": cols,
                                    "key": all(tuple(c) == tuple(far) for c in cols), "relationship": r,
                                    "filtered": sorted({c for u in usage for c in u["filters"] if c in cols})})
        return out

    def m2m_prereqs(self, ast, home: str, usage) -> list[dict]:
        """m2m_slicer per column that crosses a many-to-many relationship and is not its key (directly or through a
        dimension): the measure keeps its home, the plan adds a High Manual Check (no MV is exact)."""
        if isinstance(ast, DaxSyntaxError) or not usage:
            return []
        out = []
        for x in self.m2m_crossings(self.scanned_tables(ast, home), usage):
            if x["key"]:
                continue
            r = x["relationship"]
            rel = T("m2m_slicer", "relationship", from_table=r.get("from_table"), from_column=r.get("from_column"),
                    to_table=r.get("to_table"), to_column=r.get("to_column"))
            for c in x["columns"]:
                if tuple(c) == tuple(x["far"]):
                    continue
                kind = T("m2m_slicer", "kind_filter" if c in x["filtered"] else "kind_grouping")
                col = f"{c[0]}[{c[1]}]"
                out.append({"type": "m2m_slicer", "function": "", "tables": sorted({x["fact"], x["near"][0], x["far"][0]}),
                            "columns": [list(c)], "relationship": rel, "fact": x["fact"], "kind": kind,
                            "text": col, "reason": T("m2m_slicer", "reason", kind=kind, column=col, relationship=rel,
                                                     fact=x["fact"])})
        return out

    def bridge_prereqs(self, ast, home: str, usage) -> list[dict]:
        """bridge_mv for each many-to-many relationship only its key crosses (exact: the measure keeps its home)."""
        if isinstance(ast, DaxSyntaxError) or not usage:
            return []
        return [{"type": "bridge_mv", "function": "", "tables": sorted({x["near"][0], x["far"][0]}),
                 "columns": [list(x["near"]), list(x["far"])], "text": "",
                 "reason": T("bridge_mv", "reason", key=f"{x['far'][0]}[{x['far'][1]}]", near=x["near"][0],
                             far=x["far"][0], columns=", ".join(f"{t}[{c}]" for t, c in x["columns"]))}
                for x in self.m2m_crossings(self.scanned_tables(ast, home), usage) if x["key"]]

    def calc_table_mv(self, table: str) -> str:
        """"" unless `table` is a DAX calculated table: then the schema prerequisite's reason (its MV is built first;
        the measures that aggregate it keep the homes their own DAX gives)."""
        return T("calc_table_mv", "reason", table=table) if table in self.calc_tables else ""

    def source_mv(self, table: str) -> str:
        """"" unless `table` is built with Power Query steps beyond select / rename / filter: then those steps (the
        table becomes its own MV in the Incorta source map, to build before the insights)."""
        m = (self.sources.get(table) or {}).get("m") or {}
        steps = [s for s in m.get("untranslated_steps") or [] if not any(s.endswith(f"({x})") for x in SIMPLE_PQ)]
        return T("source_mv", "detail", steps=", ".join(steps[:4]),
                 more=T("source_mv", "more") if len(steps) > 4 else "") if steps else ""

    def relationship_prereqs(self, ast, home: str) -> tuple[list, list]:
        """TREATAS / CROSSFILTER / USERELATIONSHIP in the DAX -> (prerequisites, texts of the calls it cannot map)."""
        out, unmapped = [], []
        if isinstance(ast, DaxSyntaxError):
            return out, unmapped
        variables = _vars(ast)
        flags = self.scope_flags(ast, home)
        consumed = set().union(*[f["consumed"] for f in flags]) if flags else set()
        for f in flags:
            out.append(self._reads_calc({
                "type": "scope_flag", "function": "TREATAS", "tables": sorted({f["x"], f["y"]}),
                "columns": [c for pr in [f["key"]] + f["pairs"] for c in pr], "pairs": [f["key"]] + f["pairs"],
                "column": f"{f['y']}[{f['flag']}]", "x": f["x"], "y": f["y"], "reason": f["reason"],
                "text": f["text"]}))
        for n in ast_walk(ast):
            if n[0] != "func" or n[1] not in PREREQ_FNS:
                continue
            fn, args = n[1], n[2]
            kind, template = PREREQ_FNS[fn]
            if fn == "TREATAS":
                if _text(n) in consumed:
                    continue
                src = [c for x in ast_walk(_resolve(args[0], variables)) if x[0] == "col"
                       for c in [self._col(x, home)] if c] if args else []
                tgt = [self._col(a, home) for a in args[1:]]
                if not src or len(src) != len(tgt) or not all(tgt):
                    unmapped.append(T("relationship_unmapped", "not_paired", text=_text(n)))
                    continue
                if all(sc[0] in self.graph.expanded(tc[0]) for sc, tc in zip(src, tgt)):
                    continue                              # the relationships already carry this filter
                keyset = _resolve(args[0], variables)
                if len(src) == 1 and keyset[0] == "func" and keyset[1] in ("VALUES", "DISTINCT"):
                    out.append(self._key_flag(src[0], tgt[0], _text(n)))
                    continue                              # key-only: a flag, never a join
                cols = list(dict.fromkeys(src + tgt))
                text = template.format(source=", ".join(f"{t}[{c}]" for t, c in src),
                                       target=", ".join(f"{t}[{c}]" for t, c in tgt))
            else:
                pair = [self._col(a, home) for a in args[:2]]
                rel = self._relationship(*pair) if len(pair) == 2 and all(pair) else None
                direction = ""
                if fn == "CROSSFILTER" and len(args) > 2 and args[2][0] in ("name", "str"):
                    direction = str(args[2][1]).upper()
                if rel is None:
                    unmapped.append(T("relationship_unmapped", "no_relationship", text=_text(n)))
                    continue
                if fn == "CROSSFILTER" and direction != "BOTH":
                    unmapped.append(T("relationship_unmapped", "direction", text=_text(n), direction=direction or "?"))
                    continue
                many, one = rel
                cols = [many, one]
                text = template.format(many=many[0], one=one[0], many_col=f"{many[0]}[{many[1]}]",
                                       one_col=f"{one[0]}[{one[1]}]")
            out.append({"type": kind, "function": fn, "tables": sorted({c[0] for c in cols}),
                        "columns": [list(c) for c in cols], "reason": text, "text": _text(n)})
        seen, unique = set(), []
        for pr in out:                                    # one prerequisite per (type, tables, columns)
            key = (pr["type"], tuple(pr["tables"]), tuple(tuple(c) for c in pr["columns"]))
            if key not in seen:
                seen.add(key)
                unique.append(pr)
        return unique, list(dict.fromkeys(unmapped))

    def _key_flag(self, xk, yk, text: str) -> dict:
        """TREATAS(VALUES(X[k]), Y[k']) -> a 0/1 column in_<x>_keys on Y's source MV (exact: no check)."""
        x, y = xk[0], yk[0]
        flag = T("key_flag", "flag", x=_snake(x))
        return self._reads_calc({
            "type": "key_flag", "function": "TREATAS", "tables": sorted({x, y}), "columns": [list(xk), list(yk)],
            "pairs": [[list(xk), list(yk)]], "column": f"{y}[{flag}]", "x": x, "y": y, "key_only": True,
            "reason": T("key_flag", "reason", flag=flag, y=y, y_key=yk[1], x=x, x_key=xk[1]), "text": text})

    def _reads_calc(self, p: dict) -> dict:
        """A flag over a DAX calculated table reads that table's MV, which must run before Y's source MV."""
        if p["x"] in self.calc_tables | self.param_tables:
            p["run_order"] = [T("scope_flag", "calc_run_order_x", x=p["x"]), T("scope_flag", "calc_run_order_y", y=p["y"])]
            p["calc_note"] = T("scope_flag", "calc_note", x=p["x"], y=p["y"])
            p["reason"] += p["calc_note"]
        return p

    def _relationship(self, a, b):
        """((many table, col), (one table, col)) of the model relationship joining columns a and b, or None."""
        for r in self.model.get("relationships", []):
            f, t = (r.get("from_table"), r.get("from_column")), (r.get("to_table"), r.get("to_column"))
            if {f, t} == {tuple(a), tuple(b)}:
                one_to_many = r.get("from_cardinality") == "one" and r.get("to_cardinality") == "many"
                return (t, f) if one_to_many else (f, t)
        return None

    def shape_relationship_unmapped(self, ast, ctx) -> str:
        if ctx.get("column"):
            fns = sorted({n[1] for n in ast_walk(ast) if n[0] == "func" and n[1] in PREREQ_FNS})
            return T("relationship_unmapped", "detail_column", functions=", ".join(fns)) if fns else ""
        return "; ".join(self.relationship_prereqs(ast, ctx["home"])[1])

    def shape_parameter_table(self, ast, ctx) -> str:
        sel = self.selector_cases(ast, ctx)
        skip = sel["arg_ids"] if sel["resolved"] else set()      # a parameter read by a resolved selector case
        for n in ast_walk(ast):
            if id(n) in skip:
                continue
            c = self._col(n, ctx["home"]) if n[0] in ("col",) else None
            t = c[0] if c else self._table(n)
            if t and t in self.param_tables:
                return T("parameter_table", "detail", table=t)
        return ""

    def shape_unclassified(self, ast, ctx) -> str:
        if isinstance(ast, DaxSyntaxError):
            return T("unclassified", "detail_parse", error=ast)
        unknown = sorted({n[1] for n in ast_walk(ast) if n[0] == "func" and n[1] not in KNOWN_FNS})
        return T("unclassified", "detail_unknown", functions=", ".join(unknown)) if unknown else ""

    def shape_calc_agg(self, ast, ctx) -> str:
        fns = sorted({n[1] for n in ast_walk(ast) if n[0] == "func" and n[1] in CALC_AGG_FNS})
        refs = [n[1] for n in ast_walk(ast) if n[0] == "ref" and self.idx.measure(n[1])
                and not self.idx.column(ctx["home"], n[1])]
        if fns or refs:
            return T("calc_column_agg", "detail", items=", ".join(fns + [f"[{r}]" for r in refs]))
        return ""

    def shape_calc_row(self, ast, ctx) -> str:
        return "" if self.shape_calc_agg(ast, ctx) else T("calc_column_row", "detail")

    # ---- one value of the user's selection (selector cases) --------------------------------------------
    def disconnected(self, table: str) -> bool:
        return not any(table in (r.get("from_table"), r.get("to_table")) for r in self.model.get("relationships", [])
                       if r.get("active", True) and not r.get("auto_date"))

    def selector_cases(self, ast, ctx) -> dict:
        """The one-value reads SELECTEDVALUE(c[, alt]) and IF(HASONEVALUE(c), VALUES(c)[, alt]) of the DAX, each with
        the case of every visual that uses the measure: "i" c is a grouping column, "ii" c is a slicer / filter
        column (the value used as a scalar), "iii" the same on a disconnected table whose value switches measures,
        None neither. `other`: selector functions that are no one-value read. `resolved`: every read resolves in
        every visual (and the measure is used somewhere)."""
        if "_sel" in ctx:
            return ctx["_sel"]
        out = {"calls": [], "other": [], "resolved": False, "arg_ids": set()}
        ctx["_sel"] = out
        if isinstance(ast, DaxSyntaxError):
            return out
        home, covered, variables = ctx["home"], set(), _vars(ast)
        anchors = {i for sp in self.period_specs(ast, home) + self.calendar_specs(ast, home)
                   for i in sp.anchors}                                              # a period filter's anchor
        for n in ast_walk(ast):
            if n[0] != "func" or id(n) in anchors:
                if isinstance(n, tuple) and n and id(n) in anchors:
                    covered.add(id(n))
                continue
            level, kind = None, "read"
            if n[1] == "SELECTEDVALUE" and n[2] and n[2][0][0] == "datepart" and n[2][0][1][0] == "col" \
                    and str(n[2][0][2]).lower() in DATE_LEVELS and self._col(n[2][0][1], home):
                arg, alt, level = n[2][0][1], (n[2][1] if len(n[2]) > 1 else None), DATE_LEVELS[str(n[2][0][2]).lower()]
                covered.add(id(n))
                out["arg_ids"].add(id(arg))
            elif n[1] == "SELECTEDVALUE" and n[2] and n[2][0][0] == "col" and self._col(n[2][0], home):
                arg, alt = n[2][0], (n[2][1] if len(n[2]) > 1 else None)
                covered.add(id(n))
                out["arg_ids"].add(id(arg))
            elif n[1] == "IF" and len(n[2]) > 1 and _one_value_read(n[2][0], n[2][1]) \
                    and self._col(n[2][1][2][0], home):
                arg, alt = n[2][1][2][0], (n[2][2] if len(n[2]) > 2 else None)
                covered.add(id(n[2][0]))
                out["arg_ids"] |= {id(n[2][0][2][0]), id(arg)}
            elif n[1] == "ISINSCOPE" and len(n[2]) == 1 and n[2][0][0] == "col" and self._col(n[2][0], home):
                arg, alt, kind = n[2][0], None, "scope"
                covered.add(id(n))
            else:
                continue
            out["calls"].append({"node": n, "column": tuple(self._col(arg, home)), "alt": alt, "cases": set(),
                                 "level": level, "kind": kind})
        out["other"] = sorted({n[1] for n in ast_walk(ast) if n[0] == "func" and n[1] in SELECTOR_FNS
                               and id(n) not in covered})
        measures = any(x[0] == "ref" and self.idx.measure(x[1]) and not self.idx.column(home, x[1])
                       for x in ast_walk(ast))
        for call in out["calls"]:
            names = {v for v, e in variables.items() if e is call["node"]}
            is_it = lambda x, c=call, nm=names: x is c["node"] or (x[0] == "name" and str(x[1]).lower() in nm)  # noqa: E731
            subject = any(x[0] == "func" and x[1] == "SWITCH" and x[2] and is_it(x[2][0])
                          or x[0] == "bin" and x[1] == "=" and (is_it(x[2]) or is_it(x[3])) for x in ast_walk(ast))
            switch = subject and measures and self.disconnected(call["column"][0])
            c = call["column"]
            for u in ctx.get("usage") or []:
                if call["kind"] == "scope":           # true / false known from the visual's grouping
                    call["cases"].add("scope")
                    continue
                levels = {(t, col): set() for t, col, _lv in u.get("levels") or ()}
                for t, col, lv in u.get("levels") or ():
                    levels[(t, col)].add(str(lv).lower())
                if call["level"]:                     # the row's level value: grouped by that level or the date
                    grouped = call["level"].lower() in levels.get(c, set()) or (c in u["grouping"] and c not in levels)
                else:                                 # one value per row: the column itself, not a level of it
                    grouped = c in u["grouping"] and c not in levels
                if grouped:
                    call["cases"].add("i")
                elif c in u["filters"] or self.disconnected(c[0]):   # no filter there: the variable's default
                    call["cases"].add("iii" if switch else "ii")
                else:
                    call["cases"].add(None)
        out["resolved"] = bool(out["calls"]) and not out["other"] and bool(ctx.get("usage")) and \
            all(None not in c["cases"] for c in out["calls"])
        return out

    def _case_columns(self, ast, ctx, case: str) -> str:
        sel = self.selector_cases(ast, ctx)
        if not sel["resolved"]:
            return ""
        return ", ".join(dict.fromkeys(f"{c['column'][0]}[{c['column'][1]}]" + (f".[{c['level']}]" if c["level"] else "")
                                       for c in sel["calls"] if case in c["cases"]))

    def shape_selector_in_scope(self, ast, ctx) -> str:
        cols = self._case_columns(ast, ctx, "scope")
        return T("selector_in_scope", "detail", columns=cols) if cols else ""

    def in_scope_check(self, ctx) -> str:
        calls = [c for c in ctx["_sel"]["calls"] if c["kind"] == "scope"]
        vis = sorted({u["visual"] for u in ctx.get("usage") or [] for c in calls if c["column"] in u["grouping"]})
        if not vis:
            return ""
        return T("selector_in_scope", "totals", columns=", ".join(dict.fromkeys(f"{t}[{c}]" for t, c in
                                                                                (x["column"] for x in calls))),
                 visuals=", ".join(vis))

    def shape_selector(self, ast, ctx) -> str:
        fns = sorted({n[1] for n in ast_walk(ast) if n[0] == "func" and n[1] in SELECTOR_FNS}) \
            if not isinstance(ast, DaxSyntaxError) else []
        if not fns or self.selector_cases(ast, ctx)["resolved"]:
            return ""
        return T("selector", "detail", functions=", ".join(fns))

    def shape_selector_row_value(self, ast, ctx) -> str:
        cols = self._case_columns(ast, ctx, "i")
        return T("selector_row_value", "detail", columns=cols) if cols else ""

    def shape_selector_filter_pv(self, ast, ctx) -> str:
        cols = self._case_columns(ast, ctx, "ii")
        return T("selector_filter_pv", "detail", columns=cols) if cols else ""

    def shape_selector_switch_pv(self, ast, ctx) -> str:
        cols = self._case_columns(ast, ctx, "iii")
        return T("selector_switch_pv", "detail", columns=cols) if cols else ""

    def pv_check(self, pid: str, ctx) -> str:
        """The presentation variables of a selector case ii / iii (registered for the build plan) and their check."""
        case = "ii" if pid == "selector_filter_pv" else "iii"
        out = []
        for c in ctx["_sel"]["calls"]:
            if case not in c["cases"]:
                continue
            t, col = c["column"]
            name = T("selector_filter_pv", "name", column=_snake(f"{t} {col}"))
            default = _text(c["alt"]) if c["alt"] is not None else T("selector_filter_pv", "default_blank")
            e = self.pvs.setdefault(c["column"], {"name": name, "table": t, "column": col, "kinds": [],
                                                  "defaults": [], "measures": []})
            kind = T(pid, "kind")
            for k, v in (("kinds", kind), ("defaults", default), ("measures", ctx.get("name") or "")):
                if v and v not in e[k]:
                    e[k].append(v)
            syntax = T("selector_filter_pv", "syntax_confirmed", ref=lib().pv_ref(name))
            out.append(T(pid, "pv", name=name, column=f"{t}[{col}]", default=default, syntax=syntax))
        return "; ".join(dict.fromkeys(out))

    # the detectors the library's shape rules name (dax_shape.detector.name); tests/test_library.py checks the names
    SHAPES = {"distinct_count": shape_distinct_count, "scope_flag": shape_scope_flag, "per_entity": shape_per_entity,
              "running_total": shape_running_total, "snapshot": shape_snapshot,
              "manual_period_to_date": shape_manual_period_to_date, "date_filter_shift": shape_date_filter_shift,
              "calendar_period_count": shape_calendar_period_count,
              "related_far": shape_related_far,
              "relationship_unmapped": shape_relationship_unmapped,
              "parameter_table": shape_parameter_table, "unclassified": shape_unclassified,
              "selector": shape_selector, "selector_row_value": shape_selector_row_value,
              "selector_filter_pv": shape_selector_filter_pv, "selector_switch_pv": shape_selector_switch_pv,
              "selector_in_scope": shape_selector_in_scope,
              "calc_agg": shape_calc_agg, "calc_row": shape_calc_row}

    # ---- matching ------------------------------------------------------------------------------------
    def matches(self, ast, home_table: str, column: bool = False, usage=(), name: str = "") -> list[Match]:
        if isinstance(ast, DaxSyntaxError):
            return [Match(RULE_BY_ID["unclassified"], T("unclassified", "detail_parse", error=ast))]
        fns = {n[1] for n in ast_walk(ast) if n[0] == "func"}
        ctx = {"home": home_table, "column": column, "usage": list(usage), "name": name,
               "scanned": self.scanned_tables(ast, home_table) or ([home_table] if column else [])}
        out = []
        for r in RULES:
            if r.match[0] == "context":         # decided by the tab (ignore_filter), not by the DAX
                continue
            if ("column" if column else "measure") not in r.applies:      # dax_shape.applies_to
                continue
            if r.match[0] == "fn":
                hit = sorted(fns & r.match[1])
                if hit:
                    out.append(self._fn_match(r, hit, ast, home_table))
            else:
                detail = self.SHAPES[r.match[1]](self, ast, ctx)
                if detail:
                    check = r.reason if r.needs_check else ""
                    if r.id == "scope_flag":
                        check = self.scope_check(ast, home_table)
                    elif r.id in ("selector_filter_pv", "selector_switch_pv"):
                        check = self.pv_check(r.id, ctx)
                    elif r.id == "selector_in_scope":
                        check = self.in_scope_check(ctx)
                    out.append(Match(r, detail, check=check))
        if not column:
            ids = {m.rule.id for m in out}
            agg = next((m for m in out if m.rule.id == "aggregate"), None)
            if agg and "distinct_count" in ids and agg.detail == "COUNTROWS" and \
                    sum(1 for x in ast_walk(ast) if x[0] == "func" and x[1] == "COUNTROWS") == \
                    sum(1 for x, _ in self._distinct_counts(ast, home_table) if x[1] == "COUNTROWS"):
                out.remove(agg)                   # COUNTROWS(VALUES(col)) is distinct(col), not a row count
            if ids & {"manual_period_to_date", "date_filter_shift"}:     # the period filter is no running total
                used = {s.removal for s in self.period_specs(ast, home_table)}
                if all(id(f["table"]) in used for f in self._filters(ast) if f["removal"] and f["ineq_cols"]):
                    out = [m for m in out if m.rule.id != "running_total"]
                    ids.discard("running_total")
            cal = self.calendar_specs(ast, home_table)
            if cal:                         # the calendar count's ALL(date) / DATESxTD is its period, nothing else
                used = {i for s in cal for i in s.consumed}
                if "running_total" in ids and all(id(f["table"]) in used for f in self._filters(ast)
                                                  if f["removal"] and f["ineq_cols"]):
                    out = [m for m in out if m.rule.id != "running_total"]
                    ids.discard("running_total")
                tds = [x for x in ast_walk(ast) if x[0] == "func" and x[1] in TODATE_FNS]
                if tds and all(id(x) in used for x in tds):
                    out = [m for m in out if m.rule.id != "period_to_date"]
                    ids.discard("period_to_date")
            if "running_total" in ids:      # the FILTER(ALL(d)) of a running total is not a level-based total
                out = [m for m in out if m.rule.id != "filter_removal" or m.removal and m.removal["function"] not in
                       ("ALL", "ALLSELECTED", "REMOVEFILTERS")]
            if "filter_removal" in ids and not self.removals(ast, home_table):
                out = [m for m in out if m.rule.id != "filter_removal"]      # only the table RANKX / TOPN ranks
            if "selector" in ids and "rank" in ids and self.blank_on_totals(ast):
                out = [m for m in out if m.rule.id != "selector"]            # IF(HASONEVALUE(x), RANKX(...))
        return out

    @staticmethod
    def blank_on_totals(ast) -> bool:
        """Every selector function is IF(HASONEVALUE(x) / ISINSCOPE(x), <RANKX ...>[, BLANK()]): the rank is blank
        on total rows, as an Incorta rank hides its total row. Not a presentation variable."""
        if isinstance(ast, DaxSyntaxError):
            return False
        guarded = set()
        for n in ast_walk(ast):
            if n[0] == "func" and n[1] == "IF" and len(n[2]) >= 2:
                cond, then = n[2][0], n[2][1]
                other = n[2][2] if len(n[2]) > 2 else ("empty",)
                if cond[0] == "func" and cond[1] in ("HASONEVALUE", "ISINSCOPE") and any(
                        x[0] == "func" and x[1] == "RANKX" for x in ast_walk(then)) and (
                        other[0] == "empty" or other[0] == "func" and other[1] == "BLANK"):
                    guarded.add(id(cond))
        sel = [n for n in ast_walk(ast) if n[0] == "func" and n[1] in SELECTOR_FNS]
        return bool(sel) and all(id(n) in guarded for n in sel)

    @staticmethod
    def _ranked_tables(ast) -> set:
        """ids of the table arguments RANKX and TOPN rank (RANKX(ALL(c), ...), TOPN(n, ALL(c), ...)): the rows they
        order, not a filter removal."""
        out = set()
        for n in ast_walk(ast):
            if n[0] == "func" and n[1] == "RANKX" and n[2]:
                out.add(id(n[2][0]))
            elif n[0] == "func" and n[1] == "TOPN" and len(n[2]) > 1:
                out.add(id(n[2][1]))
        return out

    def topn_shape(self, name: str) -> dict | None:
        """CALCULATE([m], TOPN(n, ALL/VALUES(col) | col, [order])) alone (a Top N sum) or in
        DIVIDE(<it>, CALCULATE([m2], REMOVEFILTERS / ALL(...))) (a Top N share): {n, column, order_by, desc, measure,
        share_of, removal}. None for any other TOPN use."""
        canon = self.idx.measure(name) or name
        m = self.idx.measures.get(canon) or {}
        home = m.get("table") or ""
        ast = self.ast(canon, m.get("dax") or "")
        if isinstance(ast, DaxSyntaxError):
            return None
        env = {}
        while ast[0] == "var":
            env.update({k: v for k, v in ast[1]})
            ast = ast[2]

        def resolve(n):
            return env.get(n[1], n) if n[0] == "name" else n

        def topn_of(calc):
            n = resolve(calc)
            if n[0] != "func" or n[1] != "CALCULATE" or len(n[2]) != 2 or n[2][0][0] != "ref":
                return None
            t = resolve(n[2][1])
            if t[0] != "func" or t[1] != "TOPN" or len(t[2]) < 3 or t[2][0][0] != "num":
                return None
            tab = t[2][1]
            if tab[0] == "func" and tab[1] in ("ALL", "VALUES", "DISTINCT") and len(tab[2]) == 1:
                tab = tab[2][0]
            col = self._col(tab, home)
            order = resolve(t[2][2])
            if not col or order[0] != "ref" or not self.idx.measure(order[1]):
                return None
            desc = not (len(t[2]) > 3 and t[2][3][0] == "name" and str(t[2][3][1]).upper() == "ASC")
            return {"n": int(t[2][0][1]), "column": col, "order_by": self.idx.measure(order[1]), "desc": desc,
                    "measure": self.idx.measure(n[2][0][1]) or n[2][0][1], "share_of": None, "removal": None}

        body = resolve(ast)
        shape = topn_of(body)
        if shape is None and body[0] == "func" and body[1] == "DIVIDE" and len(body[2]) in (2, 3):
            shape = topn_of(body[2][0])
            den = resolve(body[2][1])
            if shape is None or den[0] != "func" or den[1] != "CALCULATE" or len(den[2]) != 2                     or den[2][0][0] != "ref" or den[2][1][0] != "func" or den[2][1][1] not in REMOVAL_FNS                     or den[2][1][1] == "ALLSELECTED":
                return None
            shape["share_of"] = self.idx.measure(den[2][0][1]) or den[2][0][1]
            shape["removal"] = self._removal(den[2][1], home)
        return shape

    def rank_tables(self, ast, home_table: str) -> list[dict]:
        """RANKX(ALL(col), ...): the removal of the ranked table (the columns it ranks over)."""
        if isinstance(ast, DaxSyntaxError):
            return []
        return [self._removal(n[2][0], home_table) for n in ast_walk(ast)
                if n[0] == "func" and n[1] == "RANKX" and n[2] and n[2][0][0] == "func"
                and n[2][0][1] in REMOVAL_FNS]

    def _fn_match(self, r: Rule, hit: list, ast, home_table: str) -> Match:
        m = Match(r, ", ".join(hit), check=r.reason if r.needs_check else "")
        if r.id == "filter_removal":
            n = next(x for x in ast_walk(ast) if x[0] == "func" and x[1] in hit)
            m.removal = self._removal(n, home_table)
            m.detail = _text(n)
        elif r.home == "time_series":
            m.check = self._time_check(r, ast, home_table, hit) or m.check
        return m

    def removals(self, ast, home_table: str) -> list[dict]:
        if isinstance(ast, DaxSyntaxError):
            return []
        ranked = self._ranked_tables(ast)
        ranked |= {s.removal for s in self.period_specs(ast, home_table)}    # a period filter's ALL(date): no removal
        ranked |= {i for s in self.calendar_specs(ast, home_table) for i in s.consumed}
        return [self._removal(n, home_table) for n in ast_walk(ast)
                if n[0] == "func" and n[1] in REMOVAL_FNS and id(n) not in ranked]

    def _removal(self, n, home_table: str) -> dict:
        fn, args = n[1], n[2]
        tables, cols, keep, unresolved = [], [], [], []
        if not args or all(a[0] == "empty" for a in args):
            tables = ["*"]
        for i, a in enumerate(args):
            if a[0] == "empty":
                continue
            t, c = self._table(a), self._col(a, home_table)
            if fn == "ALLEXCEPT" and i > 0:
                (keep.append(c) if c else unresolved.append(_text(a)))
            elif t:
                tables.append(t)
            elif c:
                cols.append(c)
            else:
                unresolved.append(_text(a))
        return {"function": fn, "text": _text(n), "tables": tables, "columns": cols, "keep": keep,
                "unresolved": unresolved}

    def _time_check(self, r: Rule, ast, home_table: str, hit: list) -> str:
        why = []
        for n in ast_walk(ast):
            if n[0] != "func" or n[1] not in hit:
                continue
            if any(a[0] == "str" for a in n[2]):
                why.append(T("time_shift", "fiscal", function=n[1]))
            for a in n[2]:
                c = self._col(a, home_table)
                if c and self.graph.is_dimension(c[0]):
                    why.append(T("time_shift", "calendar", function=n[1], table=c[0]))
                    break
        if r.needs_check:
            why.append(r.reason)
        return "; ".join(dict.fromkeys(why))

    # ---- homes ---------------------------------------------------------------------------------------
    def column_home(self, table: str, column: str) -> Home | None:
        key = (table, column)
        if key in self._col_homes:
            return self._col_homes[key]
        c = self.idx.columns.get(key)
        if not c or not c.get("dax"):
            return None
        ast = self.ast(f"{table}[{column}]", c["dax"])
        ms = self.matches(ast, table, column=True)
        h = self._decide(f"{table}[{column}]", ms, [], [])
        self._col_homes[key] = h
        return h

    def measure_home(self, name: str, _stack=None, collapse: frozenset = frozenset(),
                     ignore: frozenset = frozenset()) -> Home:
        """The measure's home. `collapse`: measures whose per-entity iterators run over one entity per cell (the
        visual groups by every key), so per_entity does not apply to them. `ignore`: measures whose filter removal
        clears a slicer / filter of the tab, so filter_removal becomes ignore_filter (result_set) for them."""
        canon = self.idx.measure(name) or name
        key = (canon, collapse, ignore) if collapse or ignore else canon
        if key in self._homes:
            return self._homes[key]
        stack = _stack or set()
        m = self.idx.measures.get(canon)
        if m is None:
            u = RULE_BY_ID["unclassified"]
            h = Home(canon, u.home, u.id, u.incorta_function, T("unclassified", "not_in_model_reason"), True,
                     [T("unclassified", "not_in_model_check")])
            self._homes[canon] = h
            return h
        if canon in stack:                       # a cycle: decided by its own DAX only
            cyc = _L.pattern("cycle")
            return Home(canon, cyc["home"], cyc["id"], "", cyc["reason"], True, [cyc["reason"]])
        stack = stack | {canon}
        ast = self.ast(canon, m.get("dax") or "")
        ms = self.matches(ast, m.get("table") or "", usage=self.usage.get(canon, ()), name=canon)
        if canon in collapse:
            ms = [x for x in ms if x.rule.id != "per_entity"]
        if canon in ignore:                      # last, as in the rule table: another result_set rule wins a tie
            ms = [x for x in ms if x.rule.id != "filter_removal"] + [
                Match(RULE_BY_ID["ignore_filter"], x.detail, removal=x.removal) for x in ms
                if x.rule.id == "filter_removal"]
        dep_homes = [self.measure_home(d, stack, collapse, ignore) for d in self.deps.get(canon, [])]
        col_homes = []
        if not isinstance(ast, DaxSyntaxError):
            for n in ast_walk(ast):
                c = self._col(n, m.get("table") or "") if n[0] in ("col", "ref") else None
                ch = self.column_home(*c) if c else None
                if ch and ch not in col_homes:
                    col_homes.append(ch)
        h = self._decide(canon, ms, dep_homes, col_homes)
        h.reads, h.blocked_by = self._passed(dep_homes, col_homes)
        need = self.mv_rows(ast, m.get("table") or "", stack, collapse, ignore) if h.reads else None
        if need and h.home != TODO:              # its own logic needs rows the MV does not keep
            h.home, h.rule = "mv", "mv_rows"
            h.incorta_function = _L.pattern("mv_rows")["implementations"][0]["incorta"]
            h.reason = T("mv_rows", "reason", ref=_ref(need["ref"]), mv=need["mv"], columns=need["columns"])
        usage = self.usage.get(canon, ())
        h.prereqs = self.relationship_prereqs(ast, m.get("table") or "")[0] + \
            self.bridge_prereqs(ast, m.get("table") or "", usage) + self.m2m_prereqs(ast, m.get("table") or "", usage)
        for p in h.prereqs:
            if p["type"] not in ("key_flag", "bridge_mv"):   # exact; a key flag's tab adds a check if it scopes it
                h.checks.append(T("schema_join", "measure", text=p["text"], type=p["type"], reason=p["reason"]))
        h.prereqs += [{"type": "mv_read", "function": "", "tables": [r["mv"]], "columns": [], "text": "",
                       "measure_read": r["ref"],
                       "reason": T("mv_read", "reason_column" if r["column"] else "reason", ref=_ref(r["ref"]),
                                   mv=r["mv"])} for r in h.reads]
        h.needs_check = bool(h.checks)
        self._homes[key] = h
        return h

    def kept(self, name: str) -> frozenset:
        """The columns <name>_MV keeps: the grouping and filter columns of every visual that uses the measure (or a
        measure on it)."""
        return frozenset(c for u in self.usage.get(self.idx.measure(name) or name, ()) for c in u["grouping"] | u["filters"])

    def _passed(self, dep_homes: list[Home], col_homes: list[Home]) -> tuple[list, list]:
        """(reads, blocked_by) from what the measure uses: an mv dependency is read from its MV (not what that MV
        reads in turn), a todo one blocks it; otherwise their own reads and blocks pass up."""
        reads, blocked = [], []

        def add(r):
            if not any(x["ref"] == r["ref"] for x in reads):
                reads.append(r)
        for d in dep_homes:
            if d.home == TODO:
                blocked.append(d.name)
            else:
                blocked += d.blocked_by
            if d.home == "mv":
                add({"ref": d.name, "mv": measure_mv(d.name), "columns": self.kept(d.name), "column": False})
            elif d.home != TODO:
                for r in d.reads:
                    add(r)
        for c in col_homes:
            if c.home == TODO:
                blocked.append(c.name)
            elif c.home == "mv":
                add({"ref": c.name, "mv": measure_mv(c.name), "columns": None, "column": True})
        return reads, list(dict.fromkeys(blocked))

    def _reads_of(self, ref: str, stack, collapse, ignore) -> list[dict]:
        canon = self.idx.measure(ref)
        if not canon or canon in stack:
            return []
        h = self.measure_home(canon, stack, collapse, ignore)
        if h.home == "mv":
            return [{"ref": canon, "mv": measure_mv(canon), "columns": self.kept(canon), "column": False}]
        return [] if h.home == TODO else list(h.reads)

    def mv_rows(self, ast, home: str, stack=frozenset(), collapse=frozenset(), ignore=frozenset()) -> dict | None:
        """The first read an own context change cannot get from the MV: [Y] (or a measure that reads Y's MV) inside
        CALCULATE / CALCULATETABLE filters, an iterator, FILTER or a to-date function over a column <Y>_MV does not
        keep (a whole table: its rows). Filter removal needs no extra rows. None when every read is a plain one."""
        if isinstance(ast, DaxSyntaxError):
            return None
        created = set(_vars(ast))
        ctx_fns = {"CALCULATE", "CALCULATETABLE", "FILTER"} | set(ITER_FNS) | set(TODATE_FNS)

        def cols_of(x, skip_removal: bool) -> set:
            out = set()
            if not isinstance(x, tuple) or not x:
                return out
            if x[0] == "func" and skip_removal and x[1] in REMOVAL_FNS:
                return out
            c = self._col(x, home) if x[0] == "col" else None
            if c:
                return {tuple(c)}
            t = self._table(x)
            if t:
                return {(t, "*")}
            for ch in x[1:]:
                for y in (ch if isinstance(ch, list) else [ch]):
                    out |= cols_of(y, skip_removal) if isinstance(y, tuple) else set()
            return out

        for n in ast_walk(ast):
            if n[0] != "func" or n[1] not in ctx_fns or not n[2]:
                continue
            for i, a in enumerate(n[2]):
                reads = [r for x in ast_walk(a) if self._measure_ref(x, created)
                         for r in self._reads_of(x[1], stack, collapse, ignore) if not r["column"]]
                if not reads:
                    continue
                calc = n[1] in ("CALCULATE", "CALCULATETABLE")
                need = set()
                for j, b in enumerate(n[2]):
                    if j != i:
                        need |= cols_of(b, skip_removal=calc)
                for r in reads:
                    missing = sorted(c for c in need if c not in r["columns"])
                    if missing:
                        return {"ref": r["ref"], "mv": r["mv"],
                                "columns": ", ".join(T("mv_rows", "all_rows", table=t) if c == "*" else f"{t}[{c}]"
                                                     for t, c in missing)}
        return None

    def _decide(self, name: str, ms: list[Match], dep_homes: list[Home], col_homes: list[Home]) -> Home:
        own_match = None
        for mt in ms:                            # the latest home wins; the first rule in table order on a tie
            if own_match is None or rank_of(self._effective(mt.rule)) > rank_of(self._effective(own_match.rule)):
                own_match = mt
        if own_match is not None:
            own_rule, own_home = own_match.rule, self._effective(own_match.rule)
        elif name.endswith("]"):                 # a calculated column always matches calc_row or calc_agg
            own_rule = RULE_BY_ID["calc_column_row"]
            own_home = own_rule.home
        else:
            own_rule, own_home = DEFAULT_RULE, DEFAULT_RULE.home
        checks = [m.check for m in ms if m.check]
        reason = own_rule.reason
        if own_rule.home != own_home:            # a result set without result sets: an MV
            reason += T("inherits", "result_sets_off")
        if own_match is not None and own_match.detail:
            reason = f"{reason} ({own_match.detail})"
        h = Home(name, own_home, own_rule.id, own_rule.incorta_function, reason, bool(checks), checks, ms,
                 own_home=own_home)
        for inp in dep_homes + col_homes:
            if inp.home in ("mv", TODO):          # read from its MV / wait for its decision (measure_home)
                continue
            if rank_of(inp.home) > rank_of(h.home):
                h.home, h.rule, h.inherited_from = inp.home, "inherits", inp.name
                h.incorta_function = T("inherits", "function", ref=_ref(inp.name))
                h.reason = T("inherits", "reason", ref=_ref(inp.name), home=inp.home)
        return h

    def _effective(self, r: Rule) -> str:
        if r.home == "result_set" and not self.settings.result_sets:
            return "mv"
        return r.home


def _ref(name: str) -> str:
    return name if name.endswith("]") else f"[{name}]"


def _snake(name: str) -> str:
    import re
    return re.sub(r"[^a-z0-9]+", "_", str(name).lower()).strip("_") or "t"


def _vars(ast) -> dict:
    """VAR name (lower case) -> its expression, the first definition of a name winning."""
    out: dict = {}
    for n in ast_walk(ast):
        if n[0] == "var":
            for v, e in n[1]:
                out.setdefault(str(v).lower(), e)
    return out


def _resolve(x, variables: dict):
    """A VAR name -> the expression it holds (followed through VARs that name other VARs)."""
    depth = 0
    while isinstance(x, tuple) and x and x[0] == "name" and str(x[1]).lower() in variables and depth < 10:
        x, depth = variables[str(x[1]).lower()], depth + 1
    return x


def _walk_up(node, up=()):
    """Every node with its ancestors (nearest last), depth first, in the order of dax_parser.walk."""
    if not isinstance(node, tuple) or not node:
        return
    yield node, up
    up = up + (node,)
    if node[0] == "var":
        for _, e in node[1]:
            yield from _walk_up(e, up)
        yield from _walk_up(node[2], up)
        return
    for child in node[1:]:
        if isinstance(child, tuple):
            yield from _walk_up(child, up)
        elif isinstance(child, list):
            for c in child:
                yield from _walk_up(c, up)


def _is_literal(n) -> bool:
    return isinstance(n, tuple) and n and n[0] in ("num", "str", "bool")


def _text(n, depth: int = 0) -> str:
    """Short DAX text of an AST node (nested calls abbreviated)."""
    if not isinstance(n, tuple) or not n:
        return "?"
    k = n[0]
    if k == "col":
        return f"{n[1]}[{n[2]}]"
    if k == "datepart":
        return f"{n[1][1]}[{n[1][2]}].[{n[2]}]"
    if k in ("table", "name"):
        return str(n[1])
    if k == "ref":
        return f"[{n[1]}]"
    if k == "str":
        return f'"{n[1]}"'
    if k in ("num", "bool"):
        return str(n[1])
    if k == "func":
        if depth >= 2:
            return f"{n[1]}(...)"
        return f"{n[1]}(" + ", ".join(_text(a, depth + 1) for a in n[2]) + ")"
    return "..."


def removed_filters(removal: dict, grouping: list, filter_cols: list, graph) -> list:
    """The slicer / filter columns (ordered (table, col)) a removal clears that the visual does not group by: Power
    BI ignores those filters for the measure, Incorta's groupBy() does not (ALLSELECTED keeps them: none)."""
    from .ir import Col
    if removal.get("unresolved") or removal["function"] == "ALLSELECTED":
        return []
    removes = graph.removal(removal["tables"], [Col(*c) for c in removal["columns"]], [Col(*c) for c in removal["keep"]])
    return [f for f in filter_cols if removes(*f) and f not in grouping]


def kept_grouping(removal: dict, grouping: list, graph) -> list:
    """The visual's grouping columns the removal keeps: the groupBy() of sum(x, groupBy(...))."""
    from .ir import Col
    removes = graph.removal(removal["tables"], [Col(*c) for c in removal["columns"]], [Col(*c) for c in removal["keep"]])
    return [g for g in grouping if not removes(*g)]


def level_based_check(removal: dict, grouping: list, filter_cols: list, graph) -> str:
    """"" when sum(x, groupBy(kept)) reproduces the removal for a visual grouped by `grouping` (ordered (table, col)):
    the kept grouping columns must be the leading ones, in order. A cleared slicer / filter column is not a check
    here: it makes the measure ignore_filter (a result set) in that visual (removed_filters). Otherwise the reason."""
    from .ir import Col
    if removal.get("unresolved"):
        return T("filter_removal", "unresolved", text=removal["text"], unresolved=", ".join(removal["unresolved"]))
    removes = graph.removal(removal["tables"], [Col(*c) for c in removal["columns"]], [Col(*c) for c in removal["keep"]])
    cleared = [g for g in grouping if removes(*g)]
    kept = [g for g in grouping if not removes(*g)]
    why = []
    if cleared and kept and grouping[:len(kept)] != kept:
        why.append(T("filter_removal", "leading_columns", text=removal["text"],
                     kept=", ".join(f"{t}[{c}]" for t, c in kept),
                     grouping=", ".join(f"{t}[{c}]" for t, c in grouping)))
    return "; ".join(why)
