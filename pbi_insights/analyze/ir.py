"""Intermediate representation between DAX and SQL.

A translated measure is a small tree of these nodes. The important idea is `Agg`: an aggregate over
one table, carrying the CALCULATE filters that apply to it as a row-level predicate (`pred`). The
SQL generator renders it as SUM(CASE WHEN pred THEN x END), and uses `Agg.table` to work out the
grain each aggregate must be computed at (fact vs dimension), which is how fan-out is avoided.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, fields


@dataclass(frozen=True)
class Col:
    table: str
    column: str


@dataclass(frozen=True)
class Lit:
    value: object


@dataclass(frozen=True)
class Null:
    pass


@dataclass(frozen=True)
class Star:
    pass


@dataclass(frozen=True)
class Agg:
    func: str                    # SUM AVG MIN MAX COUNT MEDIAN
    arg: object                  # row-level expression or Star()
    table: str                   # table whose rows are aggregated (the grain)
    distinct: bool = False
    pred: object = None          # row-level predicate from CALCULATE / FILTER
    replaced: tuple = ()         # (table, column) names whose filters a CALCULATE replaced, the visual's own too


@dataclass(frozen=True)
class Bin:
    op: str                      # + - * / = <> < > <= >= AND OR
    left: object
    right: object


@dataclass(frozen=True)
class Un:
    op: str                      # NEG NOT
    x: object


@dataclass(frozen=True)
class Case:
    whens: tuple                 # ((condition, value), ...)
    default: object = None


@dataclass(frozen=True)
class Fn:
    name: str
    args: tuple


@dataclass(frozen=True)
class SafeDiv:
    num: object
    den: object
    alt: object = None


@dataclass(frozen=True)
class BlankArith:
    """DAX + / - where a blank operand counts as 0."""
    op: str
    left: object
    right: object


@dataclass(frozen=True)
class IsNull:
    x: object


@dataclass(frozen=True)
class InList:
    x: object
    values: tuple


@dataclass(frozen=True)
class Scalar:
    """Value computed on its own, ignoring the visual's filters (DAX ALL / FILTER(ALL(...)))."""
    expr: object
    table: str
    note: str = ""


@dataclass(frozen=True)
class Review:
    reason: str


@dataclass(frozen=True)
class OuterCol:
    """A column of the OUTER row inside a nested row context over the same table (DAX EARLIER, or a VAR
    captured before FILTER(SameTable, ...)). Only meaningful inside a CorrAgg predicate."""
    table: str
    column: str


@dataclass(frozen=True)
class CorrAgg:
    """Aggregate evaluated for each row of a calculated column (no filter context): over the whole of `table`,
    restricted by `pred`. OuterCol terms in `pred` tie the aggregated rows to the current row.

    The translator splits `pred` into `keys` (equalities inner expression = outer expression) and `inner`
    (conditions on the aggregated rows only). With the same table and same-column keys this is a window
    aggregate: AGG(CASE WHEN inner THEN arg END) OVER (PARTITION BY keys)."""
    func: str
    arg: object
    table: str
    distinct: bool = False
    pred: object = None
    keys: tuple = ()             # ((inner expression, outer expression), ...)
    inner: object = None
    host: str = ""               # table of the calculated column (the outer row)
    complex: str = ""            # why it is not a plain correlated aggregate, if it is not

    @property
    def windowable(self) -> bool:
        return not self.complex and self.table == self.host and all(same_shape(i, o) for i, o in self.keys)


@dataclass(frozen=True)
class Lookup:
    """LOOKUPVALUE(result, search1, value1, ...[, alternate])."""
    result: Col
    keys: tuple                  # ((Col search column, value expression), ...)
    default: object = None


