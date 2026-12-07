"""Build the reference SQL for one insight (visual) from its dimensions, measures, filters and sort.

Grain rule (this is what keeps the SQL faithful to Power BI):
  * every aggregate is computed on its own table (`Agg.table`), joined only to tables that table can
    reach through many-to-one relationships (the tables that can filter it in Power BI);
  * if all aggregates live on one table and that table reaches every dimension, a single GROUP BY
    query is enough;
  * otherwise each table gets its own grouped CTE and the CTEs are joined on the shared dimensions
    (e.g. sales from the fact, selling area from the store dimension), so nothing is double counted;
  * filters a table cannot reach are not applied to it, which is how one-way filtering behaves.
"""
from __future__ import annotations

import calendar
import re
from dataclasses import dataclass, field, fields, replace

import sqlglot
from sqlglot import exp

from ..library import T, lib
from .graph import RelGraph
from .ir import (IR_TYPES, Agg, BlankArith, Bin, CalendarCount, Case, Col, CorrAgg, Fn, Lit, Lookup, Null, Rank, Review,
                 SafeDiv, Scalar, TimeShift, Total, Un, ago_ready, aggs_in, and_, children, cols_in, context_values, ptd_ready, reviews_in,
                 row_cols, top_aggs, transform, walk, windowable_total)
from .sqlrender import (Renderer, column, fill_sql, literal, not_null, ptd_hooks, ptd_start_expr, shift_months, snake,
                        table_ref)

DEFAULT_VIEW_PREFIX = "vw_"
GRAIN_ORDER = ["Day", "Week", "Month", "Quarter", "Year"]          # finest first
PTD_ANCHOR = "ptd_anchor"                                          # a date group's latest date (period to date)


def _top_down(node, fn):
    """Rebuild an IR tree top-down: fn(node) returns its replacement (its children are not entered) or None (the node
    is rebuilt from its rebuilt children). For a context that flows down, as the months of the shifts around a node."""
    if isinstance(node, tuple):
        return tuple(_top_down(x, fn) for x in node)
    if not isinstance(node, IR_TYPES):
        return node
    out = fn(node)
    if out is not None:
        return out
    return type(node)(**{f.name: _top_down(getattr(node, f.name), fn) for f in fields(node)})


def _top_shifts(ir) -> list:
    """The outermost translated shifts (ago_ready) of an IR."""
    out = []

    def fn(x):
        if ago_ready(x):
            out.append(x)
            return x
        return None
    _top_down(ir, fn)
    return out


def _ptd_window(ir, anchor_on: tuple):
    """Each period to date of the IR as a window filter on its aggregates: date >= PTD_START(anchor) and date <=
    anchor, the anchor PTD_ANCHOR(date, the visual's filters on the date table) (sqlrender.ptd_hooks)."""
    def fn(n):
        if not ptd_ready(n):
            return n
        anchor = Fn("PTD_ANCHOR", (n.date,) + anchor_on)
        win = and_(Bin(">=", n.date, Fn("PTD_START", (anchor, Lit(n.part), Lit(n.year_end or "")))),
                   Bin("<=", n.date, anchor))
        return transform(n.expr, lambda x: replace(x, pred=and_(x.pred, win)) if isinstance(x, Agg) else x)
    return transform(ir, fn)


@dataclass
class Dim:
    table: str
    column: str
    display: str
    out: str = ""
    sort_by: str | None = None
    sort_out: str | None = None


@dataclass
class MeasureSpec:
    name: str
    out: str
    ir: object


@dataclass
class FilterSpec:
    table: str
    column: str
    ir: object
    text: str


@dataclass
class SortSpec:
    kind: str                 # "dim" | "measure"
    target: object            # Dim or MeasureSpec
    desc: bool = False


@dataclass
class QueryPlan:
    sql: str = ""
    form: str = "none"        # single | multi-grain | distinct | constant | none
    agg_tables: list = field(default_factory=list)
    tables: list = field(default_factory=list)
    joins: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    reviews: list = field(default_factory=list)
    select: object = field(default=None, repr=False)    # the sqlglot query behind `sql` (grouped queries)


class Naming:
    def __init__(self, view_prefix: str = DEFAULT_VIEW_PREFIX):
        self.view_prefix = view_prefix

    def view(self, table: str) -> str:
        return f"{self.view_prefix}{snake(table)}"


class _Aliases:
    def __init__(self):
        self.by_table: dict[str, str] = {}

    def __call__(self, table: str) -> str:
        if table in self.by_table:
            return self.by_table[table]
        words = re.findall(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])", table) or [table]
        initials = "".join(w[0] for w in words).lower()
        base = re.sub(r"[^a-z0-9]", "", table.lower()) or "t"
        candidates = [initials] if len(words) > 1 else []
        candidates += [base[:n] for n in range(1, len(base) + 1)]
        used = set(self.by_table.values())
        alias = next((c for c in candidates if c and c not in used and not c[0].isdigit()), None)
        n = 2
        while alias is None or alias in used:
            alias = f"{(initials or base)[:3]}{n}"
            n += 1
        self.by_table[table] = alias
        return alias


