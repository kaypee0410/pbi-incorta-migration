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

RULES is the rule table (data). A rule matches a DAX function set (("fn", {...})) or a named shape detector
(("shape", name), see SHAPES). A measure's home is the latest home among its own matching rules, the measures it
references and the calculated columns it reads. docs/INCORTA_CAPABILITIES.md explains the table and its sources.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field

from .dax_parser import DaxSyntaxError, parse_dax, walk as ast_walk
from .dax_translate import AGG, ITER, SIMPLE_SCALAR, ModelIndex

log = logging.getLogger(__name__)

HOME_ORDER = ("schema_formula", "insight_formula", "lookup", "level_based", "rank", "time_series", "result_set", "mv")
DIRECT_HOMES = {"schema_formula", "insight_formula", "lookup", "level_based", "rank", "time_series"}
TODO = "todo"


# ------------------------------------------------------------------------------------------ settings
@dataclass(frozen=True)
class IncortaSettings:
    result_sets: bool = True          # INCORTA_RESULT_SETS=on: insights over result sets exist (Incorta 2024.1+)
    multi_fact: str = "stitch"        # INCORTA_MULTI_FACT=stitch | mv
    reuse_min: int = 3                # TAB_MV_REUSE_MIN: visuals sharing one result-set measure -> tab MV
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
        return cls(result_sets=rs == "on", multi_fact=mf, reuse_min=reuse, warnings=tuple(warn))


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


def _fn(*names) -> tuple:
    return ("fn", frozenset(names))


SHIFT_FNS = ("DATEADD", "SAMEPERIODLASTYEAR", "PARALLELPERIOD", "PREVIOUSDAY", "PREVIOUSMONTH", "PREVIOUSQUARTER",
             "PREVIOUSYEAR", "NEXTDAY", "NEXTMONTH", "NEXTQUARTER", "NEXTYEAR")
TODATE_FNS = ("TOTALYTD", "TOTALQTD", "TOTALMTD", "DATESYTD", "DATESQTD", "DATESMTD")
WINDOW_FNS = ("DATESINPERIOD", "DATESBETWEEN")
OTHER_TI_FNS = ("STARTOFMONTH", "STARTOFQUARTER", "STARTOFYEAR", "ENDOFMONTH", "ENDOFQUARTER", "ENDOFYEAR",
                "FIRSTDATE", "LASTDATE", "OPENINGBALANCEMONTH", "OPENINGBALANCEQUARTER", "OPENINGBALANCEYEAR",
                "CLOSINGBALANCEMONTH", "CLOSINGBALANCEQUARTER", "CLOSINGBALANCEYEAR")
REMOVAL_FNS = ("ALL", "ALLEXCEPT", "ALLSELECTED", "ALLNOBLANKROW", "REMOVEFILTERS", "ALLCROSSFILTERED")
SELECTOR_FNS = ("SELECTEDVALUE", "ISFILTERED", "ISCROSSFILTERED", "HASONEVALUE", "HASONEFILTER", "ISINSCOPE")
TABLE_BUILD_FNS = ("UNION", "NATURALINNERJOIN", "NATURALLEFTOUTERJOIN", "CROSSJOIN", "GENERATESERIES", "GENERATE",
                   "GENERATEALL", "DATATABLE", "EXCEPT", "INTERSECT")
DISTINCT_FNS = ("DISTINCTCOUNT", "DISTINCTCOUNTNOBLANK", "APPROXIMATEDISTINCTCOUNT")
TABLE_VALUED_FNS = ("VALUES", "DISTINCT", "FILTERS", "ALLSELECTED", "ALL", "SUMMARIZE", "CALCULATETABLE")
PATH_FNS = ("PATH", "PATHCONTAINS", "PATHITEM", "PATHITEMREVERSE", "PATHLENGTH")