@dataclass(frozen=True, repr=False)
class TimeShift:
    """Time intelligence: `expr` evaluated over a shifted ('ago') or period-to-date ('todate') date range.
    todate: n = months left out at the end (0, or 1: through the previous month-end). `whole`: a hand-written date
    filter (analyze/periods.py) that selects whole periods: ago - the whole period n back, exact where the insight's
    date grain is `part`; todate - through the end of the anchor's month, exact at month grain or coarser.
    `year_end`: a fiscal year-end ("6/30", month/day) of TOTALYTD / DATESYTD; None for a calendar year.
    `joins`: ((fact, ((child, child column, parent, parent column), ...)), ...) for each table the expression
    aggregates, the active relationships from it to the date table (set by the translator for TOTALxTD / DATESxTD;
    empty: no date relationship, the period to date stays a SQL gap)."""
    expr: object
    date: Col
    kind: str                    # ago | todate
    n: int = 1
    part: str = "Month"          # Day Week Month Quarter Year
    whole: bool = False
    year_end: str | None = None
    joins: tuple = field(default=(), compare=False)

    def __repr__(self) -> str:   # the dataclass repr, year_end only when set and never the joins (repr is a cache key)
        ye = f", year_end={self.year_end!r}" if self.year_end else ""
        return (f"TimeShift(expr={self.expr!r}, date={self.date!r}, kind={self.kind!r}, n={self.n!r}, "
                f"part={self.part!r}, whole={self.whole!r}{ye})")


def ptd_ready(n) -> bool:
    """A period-to-date TimeShift of TOTALxTD / DATESxTD whose aggregates reach the date table (translated)."""
    return isinstance(n, TimeShift) and n.kind == "todate" and not n.n and not n.whole and bool(n.joins)


SHIFT_MONTHS = {"Month": 1, "Quarter": 3, "Year": 12}       # the parts ago() and the shifted-dates SQL move by


def ago_ready(n) -> bool:
    """A period back / forward of DATEADD / SAMEPERIODLASTYEAR / PARALLELPERIOD / PREVIOUSxxx / NEXTxxx (library
    time_shift) whose aggregates reach the date table, by month, quarter or year (translated): Incorta ago(), the
    shifted-dates SQL. Inside it only translated shifts of the same date column (another ago_ready of the same part,
    a ptd_ready): a shift by another period or of another date column stays a SQL gap."""
    if not (isinstance(n, TimeShift) and n.kind == "ago" and not n.whole and n.part in SHIFT_MONTHS and n.joins):
        return False
    return all(x is n or (x.date == n.date and ((ago_ready(x) and x.part == n.part) or ptd_ready(x)))
               for x in walk(n) if isinstance(x, TimeShift))


@dataclass(frozen=True)
class Hidden:
    """A value carried by an IR node that the tree walks do not enter (a calendar count's own row expressions)."""
    node: object


@dataclass(frozen=True)
class CalendarCount:
    """COUNTROWS / SUMX over the date table's rows in the anchor's period, with no fact table (library
    calendar_period_count): a property of the period, computed once per date row as a column of the date table's MV
    (`label`: Days_IsWorkday_In_Month, Days_MTD ...) and read as max(<date table>.<column>). `cond` / `arg` (Hidden):
    the attribute condition and the summed expression on the date table's row (None: every row / COUNTROWS)."""
    table: str                   # the date table
    key: str                     # what the column computes, one per distinct shape (the plan names it `label`)
    label: str
    date: Col
    part: str                    # Year | Quarter | Month
    todate: bool                 # through the anchor date, else the whole period
    func: str                    # COUNT | SUM
    arg: object = None           # Hidden(row expression) for SUM
    cond: object = None          # Hidden(row predicate) or None


@dataclass(frozen=True)
class Rank:
    """RANKX over the members of `over` (the visual's other columns stay as partitions)."""
    expr: object
    over: tuple                  # (Col, ...) columns whose filters RANKX removes with ALL()
    desc: bool = True
    dense: bool = False


@dataclass(frozen=True)
class Total:
    """`expr` with the filters on whole tables / columns removed (CALCULATE + REMOVEFILTERS/ALL)."""
    expr: object
    tables: tuple = ()
    columns: tuple = ()          # (Col, ...)
    independent: str = ""        # table the value is computed on when no filter of the report can reach it
    kind: str = "ALL"            # ALL (also REMOVEFILTERS) or ALLSELECTED (keeps slicers, removes the visual's grouping)
    keep: tuple = ()             # (Col, ...) columns ALLEXCEPT keeps inside the removed tables' expanded tables


WINDOW_AGG = {"SUM": "SUM", "COUNT": "SUM", "MIN": "MIN", "MAX": "MAX"}     # aggregate -> how its group values add up
NESTED_TOTAL = ("REMOVEFILTERS / ALL: a total at a coarser grain inside an aggregate's filter needs a total CTE at the "
                "coarser grain")