class QueryBuilder:
    def __init__(self, graph: RelGraph, dialect: str = "tsql", naming: Naming | None = None, date_columns=None):
        self.graph = graph
        self.date_columns = date_columns            # {(table, column)} of date columns; None: not known
        self.dialect = dialect
        self.naming = naming or Naming()
        self.hooks = ptd_hooks(self.naming.view, dialect)      # the period-to-date window (_ptd_window)

    # ------------------------------------------------------------------------------------- helpers
    def _reach(self, table: str) -> set:
        return {table} | set(self.graph.reachable(table))

    def _from(self, sel: exp.Select, base: str, needed: set, al: _Aliases, plan: QueryPlan) -> exp.Select:
        sel = sel.from_(table_ref(self.naming.view(base), al(base)))
        for child, ccol, parent, pcol in self.graph.join_edges(base, needed):
            on = exp.EQ(this=column(ccol, al(child)), expression=column(pcol, al(parent)))
            sel = sel.join(table_ref(self.naming.view(parent), al(parent)), on=on, join_type="left")
            j = f"{child}[{ccol}] -> {parent}[{pcol}]"
            if j not in plan.joins:
                plan.joins.append(j)
        for t in [base] + [e[2] for e in self.graph.join_edges(base, needed)]:
            if t not in plan.tables:
                plan.tables.append(t)
        return sel

    def _renderer(self, al: _Aliases, agg_fn=None, ctx_fn=None) -> Renderer:
        return Renderer(self.dialect, col_fn=lambda c: column(c.column, al(c.table)), agg_fn=agg_fn,
                        scalar_fn=lambda s: self._scalar(s, al), ctx_fn=ctx_fn, fn_hooks=self.hooks)

    def _scalar(self, s: Scalar, al: _Aliases) -> exp.Expression:
        """Filter-independent value: its own subquery over the table, with no dashboard filters."""
        return exp.Subquery(this=self._scalar_select(s, al))

    def _scalar_select(self, s: Scalar, al: _Aliases, name: str = "") -> exp.Select:
        expr = s.expr
        hoist = None
        if isinstance(expr, Agg) and expr.pred is not None:
            hoist, expr = expr.pred, replace(expr, pred=None)
        needed = {c.table for c in cols_in(s.expr)} - {s.table}
        sub_plan = QueryPlan()
        value = self._renderer(al).r(expr)
        sub = exp.select(exp.alias_(value, name) if name else value)
        sub = self._from(sub, s.table, needed, al, sub_plan)
        if hoist is not None:
            sub = sub.where(self._renderer(al).r(hoist))
        return sub

    # ---- values of the visual used inside an aggregate (SELECTEDVALUE in a CALCULATE filter ...) --------------------
    def _contexts(self, t: str, inf: dict, dims, filters, plan: QueryPlan, start: int) -> tuple[list, dict]:
        """One CTE per table such values come from, at the grain of the visual, to join to the rows of `t`.
        Returns ([(cte name, keys, select)], {repr(value): column})."""
        values = []
        for a in inf["aggs"]:
            values += [v for v in context_values(a) if v not in values]
        ctes, cols, by_table = [], {}, {}
        for v in values:
            if isinstance(v, Agg):
                by_table.setdefault(v.table, []).append(v)
                continue
            s = v if isinstance(v, Scalar) else Scalar(v.expr, v.independent)
            name = f"v{start + len(ctes)}_{snake(s.table)}"
            ctes.append((name, [], self._scalar_select(s, _Aliases(), "val")))
            cols[repr(v)] = column("val", name)
        for tc, aggs in by_table.items():
            reach = self._reach(tc)
            keys = [d for d in dims if d.table in reach]
            flt = [f for f in filters if {c.table for c in cols_in(f.ir)} <= reach]
            needed = {d.table for d in keys} | {c.table for f in flt for c in cols_in(f.ir)} | {
                c.table for a in aggs for c in cols_in(a)}
            if any(d not in inf["keys"] for d in keys) or not needed <= reach or any(context_values(a) for a in aggs):
                plan.reviews.append(f"a value of {tc} in the visual (SELECTEDVALUE, MAX ...) filters the {t} rows, but "
                                    f"{t} cannot be matched to it: compute it separately")
                continue
            al = _Aliases()
            rnd = self._renderer(al)
            al(tc)
            name = f"c{start + len(ctes)}_{snake(tc)}"
            out = [exp.alias_(column(d.column, al(d.table)), d.out) for d in keys]
            for k, a in enumerate(aggs, start=1):
                out.append(exp.alias_(rnd.r(a), f"val_{k}"))
                cols[repr(a)] = column(f"val_{k}", name)
            sel = self._from(exp.select(*out), tc, needed, al, plan)
            where = self._and([rnd.r(f.ir) for f in flt])
            if where is not None:
                sel = sel.where(where)
            if keys:
                sel = sel.group_by(*[column(d.column, al(d.table)) for d in keys])
            ctes.append((name, keys, sel))
        if ctes:
            plan.notes.append(f"A filter inside a measure uses a value of the visual (SELECTEDVALUE, MAX, a total ...): it is "
                              f"computed first in its own CTE and joined to the {t} rows.")
        return ctes, cols

    @staticmethod
    def _review(plan: QueryPlan, text: str):
        if text not in plan.reviews:
            plan.reviews.append(text)

    def _clears(self, a: Agg):
        """Which columns lose the visual's filters inside this aggregate: those its CALCULATE filters replace, and a
        whole date table when its date key is one of them."""
        nested = [v for v in context_values(a) if isinstance(v, Agg)]
        cols = {c for x in [a] + nested for c in x.replaced}
        keys = {(one, ocol) for edges in self.graph.parents.values() for one, _, ocol in edges}
        tables = {t for t, c in cols if (t, c) in keys and (self.date_columns is None or (t, c) in self.date_columns)}
        return lambda t, c: (t, c) in cols or t in tables

    @staticmethod
    def _ctx_fn(cols: dict):
        def fn(v):
            c = cols.get(repr(v))
            return c.copy() if c is not None else Renderer.review_null("a value of the visual inside an aggregate")
        return fn

    def _join_contexts(self, sel: exp.Select, ctes: list, al: _Aliases) -> exp.Select:
        for name, keys, _ in ctes:
            if not keys:
                sel = sel.join(exp.to_table(name), join_type="cross")
                continue
            on = [_same(column(d.column, al(d.table)), column(d.out, name), self.dialect) for d in keys]
            sel = sel.join(exp.to_table(name), on=self._and(on), join_type="left")
        return sel

    @staticmethod
    def _and(conds: list) -> exp.Expression | None:
        out = None
        for c in conds:
            out = c if out is None else exp.And(this=out, expression=c)
        return out

    def ordered(self, e: exp.Expression, desc: bool = False) -> exp.Ordered:
        """ORDER BY term using the dialect's own NULL ordering, so no NULLS FIRST/LAST emulation is printed."""
        try:
            null_ordering = sqlglot.Dialect.get_or_raise(self.dialect).NULL_ORDERING
        except Exception:  # noqa: BLE001
            null_ordering = "nulls_are_small"
        if null_ordering == "nulls_are_small":
            nulls_first = not desc
        elif null_ordering == "nulls_are_large":
            nulls_first = desc
        else:
            nulls_first = False
        return exp.Ordered(this=e, desc=desc, nulls_first=nulls_first)

    def _order(self, sorts: list[SortSpec], dim_expr, meas_expr) -> list:
        out = []
        for s in sorts:
            if s.kind == "dim":
                e = dim_expr(s.target, sort_key=True)
            else:
                e = meas_expr(s.target)
            if e is not None:
                out.append(self.ordered(e, s.desc))
        return out

    # ------------------------------------------------------------------------------------- main
    def build(self, dims: list[Dim], measures: list[MeasureSpec], filters: list[FilterSpec],
              sorts: list[SortSpec]) -> QueryPlan:
        plan = QueryPlan()
        self._name_outputs(dims, measures)
        for m in measures:
            if m.ir is None:                              # DAX that did not parse: render NULL, flag for review
                m.ir = Review(f"measure [{m.name}] could not be translated")
        for m in measures:
            plan.reviews += [r for r in reviews_in(m.ir) if r not in plan.reviews]
        if not measures:
            return self._distinct(dims, filters, sorts, plan)
        notes = []
        if any(ago_ready(n) for m in measures for n in walk(m.ir)):
            done, measures, note = self._period_back(dims, measures, filters, sorts, plan)
            if done is not None:
                return done
            notes.append(note)
        if any(ptd_ready(n) for m in measures for n in walk(m.ir)):
            done, measures, note = self._period_to_date(dims, measures, filters, sorts, plan)
            if done is not None:
                return done
            notes.append(note)
        if any(_window_totals(m.ir) for m in measures):
            plan = self._windowed(dims, measures, filters, sorts, plan)
        else:
            plan = self._grouped(dims, measures, filters, sorts, plan)
        plan.notes += notes          # after the visual's own notes (the Incorta insight keeps the first three)
        return plan

    # ---- period back (DATEADD / SAMEPERIODLASTYEAR / PARALLELPERIOD / PREVIOUSxxx / NEXTxxx, library time_shift) ------
    def _period_back(self, dims, measures, filters, sorts, plan: QueryPlan):
        """(QueryPlan, measures, note). A visual grouped by the date table at the shift's period: the measure per period
        joined to itself on the period moved by the shift (_back_join). Any other visual: None and the measures with
        each shifted aggregate filtered to the moved dates in view (SHIFT_FROM / SHIFT_TO, exact when the dates in view
        are one run of days); a filter on the date table, a grouping by date at another grain, or a period to date inside
        the shift is a review."""
        tops = [n for m in measures for n in _top_shifts(m.ir)]
        d = tops[0].date
        dtables = self.graph.expanded(d.table)
        dflt = [f for f in filters if {c.table for c in cols_in(f.ir)} & dtables]
        if dims and all(x.table == d.table for x in dims):
            why = self._back_blocker(dims, measures, tops, d, dflt)
            if why is None:
                return self._back_join(dims, measures, filters, sorts, plan, d, tops[0].part, dflt), measures, None
            self._review(plan, why)
        elif any(x.table in dtables for x in dims):
            x = next(x for x in dims if x.table in dtables)
            self._review(plan, T("time_shift", "sql_grouping", column=f"{x.table}[{x.column}]", n=abs(tops[0].n),
                                 part=tops[0].part.lower()))
        for f in dflt:
            self._review(plan, T("time_shift", "sql_filter", filter=f.text))
        # the moved dates are read from the date table alone: only its own filters select them (a filter on a table
        # the date table joins to stays the review above; the rows still get it)
        on = tuple(f.ir for f in dflt if {c.table for c in cols_in(f.ir)} == {d.table})

        def rebuild(node, months: int, date):
            def fn(x):
                if ago_ready(x):                                          # ago of ago: one move by the sum
                    if any(ptd_ready(y) for y in walk(x.expr)):
                        self._review(plan, T("time_shift", "sql_ptd"))
                        return Review(T("time_shift", "sql_ptd"))
                    return rebuild(x.expr, months + shift_months(x), x.date)
                if isinstance(x, Agg) and months:
                    rng = and_(Bin(">=", date, Fn("SHIFT_FROM", (date, Lit(months)) + on)),
                               Bin("<=", date, Fn("SHIFT_TO", (date, Lit(months)) + on)))
                    return replace(x, pred=and_(x.pred, rng))
                return None
            return _top_down(node, fn)
        return None, [replace(m, ir=rebuild(m.ir, 0, d)) for m in measures], \
            T("time_shift", "sql_note", date=f"{d.table}[{d.column}]")

    def _back_blocker(self, dims, measures, tops, d, dflt) -> str | None:
        """Why the measure per period joined to itself cannot give this visual (a review text), None when it can: every
        shift of the same date column and period, a grouping at that period (the finest grouping column), filters on the
        date table at that period or coarser, and nothing else that needs its own query."""
        part = tops[0].part
        grains = [self._col_grain(x.table, x.column) for x in dims]
        grain = min((g for g in grains if g), key=GRAIN_ORDER.index, default=None)
        col = ", ".join(f"{x.table}[{x.column}]" for x in dims)
        if grain != part or any(n.part != part or n.date != d for n in tops):
            return T("time_shift", "sql_grouping", column=col, n=abs(tops[0].n), part=part.lower())
        for f in dflt:
            g = self._col_grain(f.table, f.column) if {c.table for c in cols_in(f.ir)} == {d.table} else None
            if g is None or GRAIN_ORDER.index(g) < GRAIN_ORDER.index(part):
                return T("time_shift", "sql_filter", filter=f.text)
        for m in measures:
            for x in walk(m.ir):
                if isinstance(x, (Total, Scalar, Rank, Lookup, CorrAgg, CalendarCount, Review)) or \
                        (isinstance(x, TimeShift) and not ago_ready(x)) or ptd_ready(x):
                    return T("time_shift", "sql_grouping", column=f"[{m.name}] ({type(x).__name__})", n=abs(tops[0].n),
                             part=part.lower())
                if isinstance(x, Agg) and (x.table == d.table or d.table not in self._reach(x.table)):
                    return T("time_shift", "sql_grouping", column=f"[{m.name}] ({x.table})", n=abs(tops[0].n),
                             part=part.lower())
        return None

    def _back_join(self, dims, measures, filters, sorts, plan: QueryPlan, d: Col, part: str, dflt: list) -> QueryPlan:
        """A visual grouped by the date table at the shift's period (library sql period_back_key): back_rows = one row per
        group of the date table with its period (the first day of the period of its latest date), so groups without
        fact rows still appear; one CTE per fact with each aggregate per period of the whole date table (the shift
        replaces the visual's date filters); each group reads its own period and, for a shifted aggregate, the period
        moved by the shift (a LEFT JOIN of the CTE to itself on the moved key, not LAG). Rows where every measure is
        blank are left out."""
        al, q, key = _Aliases(), "back_rows", "back_period"
        al(d.table)
        keys = [(x.column, x.out) for x in dims] + [(x.sort_by, x.sort_out) for x in dims if x.sort_by]
        start = lambda e: ptd_start_expr(part, None, e, self.dialect)          # noqa: E731
        dcol = column(d.column, al(d.table))
        rows = exp.select(*[exp.alias_(column(c, al(d.table)), o) if o != c else column(c, al(d.table)) for c, o in keys],
                          exp.alias_(start(exp.Max(this=dcol.copy())), key)) \
            .from_(table_ref(self.naming.view(d.table), al(d.table)))
        where = self._and([self._renderer(al).r(f.ir) for f in dflt])
        if where is not None:
            rows = rows.where(where)
        rows = rows.group_by(*[column(c, al(d.table)) for c, _ in keys])
        if d.table not in plan.tables:
            plan.tables.append(d.table)
        by_table: dict[str, list] = {}
        reads: dict[str, tuple] = {}                     # repr((months, Agg)) -> (table, months, column)

        def add(a: Agg, months: int) -> Fn:
            k = repr((months, a))
            if k not in reads:
                cols = by_table.setdefault(a.table, [])
                if repr(a) not in [repr(x) for _, x in cols]:
                    cols.append((f"a{sum(len(v) for v in by_table.values())}", a))
                reads[k] = (a.table, months, next(c for c, x in cols if repr(x) == repr(a)))
            return Fn("BACK_READ", (Lit(k),))

        def mark(node, months: int):
            def fn(x):
                if ago_ready(x):
                    return mark(x.expr, months + shift_months(x))
                return add(x, months) if isinstance(x, Agg) else None
            return _top_down(node, fn)
        marked = [mark(m.ir, 0) for m in measures]
        ctes, cte_of = [], {}
        for t, cols in by_table.items():
            name = f"back_{snake(t)}"
            while name in cte_of.values() or name == q:
                name += "_2"
            cte_of[t] = name
            reach = self._reach(t)
            flt = [f for f in filters if f not in dflt and {c.table for c in cols_in(f.ir)} <= reach]
            for f in filters:
                if f not in dflt and f not in flt:
                    plan.notes.append(f"Filter {f.text} does not reach {t} (one-way relationship), so Power BI does "
                                      f"not apply it to the {t} figures; neither does the SQL.")
            needed = {d.table} | {c.table for _, a in cols for c in _row_columns(a)} | \
                {c.table for f in flt for c in cols_in(f.ir)}
            rnd = self._renderer(al)
            period = start(column(d.column, al(d.table)))
            sel = self._from(exp.select(exp.alias_(period, key), *[exp.alias_(rnd.agg(a), c) for c, a in cols]), t,
                             needed & reach, al, plan)
            w = self._and([rnd.r(f.ir) for f in flt])
            if w is not None:
                sel = sel.where(w)
            ctes.append((name, sel.group_by(period.copy())))
        plan.agg_tables = list(by_table)
        joined = {}                                      # (table, months) -> alias of the CTE read at that move

        def alias(t: str, months: int) -> str:
            if (t, months) not in joined:
                joined[(t, months)] = f"{cte_of[t]}_{'now' if not months else f'm{abs(months)}' + ('b' if months < 0 else 'f')}"
            return joined[(t, months)]

        def read(n: Fn, rnd) -> exp.Expression:
            t, months, c = reads[n.args[0].value]
            return column(c, alias(t, months))
        rnd = Renderer(self.dialect, col_fn=lambda c: column(c.column, al(c.table)), fn_hooks={"BACK_READ": read})
        values = [exp.alias_(rnd.r(ir), m.out) for m, ir in zip(measures, marked)]
        inner = exp.select(*[column(o, q) for _, o in keys], *values, column(key, q)).from_(exp.to_table(q))
        for (t, months), a in joined.items():
            moved = sqlglot.parse_one(lib().sql("period_back_key", period=f"ptd_slot_{key}", months=months),
                                      read="spark") if months else None
            if moved is not None:
                for c in list(moved.find_all(exp.Column)):
                    if c.name == f"ptd_slot_{key}":
                        c.replace(column(key, q))
            on = exp.EQ(this=column(key, a), expression=moved if moved is not None else column(key, q))
            inner = inner.join(exp.alias_(exp.to_table(cte_of[t]), a, table=True), on=on, join_type="left")
        outs = [x for d_ in dims for x in ([d_.out, d_.sort_out] if d_.sort_by else [d_.out])] + [m.out for m in measures]
        sel = exp.select(*[column(o, "q") for o in outs]).from_(inner.subquery("q"))
        sel = sel.where(_or([not_null(column(m.out, "q")) for m in measures]))
        order = self._order(sorts, lambda x, sort_key=False: column(x.sort_out if sort_key and x.sort_out else x.out, "q"),
                            lambda m: column(m.out, "q")) or [self.ordered(column(key, "q"))]
        sel = sel.order_by(*order).with_(q, as_=rows)
        for name, cte in ctes:
            sel = sel.with_(name, as_=cte)
        plan.form = "period-back"
        plan.notes.append(T("time_shift", "sql_join_note", part=part.lower(), n="the shift"))
        plan.select = sel
        plan.sql = sel.sql(dialect=self.dialect, pretty=True)
        return plan

    def _grouped(self, dims, measures, filters, sorts, plan: QueryPlan, hide_blank: bool = True) -> QueryPlan:
        groups: dict[str, list[Agg]] = {}
        for m in measures:
            for a in top_aggs(m.ir):
                groups.setdefault(a.table, [])
                if a not in groups[a.table]:
                    groups[a.table].append(a)
        plan.agg_tables = list(groups)
        for m in measures if dims and groups else ():
            if _has_fixed_value(m.ir) and not _blank_without_rows(m.ir):
                self._review(plan, f"[{m.name}] has a value for groups without rows (it uses a total that ignores the "
                                   f"filters): Power BI shows those groups too, the SQL does not")
        if not groups:
            if dims and any(reviews_in(m.ir) for m in measures):
                # an untranslated measure is not a constant: Power BI shows the rows where it is not blank, which the
                # SQL cannot know; list the combinations the data has (not every combination of unrelated tables)
                plan.notes.append("A measure is not translated (REVIEW): the SQL lists the grouping values that occur "
                                  "together in the data, Power BI shows the rows where the measure is not blank.")
                return self._distinct(dims, filters, sorts, plan, values=measures)
            return self._constant(dims, measures, filters, sorts, plan)
        info = {}
        for t, aggs in groups.items():
            reach = self._reach(t)
            keys = [d for d in dims if d.table in reach]
            flt = [f for f in filters if {c.table for c in cols_in(f.ir)} <= reach]
            for f in filters:
                if f not in flt:
                    plan.notes.append(f"Filter {f.text} does not reach {t} (one-way relationship), so Power BI does "
                                      f"not apply it to the {t} figures; neither does the SQL.")
            for d in dims:
                if d not in keys:
                    plan.notes.append(f"{d.table}[{d.column}] is not related to {t}: Power BI repeats the same {t} "
                                      f"value on every {d.column} row.")
            needed = {d.table for d in keys} | {c.table for f in flt for c in cols_in(f.ir)}
            for a in aggs:
                rows = _row_columns(a)
                needed |= {c.table for c in rows}
                clears = self._clears(a)
                for f in flt:
                    if any(clears(c.table, c.column) for c in cols_in(f.ir)):
                        plan.notes.append(f"A measure's CALCULATE filter overrides the visual filter {f.text} in "
                                          f"Power BI; the SQL applies both. Check if results differ.")
                        self._review(plan, f"a CALCULATE filter of the measure replaces the filter {f.text}: the SQL "
                                           f"applies both")
                for d in dims:
                    if clears(d.table, d.column) or (d.sort_by and clears(d.table, d.sort_by)):
                        self._review(plan, f"a CALCULATE filter of the measure replaces the visual's own grouping by "
                                           f"{d.table}[{d.column}] (other period, running total or fixed value): the SQL "
                                           f"only sees the rows of each group")
            missing = needed - reach
            if missing:
                plan.reviews.append(f"aggregate over {t} uses columns of {', '.join(sorted(missing))}, "
                                    f"which {t} cannot reach through relationships")
            info[t] = {"aggs": aggs, "keys": keys, "filters": flt, "needed": needed & reach}
            made = sum(len(x["ctx"]) for x in info.values() if "ctx" in x)
            info[t]["ctx"], info[t]["ctx_cols"] = self._contexts(t, info[t], dims, filters, plan, made + 1)
        if len(groups) == 1:
            t = next(iter(groups))
            if len(info[t]["keys"]) == len(dims):
                return self._single(t, info[t], dims, measures, sorts, plan, hide_blank)
        return self._multi(info, dims, measures, sorts, plan, hide_blank)

    # ---- period to date (TOTALxTD / DATESxTD with a date relationship, library period_to_date) --------------------
    def _col_grain(self, table: str, col: str) -> str | None:
        """The date grain of a column: a date column (Day), else a period word of its name (library prior_period_mv
        grain_words, as the Incorta plan reads it); None for any other column."""
        if self.date_columns is not None and (table, col) in self.date_columns:
            return "Day"
        words = set(re.findall(r"[a-z]+", re.sub(r"([a-z])([A-Z])", r"\1 \2", str(col)).lower()))
        return next((g for g in GRAIN_ORDER if words & set(lib().param("prior_period_mv", "grain_words")[g])), None)

    def _period_to_date(self, dims, measures, filters, sorts, plan: QueryPlan):
        """(QueryPlan, measures, note). A visual grouped by the date table at the period's grain or finer: the running total
        per period, driven by the date table (_ptd_running). Any other visual: None and the measures with each period
        to date as a window filter on its aggregates (from the period start to the anchor, the latest date of the date
        table in view; the visual's filters on the date table set the anchor). A filter on the date table that does
        not select whole periods, or a grouping by date the running total cannot follow, is a review. note: the
        window's note, which build() adds after the visual's own notes."""
        nodes = [n for m in measures for n in walk(m.ir) if ptd_ready(n)]
        d = nodes[0].date
        dtables = self.graph.expanded(d.table)
        dflt = [f for f in filters if {c.table for c in cols_in(f.ir)} & dtables]
        on_date = {id(f) for f in dflt if {c.table for c in cols_in(f.ir)} == {d.table}}
        for f in dflt:
            g = self._col_grain(f.table, f.column) if id(f) in on_date else None
            if g is None or any(n.year_end or GRAIN_ORDER.index(g) < GRAIN_ORDER.index(n.part) for n in nodes):
                self._review(plan, T("period_to_date", "sql_filter", filter=f.text))
        if any(x.table in dtables for x in dims):
            why = self._running_blocker(dims, measures, nodes, d)
            if why is None:
                return self._ptd_running(dims, measures, filters, sorts, plan, d, [f for f in dflt if id(f) in on_date]), \
                    measures, None
            self._review(plan, why)
        anchor_on = tuple(f.ir for f in dflt if id(f) in on_date)
        return None, [replace(m, ir=_ptd_window(m.ir, anchor_on)) for m in measures], \
            T("period_to_date", "sql_note", date=f"{d.table}[{d.column}]")

    def _running_blocker(self, dims, measures, nodes, d) -> str | None:
        """Why the running total per period cannot give this visual (a review text), None when it can: every grouping
        column on the date table, one date column, a grouping at each period's grain or finer (a fiscal year: month,
        when its year-end is a month-end, else day), aggregates it can run (sum, count, average, min, max) and nothing
        else that needs its own query."""
        off = next((x for x in dims if x.table != d.table), None)
        grains = [self._col_grain(x.table, x.column) for x in dims]
        grain = min((g for g in grains if g), key=GRAIN_ORDER.index, default=None)
        if off is not None or grain is None:
            x = off or dims[0]
            return T("period_to_date", "sql_grouping", column=f"{x.table}[{x.column}]")
        for n in nodes:
            fine = n.part
            if n.year_end:
                m, day = (int(v) for v in n.year_end.split("/"))
                fine = "Month" if day == calendar.monthrange(2023, m)[1] else "Day"
            if n.date != d:
                return T("period_to_date", "sql_running", what=f"two date columns ({d.table}[{d.column}], "
                                                               f"{n.date.table}[{n.date.column}])")
            if GRAIN_ORDER.index(grain) > GRAIN_ORDER.index(fine):
                return T("period_to_date", "sql_grouping", column=", ".join(f"{x.table}[{x.column}]" for x in dims))
            bad = next((a for a in aggs_in(n.expr) if a.distinct or a.func not in ("SUM", "COUNT", "AVG", "MIN", "MAX")),
                       None)
            if bad is not None:
                return T("period_to_date", "sql_running", what=f"{'a distinct count' if bad.distinct else bad.func}")
        for m in measures:
            for x in walk(m.ir):
                if isinstance(x, (Total, Scalar, Rank, Lookup, CorrAgg, CalendarCount, Review)) or \
                        (isinstance(x, TimeShift) and not ptd_ready(x)):
                    return T("period_to_date", "sql_running", what=f"[{m.name}] ({type(x).__name__})")
                if isinstance(x, Agg) and d.table not in self._reach(x.table):
                    return T("period_to_date", "sql_running", what=f"[{m.name}] ({x.table} does not reach {d.table})")
        return None

    def _ptd_running(self, dims, measures, filters, sorts, plan: QueryPlan, d: Col, dflt: list) -> QueryPlan:
        """A visual grouped by the date table at the period's grain or finer (library sql period_to_date_running):
        ptd_dates = one row per group of the date table (its latest date: the anchor), so groups without fact rows
        still appear; one CTE per fact with each aggregate per group (an average as its sum and count); the period to
        date is the running total of the groups from the period start (PARTITION BY the anchor's period start, ORDER BY
        the anchor), the other aggregates the group's own value; rows where every measure is blank are left out."""
        al, q = _Aliases(), "ptd_dates"
        al(d.table)
        keys = [(x.column, x.out) for x in dims] + [(x.sort_by, x.sort_out) for x in dims if x.sort_by]

        def key_cols():
            return [exp.alias_(column(c, al(d.table)), o) if o != c else column(c, al(d.table)) for c, o in keys]
        dsel = exp.select(*key_cols(), exp.alias_(exp.Max(this=column(d.column, al(d.table))), PTD_ANCHOR)) \
            .from_(table_ref(self.naming.view(d.table), al(d.table)))
        where = self._and([self._renderer(al).r(f.ir) for f in dflt])
        if where is not None:
            dsel = dsel.where(where)
        dsel = dsel.group_by(*[column(c, al(d.table)) for c, _ in keys])
        if d.table not in plan.tables:
            plan.tables.append(d.table)
        by_table: dict[str, list] = {}
        parts, plain, marked = {}, {}, []

        def add(a: Agg) -> str:
            cols = by_table.setdefault(a.table, [])
            cols.append((f"a{sum(len(v) for v in by_table.values())}", a))
            return cols[-1][0]

        def mark(n):
            if not ptd_ready(n):
                return n

            def run(x):
                if not isinstance(x, Agg):
                    return x
                key = f"r{len(parts) + 1}"
                if x.func == "AVG":
                    parts[key] = (x.table, n, [("SUM", add(replace(x, func="SUM"))), ("SUM", add(replace(x, func="COUNT")))])
                else:
                    parts[key] = (x.table, n, [("SUM" if x.func == "COUNT" else x.func, add(x))])
                return Fn("PTD_RUN", (Lit(key),))
            return transform(n.expr, run)
        for m in measures:
            ir = transform(m.ir, mark)
            for a in aggs_in(ir):
                if repr(a) not in plain:
                    plain[repr(a)] = (a.table, add(a))
            marked.append(ir)
        ctes, cte_of = [], {}
        for t, cols in by_table.items():
            name = f"ptd_{snake(t)}"
            while name in cte_of.values() or name == q:
                name += "_2"
            cte_of[t] = name
            al(t)
            reach = self._reach(t)
            flt = [f for f in filters if f not in dflt and {c.table for c in cols_in(f.ir)} <= reach]
            for f in filters:
                if f not in dflt and f not in flt:
                    plan.notes.append(f"Filter {f.text} does not reach {t} (one-way relationship), so Power BI does "
                                      f"not apply it to the {t} figures; neither does the SQL.")
            needed = {d.table} | {c.table for _, a in cols for c in _row_columns(a)} | \
                {c.table for f in flt for c in cols_in(f.ir)}
            rnd = self._renderer(al)
            sel = self._from(exp.select(*key_cols(), *[exp.alias_(rnd.agg(a), c) for c, a in cols]), t,
                             needed & reach, al, plan)
            where = self._and([rnd.r(f.ir) for f in flt])
            if where is not None:
                sel = sel.where(where)
            ctes.append((name, sel.group_by(*[column(c, al(d.table)) for c, _ in keys])))
        plan.agg_tables = list(by_table)
        anchor = column(PTD_ANCHOR, q)

        def run_hook(n: Fn, rnd) -> exp.Expression:
            t, node, ps = parts[n.args[0].value]
            start = ptd_start_expr(node.part, node.year_end, anchor, self.dialect)
            w = [fill_sql("period_to_date_running", {"value": column(c, cte_of[t]), "start": start, "anchor": anchor},
                          func=func) for func, c in ps]
            return w[0] if len(w) == 1 else exp.Div(this=w[0], expression=exp.Nullif(this=w[1], expression=literal(0)))
        rnd = Renderer(self.dialect, col_fn=lambda c: column(c.column, al(c.table)),
                       agg_fn=lambda a: column(plain[repr(a)][1], cte_of[plain[repr(a)][0]]) if repr(a) in plain else None,
                       fn_hooks={**self.hooks, "PTD_RUN": run_hook})
        inner = exp.select(*[column(o, q) for _, o in keys], *[exp.alias_(rnd.r(ir), m.out) for m, ir in zip(measures, marked)],
                           anchor.copy()).from_(exp.to_table(q))
        for name, _ in ctes:
            on = self._and([_same(column(o, q), column(o, name), self.dialect) for _, o in keys])
            inner = inner.join(exp.to_table(name), on=on, join_type="left")
        outs = [x for d_ in dims for x in ([d_.out, d_.sort_out] if d_.sort_by else [d_.out])] + [m.out for m in measures]
        sel = exp.select(*[column(o, "q") for o in outs]).from_(inner.subquery("q"))
        sel = sel.where(_or([not_null(column(m.out, "q")) for m in measures]))
        order = self._order(sorts, lambda x, sort_key=False: column(x.sort_out if sort_key and x.sort_out else x.out, "q"),
                            lambda m: column(m.out, "q")) or [self.ordered(column(PTD_ANCHOR, "q"))]
        sel = sel.order_by(*order).with_(q, as_=dsel)
        for name, cte in ctes:
            sel = sel.with_(name, as_=cte)
        plan.form = "period-to-date"
        plan.notes.append(T("period_to_date", "sql_running_note", date=f"{d.table}[{d.column}]"))
        plan.select = sel
        plan.sql = sel.sql(dialect=self.dialect, pretty=True)
        return plan

    # ---- totals at a coarser grain (ALL / REMOVEFILTERS / ALLSELECTED): group first, then a window ----------------
    def _removes(self, t: Total):
        """(table, column) -> does the total remove the filters / grouping on this column? (expanded tables)"""
        return self.graph.removal(t.tables, t.columns, t.keep)

    def _windowed(self, dims, measures, filters, sorts, plan: QueryPlan) -> QueryPlan:
        """Inner query: one row per group of the visual with every aggregate as a column. Outer query: the measures,
        each aggregate of a total at a coarser grain as SUM / MIN / MAX(column) OVER (PARTITION BY the visual's
        dimensions except those the total removes)."""
        totals = [t for m in measures for t in _window_totals(m.ir)]
        for t in totals:
            if t.kind == "ALLSELECTED":                    # slicers stay by design
                continue
            removes = self._removes(t)
            for f in filters:
                hit = next((c for c in cols_in(f.ir) if removes(c.table, c.column)), None)
                if hit is not None:
                    level = f.text.split(":", 1)[0].strip().lower()
                    what = "slicer" if level == "slicer" else f"{level} filter"
                    self._review(plan, f"Power BI's total ignores the {what} on {hit.table}[{hit.column}]; compute the "
                                       f"total in a CTE without that filter.")
        inner, cols = [], {}
        for m in measures:
            for a in top_aggs(m.ir):
                if repr(a) not in cols:
                    spec = MeasureSpec(name=f"agg_{len(inner) + 1}", out=f"agg_{len(inner) + 1}", ir=a)
                    inner.append(spec)
                    cols[repr(a)] = spec
        def drops(t: Total) -> bool:
            removes = self._removes(t)
            return any(removes(d.table, d.column) for d in dims)
        for m in measures if dims else ():
            if _has_fixed_value(m.ir, drops) and not _blank_without_rows(m.ir):
                self._review(plan, f"[{m.name}] has a value for groups without rows (it uses a total that does not "
                                   f"come from the group's own rows): Power BI shows those groups too, the SQL does not")
        self._name_outputs(dims, inner)                    # same dimension names as the measures got in build()
        sub = self._grouped(dims, inner, filters, [], plan, hide_blank=False)
        if sub.select is None:                             # no grouped query (should not happen: totals hold aggregates)
            return sub
        key = "with_" if "with_" in exp.Select.arg_types else "with"
        with_ = sub.select.args.get(key)                   # CTEs of the grouped query move to the top
        if with_:
            sub.select.set(key, None)
        al = _Aliases()

        def part(t: Total):
            removes = self._removes(t)
            return [column(d.out, "q") for d in dims if not removes(d.table, d.column)]

        rnd = Renderer(self.dialect, col_fn=lambda c: column(c.column, al(c.table)),
                       agg_fn=lambda a: column(cols[repr(a)].out, "q") if repr(a) in cols
                       else Renderer.review_null("an aggregate missing from the grouped query"),
                       scalar_fn=lambda s: self._scalar(s, al), total_fn=part, fn_hooks=self.hooks)
        out_cols = []
        for d in dims:
            out_cols.append(column(d.out, "q"))
            if d.sort_by:
                out_cols.append(column(d.sort_out, "q"))
        out_cols += [exp.alias_(rnd.r(m.ir), m.out) for m in measures]
        sel = exp.select(*out_cols).from_(sub.select.subquery("q"))
        src = None
        if dims and _hide_blank_rows(measures):            # a window cannot sit in WHERE: filter one level up
            sel = exp.select(*[column(c.alias_or_name, "w") for c in sel.selects]).from_(sel.subquery("w"))
            sel = sel.where(_or([not_null(column(m.out, "w")) for m in measures]))
            src = "w"
        order = self._order(sorts, lambda d, sort_key=False: column(d.sort_out if sort_key and d.sort_out else d.out,
                                                                     src or "q"),
                            lambda m: column(m.out, src) if src else column(m.out))
        if order:
            sel = sel.order_by(*order)
        if with_:
            sel.set(key, with_)
        plan.form = "multi-grain"
        plan.notes.append("A measure takes a total at a coarser grain (ALL / REMOVEFILTERS / ALLSELECTED): the query "
                          "groups by the visual's dimensions first, then a window adds the groups up.")
        plan.select = sel
        plan.sql = sel.sql(dialect=self.dialect, pretty=True)
        return plan

    def _name_outputs(self, dims: list[Dim], measures: list[MeasureSpec]):
        used = set()
        for d in dims:
            name = d.column if d.column not in used else snake(f"{d.table}_{d.column}")
            d.out = name
            used.add(name.lower())
            if d.sort_by:
                sname = d.sort_by if d.sort_by.lower() not in used else snake(f"{d.column}_sort")
                d.sort_out = sname
                used.add(sname.lower())
        for m in measures:
            base, n = m.out or snake(m.name), 2
            name = base
            while name.lower() in used:
                name = f"{base}_{n}"
                n += 1
            m.out = name
            used.add(name.lower())

    # ---- single table: one GROUP BY -------------------------------------------------------------
    def _single(self, t, inf, dims, measures, sorts, plan: QueryPlan, hide_blank: bool = True) -> QueryPlan:
        al = _Aliases()
        al(t)
        rnd = self._renderer(al, ctx_fn=self._ctx_fn(inf["ctx_cols"]))
        cols = []
        group = []
        for d in dims:
            c = column(d.column, al(d.table))
            cols.append(c if d.out == d.column else exp.alias_(c, d.out, quoted=None))
            group.append(column(d.column, al(d.table)))
            if d.sort_by:
                s = column(d.sort_by, al(d.table))
                cols.append(s if d.sort_out == d.sort_by else exp.alias_(s, d.sort_out))
                group.append(column(d.sort_by, al(d.table)))
        meas_exprs = {m.out: rnd.r(m.ir) for m in measures}
        cols += [exp.alias_(e, m.out) for m, e in zip(measures, meas_exprs.values())]
        sel = self._from(exp.select(*cols), t, inf["needed"], al, plan)
        sel = self._join_contexts(sel, inf["ctx"], al)
        where = self._and([rnd.r(f.ir) for f in inf["filters"]])
        if where is not None:
            sel = sel.where(where)
        if group:
            sel = sel.group_by(*group)
        order = self._order(sorts,
                            lambda d, sort_key=False: column(d.sort_by if sort_key and d.sort_by else d.column,
                                                             al(d.table)),
                            lambda m: column(m.out))
        if hide_blank and dims and measures and _hide_blank_rows(measures):
            if len(measures) == 1:
                sel = sel.having(not_null(rnd.r(measures[0].ir)))
            else:
                inner = sel
                sel = exp.select(*[column(c.alias_or_name, "q") for c in inner.selects]).from_(inner.subquery("q"))
                sel = sel.where(_or([not_null(column(m.out, "q")) for m in measures]))
                order = self._order(sorts,
                                    lambda d, sort_key=False: column(d.sort_out if sort_key and d.sort_out else d.out, "q"),
                                    lambda m: column(m.out, "q"))
        if order:
            sel = sel.order_by(*order)
        for name, _, cte in inf["ctx"]:
            sel = sel.with_(name, as_=cte)
        plan.form = "multi-grain" if inf["ctx"] else "single"
        plan.select = sel
        plan.sql = sel.sql(dialect=self.dialect, pretty=True)
        return plan

    # ---- several grains: one CTE per aggregated table ---------------------------------------------
    def _multi(self, info, dims, measures, sorts, plan: QueryPlan, hide_blank: bool = True) -> QueryPlan:
        al = _Aliases()
        for t in info:
            al(t)
        ctes, agg_cols = [], {}
        for i, (t, inf) in enumerate(info.items(), start=1):
            rnd = self._renderer(al, ctx_fn=self._ctx_fn(inf["ctx_cols"]))
            name = f"g{i}_{snake(t)}"
            cols, group = [], []
            for d in inf["keys"]:
                cols.append(exp.alias_(column(d.column, al(d.table)), d.out) if d.out != d.column
                            else column(d.column, al(d.table)))
                group.append(column(d.column, al(d.table)))
                if d.sort_by:
                    cols.append(exp.alias_(column(d.sort_by, al(d.table)), d.sort_out) if d.sort_out != d.sort_by
                                else column(d.sort_by, al(d.table)))
                    group.append(column(d.sort_by, al(d.table)))
            for k, a in enumerate(inf["aggs"], start=1):
                cname = f"agg_{i}_{k}"
                cols.append(exp.alias_(rnd.agg(a), cname))
                agg_cols[repr(a)] = (name, cname)
            sel = self._from(exp.select(*cols), t, inf["needed"], al, plan)
            sel = self._join_contexts(sel, inf["ctx"], al)
            where = self._and([rnd.r(f.ir) for f in inf["filters"]])
            if where is not None:
                sel = sel.where(where)
            if group:
                sel = sel.group_by(*group)
            ctes.append((name, t, inf, sel))
        # several tables cover every dimension: a group may have rows in only one of them, so list the groups first
        scaffold = None
        whole = [c for c in ctes if dims and len(c[2]["keys"]) == len(dims)]
        if len(whole) > 1:
            outs = [x for d in dims for x in ([d.out, d.sort_out] if d.sort_by else [d.out])]
            for c in whole:
                part = exp.select(*[column(o) for o in outs]).from_(exp.to_table(c[0]))
                scaffold = part if scaffold is None else exp.union(scaffold, part, distinct=True)
        # base CTE: covers the most dimensions; prefer a fact table on ties
        base = max(ctes, key=lambda c: (len(c[2]["keys"]), not self.graph.is_dimension(c[1]), -ctes.index(c)))
        if scaffold is not None:
            base = ("groups", base[1], base[2], scaffold)
        missing = [d for d in dims if d not in base[2]["keys"]]
        if missing:
            plan.reviews.append("dimensions " + ", ".join(f"{d.table}[{d.column}]" for d in missing)
                                + " are not related to the measure tables: add a dimension scaffold")
        rnd = Renderer(self.dialect, col_fn=lambda c: column(c.column, al(c.table)),
                       agg_fn=lambda a: column(agg_cols[repr(a)][1], agg_cols[repr(a)][0]) if repr(a) in agg_cols else None,
                       scalar_fn=lambda s: self._scalar(s, al), fn_hooks=self.hooks)
        cols, src_of = [], {}
        sorts = [s for s in sorts if s.kind != "dim" or any(s.target in c[2]["keys"] for c in ctes)]
        for d in dims:
            src = base[0] if d in base[2]["keys"] else next((c[0] for c in ctes if d in c[2]["keys"]), None)
            if src is None:
                cols.append(exp.alias_(Renderer.review_null(f"{d.table}[{d.column}] is not related to the measure tables"),
                                       d.out))
                continue
            src_of[id(d)] = src
            cols.append(column(d.out, src))
            if d.sort_by:
                cols.append(column(d.sort_out, src))
        meas = [(m, rnd.r(m.ir)) for m in measures]
        cols += [exp.alias_(e, m.out) for m, e in meas]
        sel = exp.select(*cols).from_(exp.to_table(base[0]))
        for name, t, inf, _ in ctes:
            if name == base[0]:
                continue
            shared = [d for d in inf["keys"] if d in base[2]["keys"]]
            if shared:
                on = self._and([_same(column(d.out, base[0]), column(d.out, name), self.dialect) for d in shared])
                sel = sel.join(exp.to_table(name), on=on, join_type="left")
            else:
                sel = sel.join(exp.to_table(name), join_type="cross")
        if hide_blank and dims and _hide_blank_rows(measures):
            sel = sel.where(_or([not_null(e.copy()) for _, e in meas]))
        order = self._order(sorts,
                            lambda d, sort_key=False: column(d.sort_out if sort_key and d.sort_out else d.out,
                                                             src_of.get(id(d), base[0])),
                            lambda m: column(m.out))
        if order:
            sel = sel.order_by(*order)
        for name, t, inf, cte_sel in ctes:
            for ctx_name, _, ctx_sel in inf["ctx"]:
                sel = sel.with_(ctx_name, as_=ctx_sel)
            sel = sel.with_(name, as_=cte_sel)
        if scaffold is not None:
            sel = sel.with_("groups", as_=scaffold)
        plan.form = "multi-grain"
        plan.notes.append("Aggregates come from different tables (" + ", ".join(info) + "): each is computed at its "
                          "own grain in a CTE and joined on the shared dimensions, so nothing is double counted.")
        plan.select = sel
        plan.sql = sel.sql(dialect=self.dialect, pretty=True)
        return plan

    def _base_of(self, tables: set, preferred: list, plan: QueryPlan) -> str | None:
        """A table whose rows relate all the given tables: one of them, else the first table that looks them all up."""
        base = next((t for t in preferred if tables <= self._reach(t)), None)
        if base is None:
            base = next((t for t in self.graph.parents if tables <= self._reach(t)), None)
            if base:
                plan.notes.append(f"{', '.join(sorted(tables))} are related only through {base}: the SQL lists the "
                                  f"combinations that have {base} rows.")
        return base

    # ---- no measures: distinct list (slicers) -------------------------------------------------------------
    def _distinct(self, dims, filters, sorts, plan: QueryPlan, values=()) -> QueryPlan:
        """The distinct combinations of the grouping columns, through one table that reaches them all; `values`:
        measures without an aggregate rendered next to them (an untranslated measure: NULL with its REVIEW mark)."""
        if not dims:
            return plan
        tables = {d.table for d in dims}
        base = self._base_of(tables, [d.table for d in dims], plan) or dims[0].table
        reach = self._reach(base)
        if not tables <= reach:
            plan.reviews.append(f"no table relates {', '.join(sorted(tables))}: the columns of "
                                f"{', '.join(sorted(tables - reach))} are left out")
            dims = [d for d in dims if d.table in reach]
            sorts = [s for s in sorts if s.kind != "dim" or s.target in dims]
        al = _Aliases()
        al(base)
        rnd = self._renderer(al)
        flt = [f for f in filters if {c.table for c in cols_in(f.ir)} <= reach]
        cols, keys = [], []
        for d in dims:
            cols.append(column(d.column, al(d.table)))
            if d.sort_by:
                cols.append(column(d.sort_by, al(d.table)))
        cols += [exp.alias_(rnd.r(m.ir), m.out) for m in values]
        needed = (tables | {c.table for f in flt for c in cols_in(f.ir)}) & reach
        sel = self._from(exp.select(*cols).distinct(), base, needed, al, plan)
        where = self._and([rnd.r(f.ir) for f in flt])
        if where is not None:
            sel = sel.where(where)
        order = self._order(sorts, lambda d, sort_key=False: column(d.sort_by if sort_key and d.sort_by else d.column,
                                                                     al(d.table)), lambda m: None)
        if not order:
            order = [self.ordered(column(d.sort_by or d.column, al(d.table))) for d in dims]
        sel = sel.order_by(*order)
        plan.form = "distinct"
        plan.sql = sel.sql(dialect=self.dialect, pretty=True)
        return plan

    # ---- measures without aggregates (constants, filter-independent values) -------------------------------
    def _constant(self, dims, measures, filters, sorts, plan: QueryPlan) -> QueryPlan:
        al = _Aliases()
        rnd = self._renderer(al)
        cols = [exp.alias_(rnd.r(m.ir), m.out) for m in measures]
        sel = exp.select(*cols)
        if dims:
            tables = {d.table for d in dims}
            base = next((t for t in [d.table for d in dims] if tables <= self._reach(t)), None)
            bases = [base] if base else list(dict.fromkeys(d.table for d in dims))
            bases = [b for b in bases if not any(b != o and b in self._reach(o) for o in bases)]
            sel = exp.select(*[column(d.column, al(d.table)) for d in dims], *cols).distinct()
            for i, b in enumerate(bases):
                mine = tables & self._reach(b)
                tables = tables - mine
                if i == 0:
                    al(b)
                    sel = self._from(sel, b, mine, al, plan)
                    continue
                sel = sel.join(table_ref(self.naming.view(b), al(b)), join_type="cross")
                for child, ccol, parent, pcol in self.graph.join_edges(b, mine):
                    on = exp.EQ(this=column(ccol, al(child)), expression=column(pcol, al(parent)))
                    sel = sel.join(table_ref(self.naming.view(parent), al(parent)), on=on, join_type="left")
                plan.tables.append(b)
            reach = set().union(*[self._reach(b) for b in bases])
            for f in filters:
                if {c.table for c in cols_in(f.ir)} <= {d.table for d in dims}:
                    sel = sel.where(rnd.r(f.ir))
                elif {c.table for c in cols_in(f.ir)} & reach:
                    self._review(plan, f"filter {f.text} is not applied to the list of {', '.join(bases)} values")
            if len(bases) > 1:
                plan.notes.append("The columns come from tables that are not related (" + ", ".join(bases) + "): the SQL "
                                  "lists every combination, as Power BI does for a value that is never blank.")
        plan.form = "constant"
        plan.sql = sel.sql(dialect=self.dialect, pretty=True)
        return plan