RULES: tuple[Rule, ...] = (
    # schema_formula / calculated columns
    Rule("calc_column_row", "Calculated column, row level (arithmetic, IF, text, dates, RELATED over one join)",
         "schema_formula", "physical schema formula column",
         "row-level logic; a physical schema formula column may not aggregate", False, ("shape", "calc_row")),
    Rule("calc_column_agg", "Calculated column that aggregates (CALCULATE, SUM, COUNTROWS, RELATEDTABLE, EARLIER ...)",
         "mv", "MV column", "Incorta does not allow aggregation functions in a physical schema formula column",
         False, ("shape", "calc_agg")),
    # insight_formula
    Rule("aggregate", "SUM / COUNT / COUNTA / COUNTROWS / AVERAGE / MIN / MAX / MEDIAN and X-iterators over a table",
         "insight_formula", "sum() / count() / average() / min() / max() / median()",
         "a plain aggregate in the insight's measure tray", False,
         _fn(*AGG, *ITER, "COUNTROWS", "COUNTBLANK")),
    Rule("distinct_count", "DISTINCTCOUNT, COUNTROWS(VALUES(col)), COUNTROWS(DISTINCT(col))", "insight_formula",
         "distinct(col)", "Incorta's distinct() counts distinct values", False, ("shape", "distinct_count")),
    Rule("ratio_logic", "DIVIDE, IF, SWITCH and arithmetic on measures", "insight_formula",
         "formula in the measure tray (x / y, if(), case())", "scalar logic over aggregates", False,
         _fn("DIVIDE", "IF", "SWITCH", "IFERROR", "AND", "OR", "NOT", "BLANK", "ISBLANK", "COALESCE")),
    Rule("simple_filter", "CALCULATE with column filters (=, <>, IN, FILTER on one table)", "insight_formula",
         "a conditional inside the aggregate, or an insight filter",
         "a filter on columns is a condition on the rows aggregated", False,
         _fn("CALCULATE", "CALCULATETABLE", "FILTER", "KEEPFILTERS", "VALUES", "DISTINCT", "RELATED")),
    Rule("scope_flag", "TREATAS(key set of X filtered by c1..cn, Y[key]) with Y filtered by the same columns",
         "insight_formula", "sum(if(in_<x>_scope = 1, col, 0))",
         "a row-level semi-join: a flag column on Y's source MV replaces the TREATAS", False, ("shape", "scope_flag")),
    # level_based
    Rule("filter_removal", "ALL / ALLEXCEPT / REMOVEFILTERS / ALLSELECTED (totals, share of total)", "level_based",
         "sum(x, groupBy(...))",
         "a total at a coarser grain; groupBy columns must be the insight's leading grouping columns, in order",
         False, _fn(*REMOVAL_FNS)),
    # rank
    Rule("rank", "RANKX", "rank", "rank(groupBy, orderBy) / denseRank(groupBy, orderBy)",
         "Incorta's ranking functions rank grouped values", False, _fn("RANKX")),
    # time_series
    Rule("time_shift", "DATEADD / SAMEPERIODLASTYEAR / PARALLELPERIOD / PREVIOUSMONTH / QUARTER / YEAR",
         "time_series", "ago(date, n, datePart)", "a value a period back", False, _fn(*SHIFT_FNS)),
    Rule("period_to_date", "TOTALYTD / TOTALQTD / TOTALMTD / DATESYTD / DATESQTD / DATESMTD", "time_series",
         "toDate(date, datePart)", "a period-to-date value", False, _fn(*TODATE_FNS)),
    Rule("moving_window", "DATESINPERIOD / DATESBETWEEN (moving windows)", "time_series", "ago() / toDate()",
         "a moving window has no direct Incorta function: check it can be written with ago()/toDate()", True,
         _fn(*WINDOW_FNS)),
    Rule("other_time", "STARTOF* / ENDOF* / FIRSTDATE / LASTDATE / OPENINGBALANCE* / CLOSINGBALANCE*", "time_series",
         "ago() / toDate() or a date filter", "no direct Incorta function: check the date logic", True,
         _fn(*OTHER_TI_FNS)),
    # lookup
    Rule("lookupvalue", "LOOKUPVALUE", "lookup", "lookup(result, key, value)", "a value by key from another table",
         False, _fn("LOOKUPVALUE")),
    Rule("related_far", "RELATED to a table with no direct join", "lookup", "lookup(result, key, value)",
         "no direct join from the table to the related one", False, ("shape", "related_far")),
    Rule("path", "PATH / PATHCONTAINS (parent-child hierarchy)", "lookup", "descendantOf(field, value[, depth])",
         "a parent-child test", True, _fn(*PATH_FNS)),
    # result_set
    Rule("per_entity", "SUMX / AVERAGEX / MAXX ... over VALUES / SUMMARIZE of a column with a measure inside",
         "result_set", "insight over a result set", "a measure evaluated per entity, then aggregated again", False,
         ("shape", "per_entity")),
    Rule("topn", "TOPN", "result_set", "insight over a result set (Top N)", "Top N needs a two-step query", False,
         _fn("TOPN")),
    Rule("running_total", "CALCULATE with FILTER(ALL(date), date <= MAX(date))", "result_set",
         "insight over a result set (running total)", "a running total needs a two-step query", False,
         ("shape", "running_total")),
    Rule("relatedtable", "RELATEDTABLE in a measure", "result_set", "insight over a result set",
         "an aggregate per row of another table", True, _fn("RELATEDTABLE")),
    # result_set in a tab context (after the others: a TOPN / per-entity rule keeps its own design): the removal clears a slicer / filter of the tab (tabs.TabAnalyzer)
    Rule("ignore_filter", "ALL / ALLEXCEPT / REMOVEFILTERS on columns a slicer or filter of the tab sets",
         "result_set", "result set without those dashboard filters; sum(x, groupBy(...)) in the insight over it",
         "Incorta has no per-measure 'ignore dashboard filter': the result set leaves the filter out and the insight "
         "over it applies it", False, ("context", "ignore_filter")),
    # mv
    Rule("many_to_many", "A many-to-many relationship on the aggregated table", "mv", "MV",
         "a many-to-many relationship has no Incorta join: resolve it in an MV", False, ("shape", "many_to_many")),
    Rule("calculated_table", "Aggregates a DAX calculated table", "mv", "MV",
         "a DAX calculated table is rebuilt as an MV", False, ("shape", "calculated_table")),
    Rule("table_build", "UNION / NATURALINNERJOIN / CROSSJOIN / GENERATESERIES / DATATABLE", "mv", "MV",
         "builds a table inside the measure", False, _fn(*TABLE_BUILD_FNS)),
    Rule("snapshot", "As-of / snapshot logic: FILTER on start <= date <= end", "mv", "MV",
         "an as-of join on effective dates", False, ("shape", "snapshot")),
    # todo
    Rule("selector", "SELECTEDVALUE / ISFILTERED / HASONEVALUE / ISINSCOPE", TODO, "presentation variable (check)",
         "reads the user's selection: decide a presentation variable or a filter", True, _fn(*SELECTOR_FNS)),
    Rule("parameter_table", "Field parameter or what-if parameter table", TODO, "presentation variable (check)",
         "a field / what-if parameter has no direct Incorta equivalent", True, ("shape", "parameter_table")),
    Rule("relationship_unmapped", "CROSSFILTER(..., None / OneWay), or TREATAS / USERELATIONSHIP whose columns or "
         "relationship cannot be found", TODO, "(decide)", "a filter-path change with no schema prerequisite", True,
         ("shape", "relationship_unmapped")),
    Rule("unclassified", "A DAX function this table does not know, or DAX that does not parse", TODO, "(decide)",
         "not in the rule table", True, ("shape", "unclassified")),
)
RULE_BY_ID = {r.id: r for r in RULES}
DEFAULT_RULE = Rule("arithmetic", "Arithmetic on measures and literals", "insight_formula", "formula in the measure tray",
                    "scalar logic over aggregates", False, ("default",))