_AGG_WORD = {"AVG": "AVERAGE", "MEDIAN": "MEDIAN", "COUNT": "DISTINCTCOUNT"}


def window_total_issue(t: Total) -> str:
    """"" when a total at a coarser grain (CALCULATE + ALL / REMOVEFILTERS / ALLSELECTED that does not remove every
    filter) is a window over the visual's rows: each aggregate inside is additive (SUM, COUNT, COUNTROWS, MIN, MAX),
    so its value at the coarser grain is the SUM / MIN / MAX of its values per group. Otherwise the reason it is not."""
    if t.independent:
        return ""
    for n in walk(t.expr, into_scalar=False):
        if isinstance(n, Total) and not n.independent or isinstance(n, (Review, TimeShift, Rank, CorrAgg, Lookup)):
            return ("REMOVEFILTERS / ALL: needs a total at a coarser grain around a construct a window cannot "
                    "take (window function or a separate query)")
    aggs = top_aggs(t.expr)                       # a filter-independent value inside stays its own subquery
    for a in aggs:
        if a.func not in WINDOW_AGG or a.distinct:
            word = _AGG_WORD.get(a.func, a.func) if a.func != "COUNT" or a.distinct else a.func
            return f"REMOVEFILTERS / ALL: {word} is not additive, so it needs a total CTE at the coarser grain"
        if any(isinstance(v, Agg) for v in context_values(a)):
            return ("REMOVEFILTERS / ALL: a value of the visual inside the total needs a total CTE at the coarser "
                    "grain")
    if not aggs:
        return "REMOVEFILTERS / ALL: needs a total at a coarser grain (window function or a separate query)"
    return ""


def windowable_total(n) -> bool:
    return isinstance(n, Total) and not n.independent and not window_total_issue(n)


def removal_text(t: Total) -> str:
    """What a filter removal clears, for notes and SQL comments: "Dim, Fact[c]" / "every table" / "Fact except Dim[k]"."""
    what = ", ".join(["every table" if x == "*" else x for x in t.tables] + [f"{c.table}[{c.column}]" for c in t.columns])
    if t.keep:
        what += " (keeping " + ", ".join(f"{c.table}[{c.column}]" for c in t.keep) + ")"
    return what


def is_constant(n) -> bool:
    """The same value on every row of every visual: no aggregate of the visual's rows, no column, no review, only
    literals and filter-independent values (Scalar / independent Total)."""
    if isinstance(n, Scalar) or (isinstance(n, Total) and n.independent):
        return True
    if isinstance(n, (Agg, Col, OuterCol, Review, TimeShift, Rank, CorrAgg, Lookup, Total)):
        return False
    return all(is_constant(c) for c in children(n))


IR_TYPES = (Col, Lit, Null, Star, Agg, Bin, Un, Case, Fn, SafeDiv, BlankArith, IsNull, InList, Scalar, Review,
            OuterCol, CorrAgg, Lookup, TimeShift, Rank, Total, CalendarCount)
BOOL_OPS = {"=", "<>", "<", ">", "<=", ">=", "AND", "OR"}


def children(node):
    if not isinstance(node, IR_TYPES):
        return
    for f in fields(node):
        v = getattr(node, f.name)
        if isinstance(v, IR_TYPES):
            yield v
        elif isinstance(v, tuple):
            for item in v:
                if isinstance(item, tuple):
                    for x in item:
                        if isinstance(x, IR_TYPES):
                            yield x
                elif isinstance(item, IR_TYPES):
                    yield item


def walk(node, into_scalar: bool = True):
    if not isinstance(node, IR_TYPES):
        return
    yield node
    if isinstance(node, Scalar) and not into_scalar:
        return
    for c in children(node):
        yield from walk(c, into_scalar)


def aggs_in(node, into_scalar: bool = False) -> list[Agg]:
    out = []
    for n in walk(node, into_scalar):
        if isinstance(n, Agg) and n not in out:
            out.append(n)
    return out