def _row_columns(a: Agg) -> set:
    """Columns read on the rows being aggregated (values of the visual are computed elsewhere)."""
    return row_cols(a.arg) | (row_cols(a.pred) if a.pred is not None else set())


def _same(a: exp.Expression, b: exp.Expression, dialect: str = "tsql") -> exp.Expression:
    """a = b, with NULL equal to NULL (the blank group). A null-safe equality (Spark / DuckDB IS NOT DISTINCT FROM,
    SQLite IS) where the engine has one: it stays a hash / index join, where `a = b OR (a IS NULL AND b IS NULL)`
    compares every pair of groups (tens of thousands of groups do not finish). T-SQL before 2022 has none."""
    if dialect != "tsql":
        return exp.NullSafeEQ(this=a, expression=b)
    both = exp.And(this=exp.Is(this=a.copy(), expression=exp.Null()), expression=exp.Is(this=b.copy(), expression=exp.Null()))
    return exp.Paren(this=exp.Or(this=exp.EQ(this=a, expression=b), expression=exp.Paren(this=both)))


def _has_fixed_value(n, drops=None) -> bool:
    """A value outside the aggregates that does not come from the group's own rows: filter-independent, or a total at
    a coarser grain. `drops(total)`: does the window leave out one of the visual's dimensions? A window that keeps
    them all is just the group's own value."""
    if isinstance(n, Agg):
        return False
    if windowable_total(n) and drops is not None:
        return drops(n)
    return isinstance(n, Scalar) or isinstance(n, Total) or any(_has_fixed_value(c, drops) for c in children(n))


