"""Draft calculated-field formulas, rendered from the same IR as the SQL: the shared walker of every target's formulas.

These are starting points (labelled 'draft' in the workbook): names, quoting and null handling differ by
tool version, so check each in the tool before relying on it. Each target's subclass, its syntax and its library data
(function names, date parts, conversions) are in pbi_insights/targets/<tool>/formula.py; this walker reads no library
data and names no tool.
"""
from __future__ import annotations

from .ir import (Agg, BlankArith, Bin, CalendarCount, Case, Col, Fn, InList, IsNull, Lit, Lookup, Null, Rank, SafeDiv,
                 Scalar, TimeShift, Total, Un, context_values, walk)

IR_AGG_DAX = {"SUM": "SUM", "AVG": "AVERAGE", "MIN": "MIN", "MAX": "MAX", "COUNT": "COUNT", "MEDIAN": "MEDIAN"}
MAX_LEN = 700


class _Unsupported(Exception):
    pass


def _unparen(s: str) -> str:
    """'(a = b)' → 'a = b' when the outer parentheses wrap the whole text."""
    if not (s.startswith("(") and s.endswith(")")):
        return s
    depth, q = 0, None
    for i, ch in enumerate(s):
        if q:
            if ch == q and s[i - 1] != "\\":
                q = None
            continue
        if ch in "\"'`":
            q = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0 and i < len(s) - 1:
                return s
    return s[1:-1]


def _is_one_value_guard(cond) -> bool:
    """HASONEVALUE(col) → COUNT(DISTINCT col) = 1: Power BI's way of hiding a value on total rows."""
    return (isinstance(cond, Bin) and cond.op == "=" and isinstance(cond.left, Agg) and cond.left.distinct
            and cond.left.func == "COUNT" and isinstance(cond.right, Lit) and cond.right.value == 1)


