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
detector (("shape", name)): the detectors are in the core (analyze/shapes.py, Shapes.match). A measure's home is the latest home among its own
matching rules, the measures it references and the calculated columns it reads. Every reason, check and detail text
comes from the library too. docs/PATTERN_LIBRARY.md says how to add a rule; docs/INCORTA_CAPABILITIES.md explains them.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field

from ...analyze.dax_parser import DaxSyntaxError, walk as ast_walk
from ...analyze.shapes import ITER_FNS, REMOVAL_FNS, TODATE_FNS, Shapes, _snake, _text, _vars
from ...library import T, lib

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
WINDOW_FNS = tuple(sorted(_L.group("window")))
OTHER_TI_FNS = tuple(sorted(_L.group("other_time")))
TABLE_BUILD_FNS = tuple(sorted(_L.group("table_build")))
PATH_FNS = tuple(sorted(_L.group("path")))

RULES: tuple[Rule, ...] = tuple(_rule(p) for p in _L.rule_patterns())
RULE_BY_ID = {r.id: r for r in RULES}
DEFAULT_RULE = _rule(_L.default_pattern())
SIMPLE_PQ = set(_L.param("source_mv", "simple_steps"))     # besides mquery.SIMPLE_STEPS: a load filter in Incorta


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
class HomeEngine(Shapes):
    """Homes for the measures and calculated columns of one model, from the shape matches of the core (Shapes).
    `graph` is the RelGraph, `sources` the analyze_sources() output (optional: without it the Power Query rule never
    fires)."""

    def __init__(self, model: dict, graph, deps: dict | None = None, sources: dict | None = None,
                 settings: IncortaSettings | None = None):
        super().__init__(model, graph, deps)
        self.sources = sources or {}
        self.settings = settings or IncortaSettings()
        self._homes: dict[str, Home] = {}
        self._col_homes: dict[tuple, Home] = {}
        # presentation variables the selector cases ii / iii need: (table, column) -> {name, kind, defaults, measures}
        self.pvs: dict[tuple, dict] = {}

    def scope_check(self, ast, home: str) -> str:
        whole = [f for f in self.scope_flags(ast, home) if f["whole_context"]]
        cols = list(dict.fromkeys(c for f in whole for c in f["context_columns"]))
        return T("scope_flag", "whole_context", columns=", ".join(cols)) if whole else ""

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

    def in_scope_check(self, ctx) -> str:
        calls = [c for c in ctx["_sel"]["calls"] if c["kind"] == "scope"]
        vis = sorted({u["visual"] for u in ctx.get("usage") or [] for c in calls if c["column"] in u["grouping"]})
        if not vis:
            return ""
        return T("selector_in_scope", "totals", columns=", ".join(dict.fromkeys(f"{t}[{c}]" for t, c in
                                                                                (x["column"] for x in calls))),
                 visuals=", ".join(vis))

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

    # ---- matching ------------------------------------------------------------------------------------
    def matches(self, ast, home_table: str, column: bool = False, usage=(), name: str = "") -> list[Match]:
        """The rule-table rules the DAX matches (analyze/shapes.py match: the patterns, no home), with their checks."""
        if isinstance(ast, DaxSyntaxError):
            return [Match(RULE_BY_ID["unclassified"], T("unclassified", "detail_parse", error=ast))]
        ctx = self.context(ast, home_table, column, usage, name)
        out = []
        for pm in self.match(ast, home_table, column, usage, name, ctx=ctx):
            r = RULE_BY_ID[pm.pattern_id]
            if r.match[0] == "fn":
                out.append(self._fn_match(r, pm.evidence, ast, home_table))
                continue
            check = r.reason if r.needs_check else ""
            if r.id == "scope_flag":
                check = self.scope_check(ast, home_table)
            elif r.id in ("selector_filter_pv", "selector_switch_pv"):
                check = self.pv_check(r.id, ctx)
            elif r.id == "selector_in_scope":
                check = self.in_scope_check(ctx)
            out.append(Match(r, pm.evidence, check=check))
        return out

    def _fn_match(self, r: Rule, evidence: str, ast, home_table: str) -> Match:
        """A function-set match: filter_removal's evidence is the call's text, any other's the functions it hit."""
        m = Match(r, evidence, check=r.reason if r.needs_check else "")
        if r.id == "filter_removal":
            m.removal = self._removal(next(x for x in ast_walk(ast) if x[0] == "func" and x[1] in r.match[1]),
                                      home_table)
        elif r.home == "time_series":
            m.check = self._time_check(r, ast, home_table, evidence.split(", ")) or m.check
        return m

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


def removed_filters(removal: dict, grouping: list, filter_cols: list, graph) -> list:
    """The slicer / filter columns (ordered (table, col)) a removal clears that the visual does not group by: Power
    BI ignores those filters for the measure, Incorta's groupBy() does not (ALLSELECTED keeps them: none)."""
    from ...analyze.ir import Col
    if removal.get("unresolved") or removal["function"] == "ALLSELECTED":
        return []
    removes = graph.removal(removal["tables"], [Col(*c) for c in removal["columns"]], [Col(*c) for c in removal["keep"]])
    return [f for f in filter_cols if removes(*f) and f not in grouping]


def kept_grouping(removal: dict, grouping: list, graph) -> list:
    """The visual's grouping columns the removal keeps: the groupBy() of sum(x, groupBy(...))."""
    from ...analyze.ir import Col
    removes = graph.removal(removal["tables"], [Col(*c) for c in removal["columns"]], [Col(*c) for c in removal["keep"]])
    return [g for g in grouping if not removes(*g)]


def level_based_check(removal: dict, grouping: list, filter_cols: list, graph) -> str:
    """"" when sum(x, groupBy(kept)) reproduces the removal for a visual grouped by `grouping` (ordered (table, col)):
    the kept grouping columns must be the leading ones, in order. A cleared slicer / filter column is not a check
    here: it makes the measure ignore_filter (a result set) in that visual (removed_filters). Otherwise the reason."""
    from ...analyze.ir import Col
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