def _window_totals(n) -> list:
    """Totals at a coarser grain the visual's query computes as a window (not those inside an aggregate's filter, which
    are flagged for review, nor those inside a filter-independent value)."""
    if windowable_total(n):
        return [n]
    if isinstance(n, (Agg, Scalar)) or (isinstance(n, Total) and n.independent):
        return []
    return [t for c in children(n) for t in _window_totals(c)]


def _blank_without_rows(n) -> bool:
    """Is the measure BLANK for a group without rows?"""
    if isinstance(n, (Agg, Null, Review)):
        return True
    if isinstance(n, SafeDiv):
        return _blank_without_rows(n.num) or (_blank_without_rows(n.den) and n.alt is None)
    if isinstance(n, BlankArith):
        return _blank_without_rows(n.left) and _blank_without_rows(n.right)
    if isinstance(n, Bin) and n.op == "*":
        return _blank_without_rows(n.left) or _blank_without_rows(n.right)
    if isinstance(n, Un) and n.op == "NEG":
        return _blank_without_rows(n.x)
    if isinstance(n, Case):
        return all(_blank_without_rows(v) for _, v in n.whens) and (n.default is None or _blank_without_rows(n.default))
    if isinstance(n, Fn) and n.name in ("COALESCE", "CONCAT"):
        return all(_blank_without_rows(a) for a in n.args)
    if isinstance(n, Fn) and n.name in ("ROUND", "ABS", "FLOOR", "CEIL", "NUMFMT", "TOSTRING"):
        return _blank_without_rows(n.args[0])
    return False