def top_aggs(node) -> list[Agg]:
    """Aggregates a visual computes per group: not those inside another aggregate (see context_values) nor those of
    a filter-independent value."""
    out = []

    def visit(n):
        if isinstance(n, Agg):
            if n not in out:
                out.append(n)
        elif not isinstance(n, Scalar) and not (isinstance(n, Total) and n.independent):
            for c in children(n):
                visit(c)
    visit(node)
    return out


def context_values(agg: Agg) -> list:
    """Values of the visual's filter context used row by row inside an aggregate, e.g. SELECTEDVALUE(Axis[Year]) in
    a CALCULATE filter: they are computed first, per group, and joined in. Agg, Scalar or independent Total nodes."""
    out = []

    def visit(n):
        if isinstance(n, (Agg, Scalar)) or (isinstance(n, Total) and n.independent):
            if n not in out:
                out.append(n)
        else:
            for c in children(n):
                visit(c)
    for part in (agg.arg, agg.pred):
        if part is not None:
            visit(part)
    return out


def row_cols(node) -> set:
    """Columns a row predicate tests (not those of the aggregates it compares them with)."""
    if isinstance(node, (Agg, Scalar)) or (isinstance(node, Total) and node.independent):
        return set()
    if isinstance(node, Col):
        return {node}
    out = set()
    for c in children(node) if isinstance(node, IR_TYPES) else ():
        out |= row_cols(c)
    return out


def cols_in(node) -> list[Col]:
    out = []
    for n in walk(node):
        if isinstance(n, Col) and n not in out:
            out.append(n)
    return out


def reviews_in(node) -> list[str]:
    """Reasons the generic SQL cannot be generated automatically: Review nodes, plus constructs that other
    targets (Incorta time-series, ranking and level-based functions) handle natively but plain SQL does not."""
    out = [n.reason for n in walk(node) if isinstance(n, Review)]
    for x in sql_gaps(node):
        if x not in out:
            out.append(x)
    return out


def sql_gaps(node) -> list[str]:
    out = []
    for n in walk(node):
        why = None
        if ptd_ready(n) or ago_ready(n):  # with a date relationship: the period_to_date / period_back SQL templates
            continue
        if isinstance(n, TimeShift):
            what =(f"{n.part}-to-date" + (" through the previous month-end" if n.n else "") if n.kind == "todate"
                    else f"{n.n} {n.part.lower()}{'s' if abs(n.n) != 1 else ''} back")
            why = f"time intelligence ({what}): needs a date-offset join to the date table"
        elif isinstance(n, Rank):
            why = "RANKX: needs a window function over the rows of the visual"
        elif isinstance(n, CalendarCount):
            why = (f"calendar period count ({n.label}): needs a grouped subquery on {n.table} for the period of the "
                   f"last date")
        elif isinstance(n, Fn) and n.name == "ISINSCOPE":
            why = "ISINSCOPE: true on the rows of a visual grouped by the column, false elsewhere (known per visual)"
        elif isinstance(n, Total) and not n.independent:
            why = window_total_issue(n) or None
        elif isinstance(n, Agg) and any(windowable_total(x) for p in (n.arg, n.pred) for x in walk(p)):
            why = NESTED_TOTAL
        elif isinstance(n, CorrAgg) and n.table == n.host and not n.windowable:
            why = n.complex or "per-row aggregate with a condition that is not an equality: needs a self-join"
        elif isinstance(n, CorrAgg) and n.table != n.host and (n.keys or n.complex):
            why = n.complex or f"aggregate over {n.table} for each row: needs a grouped subquery joined back"
        if why and why not in out:
            out.append(why)
    return out


def has_outer(node) -> bool:
    return any(isinstance(n, OuterCol) for n in walk(node))


def outer_to_inner(node):
    return transform(node, lambda n: Col(n.table, n.column) if isinstance(n, OuterCol) else n)


def same_shape(inner, outer) -> bool:
    """`inner = outer` compares the aggregated rows with the current row on the same expression."""
    return not has_outer(inner) and outer_to_inner(outer) == inner


def has_agg(node) -> bool:
    return any(isinstance(n, Agg) for n in walk(node))


def is_boolean(node) -> bool:
    return (isinstance(node, Bin) and node.op in BOOL_OPS) or isinstance(node, (IsNull, InList)) \
        or (isinstance(node, Un) and node.op == "NOT") or (isinstance(node, Lit) and isinstance(node.value, bool)) \
        or (isinstance(node, Fn) and (node.name.startswith("LIKE_") or node.name == "ISINSCOPE"))