# relationship functions -> schema prerequisite (type, what to build). The measure keeps the home of what they wrap.
PREREQ_FNS = {
    "TREATAS": ("schema_join", "add a join between {source} and {target} in the schema (a virtual relationship in "
                               "Power BI)"),
    "CROSSFILTER": ("base_table", "set {many} as the base table of the insight so the filter on {many} reaches {one} "
                                  "(CROSSFILTER ... Both)"),
    "USERELATIONSHIP": ("alias_table", "add an alias of {one} joined on {many_col} = {one_col} (the inactive "
                                      "relationship) and use the alias in this measure"),
}
KNOWN_FNS = ({f for r in RULES if r.match[0] == "fn" for f in r.match[1]} | set(SIMPLE_SCALAR) | set(PREREQ_FNS)
             | set(DISTINCT_FNS)
             | {"ROUND", "ROUNDUP", "ROUNDDOWN", "MOD", "POWER", "TRUE", "FALSE", "FORMAT", "CONCATENATE", "LEFT",
                "RIGHT", "MID", "CONTAINSSTRING", "SEARCH", "FIND", "SUBSTITUTE", "DATE", "TODAY", "NOW", "DATEDIFF",
                "INT", "TRUNC", "CEILING", "FLOOR", "MAXA", "MINA", "SUMMARIZE", "SUMMARIZECOLUMNS", "ADDCOLUMNS",
                "SELECTCOLUMNS", "GROUPBY", "EARLIER", "EARLIEST", "CONCATENATEX", "ISNUMBER", "ISTEXT", "ISERROR",
                "CONTAINS", "IN", "HOUR", "MINUTE", "SECOND", "TIME", "VALUE", "UPPER", "LOWER", "LEN", "TRIM",
                "REPT", "UNICHAR", "EOMONTH", "EDATE", "WEEKDAY", "WEEKNUM", "CALENDAR", "CALENDARAUTO", "SIGN"})