def _hide_blank_rows(measures) -> bool:
    """Power BI hides a group when every measure is blank; a measure that is not translated (NULL) proves nothing."""
    return all(can_be_null(m.ir) for m in measures) and not any(reviews_in(m.ir) for m in measures)


def can_be_null(n) -> bool:
    """Can this measure be NULL for a group that has rows? (COUNT and COALESCE-based results cannot.)"""
    if isinstance(n, Lit):
        return n.value is None
    if isinstance(n, (Null, Review, SafeDiv)):
        return True
    if isinstance(n, Agg):
        return n.func != "COUNT"
    if isinstance(n, BlankArith):
        return False
    if isinstance(n, Fn):
        if n.name == "COALESCE":
            return all(can_be_null(a) for a in n.args)
        return any(can_be_null(a) for a in n.args)
    if isinstance(n, Bin):
        return can_be_null(n.left) or can_be_null(n.right)
    if isinstance(n, Un):
        return can_be_null(n.x)
    if isinstance(n, Case):
        return n.default is None or isinstance(n.default, Null) or any(can_be_null(v) for _, v in n.whens) \
            or can_be_null(n.default)
    if isinstance(n, Scalar):
        return can_be_null(n.expr)
    return True


def _or(conds: list):
    out = None
    for c in conds:
        out = c if out is None else exp.Or(this=out, expression=c)
    return out