def and_(a, b):
    if a is None:
        return b
    if b is None:
        return a
    return Bin("AND", a, b)


def conjuncts(pred) -> list:
    if pred is None:
        return []
    if isinstance(pred, Bin) and pred.op == "AND":
        return conjuncts(pred.left) + conjuncts(pred.right)
    return [pred]


def transform(node, fn):
    """Rebuild an IR tree bottom-up; `fn(node)` may return a replacement (or the node unchanged)."""
    if isinstance(node, tuple):
        return tuple(transform(x, fn) for x in node)
    if not isinstance(node, IR_TYPES):
        return node
    kw = {f.name: transform(getattr(node, f.name), fn) for f in fields(node)}
    return fn(type(node)(**kw))


def override(existing, new):
    """CALCULATE semantics: a new filter replaces existing filters on the same columns."""
    if new is None:
        return existing
    new_cols = row_cols(new)
    kept = [c for c in conjuncts(existing) if not row_cols(c) or not row_cols(c) <= new_cols]
    out = None
    for c in kept:
        out = and_(out, c)
    return and_(out, new)


# ---- contract JSON (pbi_insights/contracts/ir.schema.json) and shape fingerprints --------------------------------
IR_VERSION = "1"
_NODES = {cls.__name__: cls for cls in IR_TYPES + (Hidden,)}
# string fields that say what a node does, not which object it reads: the fingerprint keeps them, every other string
# (table, column, measure names, review texts, labels) and every literal becomes its type
_SHAPE_WORDS = {("Agg", "func"), ("Bin", "op"), ("Un", "op"), ("Fn", "name"), ("CorrAgg", "func"),
                ("TimeShift", "kind"), ("TimeShift", "part"), ("CalendarCount", "part"), ("CalendarCount", "func"),
                ("Total", "kind")}


def to_json(node):
    """An IR tree -> plain JSON: {"type": <node class>, <field>: <value>, ...} for every field (TimeShift.joins
    too); tuples become lists; Lit values stay JSON scalars."""
    if isinstance(node, tuple(_NODES.values())):
        return {"type": type(node).__name__, **{f.name: to_json(getattr(node, f.name)) for f in fields(node)}}
    if isinstance(node, (tuple, list)):
        return [to_json(x) for x in node]
    if node is None or isinstance(node, (str, bool, int, float)):
        return node
    raise TypeError(f"not an IR value: {type(node).__name__}")


def from_json(doc):
    """The inverse of to_json: IR fields hold tuples, never lists, so every JSON list comes back as a tuple."""
    if isinstance(doc, dict):
        cls = _NODES.get(doc.get("type"))
        if cls is None:
            raise ValueError(f"unknown IR node type: {doc.get('type')!r}")
        return cls(**{f.name: from_json(doc[f.name]) for f in fields(cls) if f.name in doc})
    if isinstance(doc, list):
        return tuple(from_json(x) for x in doc)
    return doc


def _shape(node):
    """The tree with every name and literal replaced by its type (fields that do not take part in equality, the
    TimeShift joins, are left out): what fingerprint() hashes."""
    if isinstance(node, tuple(_NODES.values())):
        kind = type(node).__name__
        if kind == "Lit":
            return [kind, type(node.value).__name__]
        return [kind] + [_shape(v) if not isinstance(v, str) or (kind, f.name) not in _SHAPE_WORDS else v
                         for f in fields(node) if f.compare for v in (getattr(node, f.name),)]
    if isinstance(node, (tuple, list)):
        return [_shape(x) for x in node]
    if isinstance(node, bool):
        return node
    return type(node).__name__


def fingerprint(node) -> str:
    """The shape fingerprint: fp1: + SHA-256 of _shape(node), the same for any names and literals, never one of
    them. It describes the DAX's shape, not the model around it: relationships (TimeShift.joins) are left out on
    purpose, so a period to date with or without a date relationship has the same fingerprint."""
    text = json.dumps(_shape(node), separators=(",", ":"))
    return "fp1:" + hashlib.sha256(text.encode("ascii")).hexdigest()