ENTITY_TABLE_FNS = {"VALUES", "DISTINCT", "SUMMARIZE", "SUMMARIZECOLUMNS", "GROUPBY", "ADDCOLUMNS", "SELECTCOLUMNS",
                    "TOPN", "CROSSJOIN", "GENERATE"} | set(TODATE_FNS) | set(WINDOW_FNS)
COMPUTED_TABLE_FNS = {"SUMMARIZE", "SUMMARIZECOLUMNS", "GROUPBY", "ADDCOLUMNS"}
CALC_AGG_FNS = set(AGG) | set(ITER) | {"COUNTROWS", "DISTINCTCOUNT", "DISTINCTCOUNTNOBLANK", "CALCULATE",
                                        "CALCULATETABLE", "RELATEDTABLE", "FILTER", "RANKX", "COUNTBLANK", "TOPN"}
SIMPLE_PQ = {"Table.SelectRows"}             # besides mquery.SIMPLE_STEPS: a row filter is a load filter in Incorta
INEQ = {"<", "<=", ">", ">="}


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

    def as_dict(self) -> dict:
        return {"home": self.home, "incorta_function": self.incorta_function, "rule": self.rule,
                "reason": self.reason, "needs_check": self.needs_check, "checks": list(self.checks),
                "inherited_from": self.inherited_from, "own_home": self.own_home,
                "rules_matched": [m.rule.id for m in self.matches], "prereqs": [dict(p) for p in self.prereqs]}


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
            k in str(t.get("calc_dax") or "").upper() for k in ("NAMEOF", "GENERATESERIES"))}
        self.calc_tables = {n for n, t in tables.items() if t.get("calculated")} - self.param_tables
        self._homes: dict[str, Home] = {}
        self._col_homes: dict[tuple, Home] = {}
        self._ast: dict[str, object] = {}
        self._scope: dict[int, tuple] = {}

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
            if n[0] == "func" and n[2] and n[1] in set(AGG) | set(ITER) | {"COUNTROWS", "DISTINCTCOUNT",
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
            if n[0] != "func" or n[1] not in set(ITER) | {"COUNTROWS"} or not n[2]:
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
            if computed or var_table or (per_row and (entity or n[1] in ITER)):
                scope = next((f for f in flags if f["iter_node"] is n), None)
                if scope and n[1] == "SUMX":
                    continue
                if scope:
                    keys = self._table_keys(first, home, _vars(ast))
                    what = (f"{n[1]} over the {scope['x']} scope combos: a result set grouped by "
                            f"{', '.join(f'{t}[{c}]' for t, c in keys) if keys else 'the scope columns'}")
                else:
                    what = f"{n[1]} over {_text(first)}" + (" with a measure per row" if per_row else "")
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
            it = next((a for a in reversed(up) if a[0] == "func" and a[1] in ITER), None)
            flag = f"in_{_snake(x)}_scope"
            cond = " and ".join(f"{x}[{xc[1]}] = {y}[{yc[1]}]" for xc, yc in [[x_key, y_key]] + pairs)
            out.append({
                "x": x, "y": y, "flag": flag, "key": [list(x_key), list(y_key)], "pairs": pairs,
                "iterator": it[1] if it else "", "iter_node": it, "whole_context": bool(whole),
                "context_columns": ctx_cols, "text": _text(n),
                "consumed": {_text(n)} | {_text(f) for f in x_filters if f[0] == "func"},
                "reason": f"add column {flag} to {y}'s source MV: 1 when a {x} row exists with {cond}, else 0 "
                          f"(EXISTS); it replaces the TREATAS over the {x} key set",
                "detail": f"TREATAS over the {x}[{x_key[1]}] set scoped by "
                          f"{', '.join(f'{yc[0]}[{yc[1]}]' for _xc, yc in pairs)} -> {y}[{flag}]"
                          + (f", {it[1]} over the scope combos" if it else "")})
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
        return (f"the key set is built from the whole filter context, not per combination: matches Power BI only "
                f"when a cell is one value of each of {', '.join(cols)}") if whole else ""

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
        return ", ".join(dict.fromkeys(f"{_text(n)} -> distinct({c[0]}[{c[1]}])" if c else _text(n)
                                       for n, c in self._distinct_counts(ast, ctx["home"])))

    def shape_running_total(self, ast, ctx) -> str:
        for f in self._filters(ast):
            if f["removal"] and len(f["ineq_cols"]) == 1:
                return f"FILTER({_text(f['table'])}, ...) compares {f['ineq_cols'][0]} with a moving bound"
        return ""

    def shape_snapshot(self, ast, ctx) -> str:
        for f in self._filters(ast):
            by_table = {}
            for c in f["ineq_cols"]:
                by_table.setdefault(c.split("[")[0], set()).add(c)
            hit = next((cs for cs in by_table.values() if len(cs) >= 2), None)
            if hit:
                return "FILTER on " + " and ".join(sorted(hit)) + " against one value (as-of)"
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
                    for side, other in ((x[2], x[3]), (x[3], x[2])):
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
                    return f"RELATED({c[0]}[{c[1]}]) from {', '.join(bases)}: no direct join"
        return ""

    def shape_many_to_many(self, ast, ctx) -> str:
        for r in self.graph.many_to_many:
            ends = {r.get("from_table"), r.get("to_table")}
            hit = ends & set(ctx.get("scanned") or [])
            if hit:
                return f"many-to-many {r.get('from_table')} - {r.get('to_table')}"
        return ""

    def shape_calculated_table(self, ast, ctx) -> str:
        hit = [t for t in ctx.get("scanned") or [] if t in self.calc_tables]
        return f"aggregates calculated table {', '.join(hit)}" if hit else ""

    def source_mv(self, table: str) -> str:
        """"" unless `table` is built with Power Query steps beyond select / rename / filter: then those steps (the
        table becomes its own MV in the Incorta source map, to build before the insights)."""
        m = (self.sources.get(table) or {}).get("m") or {}
        steps = [s for s in m.get("untranslated_steps") or [] if not any(s.endswith(f"({x})") for x in SIMPLE_PQ)]
        return f"Power Query steps {', '.join(steps[:4])}{' ...' if len(steps) > 4 else ''}" if steps else ""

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
                    unmapped.append(f"{_text(n)}: source and target columns do not pair up")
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
                    unmapped.append(f"{_text(n)}: no relationship joins these columns")
                    continue
                if fn == "CROSSFILTER" and direction != "BOTH":
                    unmapped.append(f"{_text(n)}: direction {direction or '?'} has no schema equivalent")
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
        flag = f"in_{_snake(x)}_keys"
        return self._reads_calc({
            "type": "key_flag", "function": "TREATAS", "tables": sorted({x, y}), "columns": [list(xk), list(yk)],
            "pairs": [[list(xk), list(yk)]], "column": f"{y}[{flag}]", "x": x, "y": y, "key_only": True,
            "reason": f"add column {flag} to {y}'s source MV: 1 when {y}[{yk[1]}] is among the {x}[{xk[1]}] values, "
                      f"else 0 (EXISTS); it replaces the TREATAS, never a join", "text": text})

    def _reads_calc(self, p: dict) -> dict:
        """A flag over a DAX calculated table reads that table's MV, which must run before Y's source MV."""
        if p["x"] in self.calc_tables | self.param_tables:
            p["run_order"] = [f"{p['x']} MV (DAX calculated table)", f"{p['y']} source MV"]
            p["calc_note"] = f"; the flag reads the {p['x']} MV, so it runs before {p['y']}'s"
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
            return f"{', '.join(fns)} in a calculated column" if fns else ""
        return "; ".join(self.relationship_prereqs(ast, ctx["home"])[1])

    def shape_parameter_table(self, ast, ctx) -> str:
        for n in ast_walk(ast):
            c = self._col(n, ctx["home"]) if n[0] in ("col",) else None
            t = c[0] if c else self._table(n)
            if t and t in self.param_tables:
                return f"uses parameter table {t}"
        return ""

    def shape_unclassified(self, ast, ctx) -> str:
        if isinstance(ast, DaxSyntaxError):
            return f"DAX does not parse: {ast}"
        unknown = sorted({n[1] for n in ast_walk(ast) if n[0] == "func" and n[1] not in KNOWN_FNS})
        return f"function(s) not in the rule table: {', '.join(unknown)}" if unknown else ""

    def shape_calc_agg(self, ast, ctx) -> str:
        fns = sorted({n[1] for n in ast_walk(ast) if n[0] == "func" and n[1] in CALC_AGG_FNS})
        refs = [n[1] for n in ast_walk(ast) if n[0] == "ref" and self.idx.measure(n[1])
                and not self.idx.column(ctx["home"], n[1])]
        if fns or refs:
            return "aggregates: " + ", ".join(fns + [f"[{r}]" for r in refs])
        return ""

    def shape_calc_row(self, ast, ctx) -> str:
        return "" if self.shape_calc_agg(ast, ctx) else "row-level expression"

    SHAPES = {"distinct_count": shape_distinct_count, "scope_flag": shape_scope_flag, "per_entity": shape_per_entity, "running_total": shape_running_total, "snapshot": shape_snapshot,
              "related_far": shape_related_far, "many_to_many": shape_many_to_many,
              "calculated_table": shape_calculated_table, "relationship_unmapped": shape_relationship_unmapped,
              "parameter_table": shape_parameter_table, "unclassified": shape_unclassified,
              "calc_agg": shape_calc_agg, "calc_row": shape_calc_row}
    MEASURE_SHAPES = {"distinct_count", "scope_flag", "per_entity", "running_total", "snapshot", "related_far", "many_to_many", "calculated_table",
                      "relationship_unmapped", "parameter_table", "unclassified"}
    COLUMN_SHAPES = {"calc_agg", "calc_row", "related_far", "parameter_table", "relationship_unmapped",
                     "unclassified"}
    COLUMN_FN_RULES = {"lookupvalue", "path", "selector", "table_build"}

    # ---- matching ------------------------------------------------------------------------------------
    def matches(self, ast, home_table: str, column: bool = False) -> list[Match]:
        if isinstance(ast, DaxSyntaxError):
            return [Match(RULE_BY_ID["unclassified"], f"DAX does not parse: {ast}")]
        fns = {n[1] for n in ast_walk(ast) if n[0] == "func"}
        ctx = {"home": home_table, "column": column,
               "scanned": self.scanned_tables(ast, home_table) or ([home_table] if column else [])}
        out = []
        for r in RULES:
            if r.match[0] == "context":         # decided by the tab (ignore_filter), not by the DAX
                continue
            if column and not (r.match[0] == "shape" and r.match[1] in self.COLUMN_SHAPES or r.id in self.COLUMN_FN_RULES):
                continue
            if not column and r.match[0] == "shape" and r.match[1] not in self.MEASURE_SHAPES:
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
                    out.append(Match(r, detail, check=check))
        if not column:
            ids = {m.rule.id for m in out}
            agg = next((m for m in out if m.rule.id == "aggregate"), None)
            if agg and "distinct_count" in ids and agg.detail == "COUNTROWS" and \
                    sum(1 for x in ast_walk(ast) if x[0] == "func" and x[1] == "COUNTROWS") == \
                    sum(1 for x, _ in self._distinct_counts(ast, home_table) if x[1] == "COUNTROWS"):
                out.remove(agg)                   # COUNTROWS(VALUES(col)) is distinct(col), not a row count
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
                why.append(f"{n[1]} has a year-end argument (fiscal year)")
            for a in n[2]:
                c = self._col(a, home_table)
                if c and self.graph.is_dimension(c[0]):
                    why.append(f"{n[1]} uses calendar table {c[0]}: check its join to the fact and any fiscal periods")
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
            h = Home(canon, TODO, "unclassified", "(decide)", "measure not in the model", True, ["not in the model"])
            self._homes[canon] = h
            return h
        if canon in stack:                       # a cycle: decided by its own DAX only
            return Home(canon, "insight_formula", "cycle", "", "dependency cycle", True, ["dependency cycle"])
        stack = stack | {canon}
        ast = self.ast(canon, m.get("dax") or "")
        ms = self.matches(ast, m.get("table") or "")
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
        h.prereqs = self.relationship_prereqs(ast, m.get("table") or "")[0]
        for p in h.prereqs:
            if p["type"] != "key_flag":           # a key flag is exact; its tab adds a check if it scopes it
                h.checks.append(f"{p['text']}: {p['type']} prerequisite ({p['reason']}); check the measure after it")
        h.needs_check = bool(h.checks)
        self._homes[key] = h
        return h

    def _decide(self, name: str, ms: list[Match], dep_homes: list[Home], col_homes: list[Home]) -> Home:
        own_match = None
        for mt in ms:                            # the latest home wins; the first rule in table order on a tie
            if own_match is None or rank_of(self._effective(mt.rule)) > rank_of(self._effective(own_match.rule)):
                own_match = mt
        if own_match is not None:
            own_rule, own_home = own_match.rule, self._effective(own_match.rule)
        elif name.endswith("]"):                 # a calculated column always matches calc_row or calc_agg
            own_rule, own_home = RULE_BY_ID["calc_column_row"], "schema_formula"
        else:
            own_rule, own_home = DEFAULT_RULE, DEFAULT_RULE.home
        checks = [m.check for m in ms if m.check]
        reason = own_rule.reason
        if own_rule.home == "result_set" and own_home == "mv":
            reason += " (INCORTA_RESULT_SETS=off: no result sets, so an MV)"
        if own_match is not None and own_match.detail:
            reason = f"{reason} ({own_match.detail})"
        h = Home(name, own_home, own_rule.id, own_rule.incorta_function, reason, bool(checks), checks, ms,
                 own_home=own_home)
        for inp in dep_homes + col_homes:
            if rank_of(inp.home) > rank_of(h.home):
                h.home, h.rule, h.inherited_from = inp.home, "inherits", inp.name
                h.incorta_function = f"(see {_ref(inp.name)})"
                h.reason = f"uses {_ref(inp.name)}, whose home is {inp.home}"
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
        return f"{removal['text']}: argument(s) not in the model ({', '.join(removal['unresolved'])})"
    removes = graph.removal(removal["tables"], [Col(*c) for c in removal["columns"]], [Col(*c) for c in removal["keep"]])
    cleared = [g for g in grouping if removes(*g)]
    kept = [g for g in grouping if not removes(*g)]
    why = []
    if cleared and kept and grouping[:len(kept)] != kept:
        why.append(f"{removal['text']} keeps {', '.join(f'{t}[{c}]' for t, c in kept)}, not the leading "
                   f"grouping columns of the visual ({', '.join(f'{t}[{c}]' for t, c in grouping)})")
    return "; ".join(why)