class ToolFormula:
    """IR → one tool's formula text: the shared walker. A target's subclass (pbi_insights/targets/<tool>/formula.py)
    writes the tool's syntax through the hooks: `agg_names` (IR aggregate -> the tool's function), `null`, `true`,
    `false`, `col_text`, `string`, `bin`, `un`, `div_text`, `blank_arith`, `is_null`, `in_list_text`, `scalar`,
    `case_text`, `agg_text`, `fn_text`, `lookup`, `time_shift`, `total`, `rank`, `calendar_count`, `date_part` and
    `_pv_typed`. A hook it leaves alone is the generic form below, or not expressible (_Unsupported).

    `namer(table, column)` decides how a column is written (a target's qualified name); `key_of(table)` names the
    column counted for COUNTROWS; `level_dims` / `rank_dims` are the insight's grouping columns used in level-based
    totals and ranks (empty: no columns)."""

    agg_names: dict = {}
    null, true, false = "NULL", "true", "false"

    def __init__(self, tool: str, namer=None, key_of=None, level_dims=None, rank_dims=None, typer=None, pv=None,
                 scope=None, reads=None):
        self.tool = tool
        self.pv = pv or {}                 # (table, column) -> how the formula reads its presentation variable
        self.scope = scope                 # the insight's grouping columns {(table, column)}: ISINSCOPE known; None: not
        self.reads = reads or {}           # repr(IR of an mv measure) -> its formula on its MV's parts (mv_read)
        self.typer = typer                 # (table, column) -> "string" / "long" / ... for casts in concat()
        self.namer = namer
        self.key_of = key_of
        self.level_dims = level_dims
        self.rank_dims = rank_dims
        self.mods: list[str] = []          # extra aggregation arguments (time series, levels)
        self._ago = None                   # the enclosing period shift: (date, rollBack, datePart, its index in mods)
        self.used: set[str] = set()        # features the formula uses (a target's names: ago, toDate, groupBy, ...)

    # ---- leaves -------------------------------------------------------------------------------------------
    def col(self, c) -> str:
        if self.namer:
            return self.namer(c.table, c.column)
        return self.col_text(c)

    def col_text(self, c) -> str:
        return f"{c.table}.{c.column}" if " " not in c.column else f"{c.table}.`{c.column}`"

    def lit(self, v) -> str:
        if v is None:
            return self.null
        if isinstance(v, bool):
            return self.true if v else self.false
        if isinstance(v, (int, float)):
            return str(int(v)) if isinstance(v, float) and v.is_integer() else str(v)
        return self.string(v)

    def string(self, v) -> str:
        return "'" + str(v).replace("'", "\\'") + "'"

    # ---- tree ---------------------------------------------------------------------------------------------
    def r(self, n) -> str:
        if self.reads and repr(n) in self.reads:    # an mv measure: read from its MV (mv_read)
            self.used.add("mv_read")
            return self.reads[repr(n)]
        if isinstance(n, Col):
            return self.col(n)
        if isinstance(n, Lit):
            return self.lit(n.value)
        if isinstance(n, Null):
            return self.lit(None)
        if isinstance(n, Agg):
            return self.agg(n)
        if isinstance(n, Bin):
            return self.bin(n)
        if isinstance(n, Un):
            return self.un(n)
        if isinstance(n, Case):
            return self.case(n)
        if isinstance(n, SafeDiv):
            a, b = self.r(n.num), self.r(n.den)
            alt = self.r(n.alt) if n.alt is not None else self.lit(None)
            return self.div_text(n, a, b, alt)
        if isinstance(n, BlankArith):
            return self.blank_arith(n)
        if isinstance(n, IsNull):
            return self.is_null(n)
        if isinstance(n, InList):
            vals = ", ".join(self.r(v) for v in n.values)
            return self.in_list_text(self.r(n.x), vals)
        if isinstance(n, Fn):
            return self.fn(n)
        if isinstance(n, Scalar):
            return self.scalar(n)
        if isinstance(n, Lookup):
            return self.lookup(n)
        if isinstance(n, TimeShift):
            return self.time_shift(n)
        if isinstance(n, Total):
            return self.total(n)
        if isinstance(n, Rank):
            return self.rank(n)
        if isinstance(n, CalendarCount):
            return self.calendar_count(n)
        raise _Unsupported()                        # Review, Star, CorrAgg, OuterCol and anything new

    def bin(self, n: Bin) -> str:
        return f"({self.r(n.left)} {n.op} {self.r(n.right)})"

    def un(self, n: Un) -> str:
        if n.op == "NEG":
            return f"-{self.r(n.x)}"
        return f"NOT {self.r(n.x)}"

    def div_text(self, n: SafeDiv, a: str, b: str, alt: str) -> str:
        return f"{a} / {b}"

    def blank_arith(self, n: BlankArith) -> str:
        a, b = self.r(n.left), self.r(n.right)
        return f"({a} {n.op} {b})"

    def is_null(self, n: IsNull) -> str:
        return f"isNull({self.r(n.x)})"

    def in_list_text(self, x: str, vals: str) -> str:
        return f"inList({x}, {vals})"

    def scalar(self, n: Scalar) -> str:
        return self.r(n.expr)

    def _static(self, cond):
        """True / False when the condition is known for the insight (ISINSCOPE and the insight's grouping), else None."""
        if isinstance(cond, Fn) and cond.name == "ISINSCOPE" and self.scope is not None:
            c = cond.args[0]
            return (c.table, c.column) in self.scope
        if isinstance(cond, Un) and cond.op == "NOT":
            v = self._static(cond.x)
            return None if v is None else not v
        return None

    def case(self, n: Case) -> str:
        default = n.default if n.default is not None else Null()
        whens, changed = [], False
        for c, v in n.whens:                        # ISINSCOPE known per insight: keep the branch it takes
            known = self._static(c)
            if known is None:
                whens.append((c, v))
                continue
            changed = True
            if known:
                default = v
                break
        if changed:
            return self.r(Case(tuple(whens), default)) if whens else self.r(default)
        if (len(n.whens) == 1 and isinstance(default, Null) and _is_one_value_guard(n.whens[0][0])
                and isinstance(n.whens[0][1], Rank)):
            return self.r(n.whens[0][1])            # IF(HASONEVALUE(x), RANKX(...)): hide the total row instead
        pv = self._pv_read(n)
        if pv is not None:                          # SELECTEDVALUE(c, alt) of a dashboard filter: its variable
            return pv
        return self.case_text(n, default)

    def case_text(self, n: Case, default) -> str:
        raise _Unsupported()

    def _pv_read(self, n: Case) -> str | None:
        """SELECTEDVALUE(c, alt) = case(distinct(c) = 1, max(c), alt) where c has a presentation variable here (a
        dashboard filter column the insight does not group by): the variable, whose default is alt. For a date level
        (distinct(month(c)) ...) the level of the variable."""
        if not self.pv or len(n.whens) != 1 or not _is_one_value_guard(n.whens[0][0]):
            return None
        g, v = n.whens[0][0].left.arg, n.whens[0][1]
        if not (isinstance(v, Agg) and v.func == "MAX" and not v.distinct and v.arg == g):
            return None
        if isinstance(g, Col):
            ref = self.pv.get((g.table, g.column))
            if ref is not None:
                self.used.add("pv")
                return self._pv_typed(ref, g, n.default)
            return None
        cols = [x for x in walk(g) if isinstance(x, Col)]
        if len(cols) == 1 and (cols[0].table, cols[0].column) in self.pv:
            self.used.add("pv")
            return self.r(g).replace(self.col(cols[0]), self.pv[(cols[0].table, cols[0].column)])
        return None

    def _pv_typed(self, ref: str, col: Col, alt) -> str:
        """The presentation variable as the formula reads it; a target converts its type (targets/<tool>/formula.py)."""
        return ref

    def date_part(self, n: TimeShift) -> str:
        """The period shift's datePart in the tool's words (targets/<tool>/formula.py)."""
        raise _Unsupported()

    def agg(self, a: Agg) -> str:
        if context_values(a):                              # a value of the visual inside an aggregate: no tool nests them
            raise _Unsupported()
        return self.agg_text(a, self.agg_names[a.func])

    def agg_text(self, a: Agg, name: str) -> str:
        raise _Unsupported()

    # ---- analytic constructs: a target writes the ones it has -------------------------------------------
    def lookup(self, n: Lookup) -> str:
        raise _Unsupported()

    def time_shift(self, n: TimeShift) -> str:
        raise _Unsupported()

    def total(self, n: Total) -> str:
        raise _Unsupported()

    def rank(self, n: Rank) -> str:
        raise _Unsupported()

    def calendar_count(self, n: CalendarCount) -> str:
        raise _Unsupported()

    def fn(self, n: Fn) -> str:
        if n.name == "ISINSCOPE":
            known = self._static(n)
            if known is not None:
                return self.lit(known)
            self.used.add("inscope")                # known per insight only
            return f"isInScope({self.r(n.args[0])})"
        return self.fn_text(n, [self.r(x) for x in n.args])

    def fn_text(self, n: Fn, a: list[str]) -> str:
        name = n.name
        if name == "COALESCE":
            return f"if(isNull({a[0]}), {a[1]}, {a[0]})"
        if name == "CONCAT":
            return f"concat({', '.join(a)})"
        if name in ("YEAR", "MONTH", "DAY", "QUARTER"):
            return f"{name.lower()}({a[0]})"
        if name == "TIMEFMT":
            return f"formatDate({a[0]}, '{time_format(n)[1]}')"
        if name == "ROUND":
            return f"round({', '.join(a)})"
        if name in ("ABS", "FLOOR", "CEIL", "SQRT", "UPPER", "LOWER", "TRIM", "LENGTH", "LEFT", "RIGHT"):
            fname = {"LENGTH": "strlen", "CEIL": "ceil"}.get(name, name)
            return f"{fname.lower()}({', '.join(a)})"
        if name.startswith("LIKE_"):
            fn = {"LIKE_CONTAINS": "contains", "LIKE_STARTS": "startsWith", "LIKE_ENDS": "endsWith"}[name]
            return f"{fn}({a[0]}, {a[1]})"
        raise _Unsupported()


def time_format(n: Fn) -> tuple[str, str]:
    """TIMEFMT's strftime format and the same in Java's pattern letters."""
    fmt = n.args[1].value if isinstance(n.args[1], Lit) else ""
    java = fmt.replace("%Y", "yyyy").replace("%y", "yy").replace("%B", "MMMM").replace("%b", "MMM") \
        .replace("%m", "MM").replace("%d", "dd").replace("%A", "EEEE").replace("%a", "EEE")
    return fmt, java


def draft(f: ToolFormula, ir) -> str:
    """One tool's formula draft of a measure's IR, or why there is none."""
    try:
        text = f.r(ir) if ir is not None else ""
        return text if len(text) <= MAX_LEN else "(long expression: build from the SQL)"
    except _Unsupported:
        return "(not expressible as a simple calculated field: use the SQL)"
    except Exception:  # noqa: BLE001
        return "(see the SQL)"
