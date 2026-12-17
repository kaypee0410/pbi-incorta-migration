"""Incorta formula drafts: the shared IR walker (analyze/formulas.py) with Incorta's syntax and library data: aggregate
function names (library/functions.yaml), datePart strings (date_parts) and the documented conversion functions.

Incorta specifics (docs.incorta.com, built-in functions): strings in double quotes, `!=`, `and()` / `or()`,
`lookup(result, key field, key value, ..., default)`, time series as an extra aggregation argument
(`sum(x, ago(date, 1, "Month"))`, `sum(x, toDate(date, "Year"))`), level-based measures
(`sum(x, groupBy(dim, ...))`) and `rank()` / `denseRank(groupBy(...), orderBy(agg, true|false))`.
"""
from __future__ import annotations

from ...analyze.formulas import IR_AGG_DAX, ToolFormula, _unparen, _Unsupported, draft, time_format
from ...analyze.ir import (Agg, BlankArith, Bin, CalendarCount, Case, Col, Fn, Lit, Lookup, Null, Rank, SafeDiv, Star,
                           TimeShift, Total, Un, ptd_ready)
from ...library import lib
from .capabilities import gaps

AGG_NAMES = {f: lib().incorta_function(d) for f, d in IR_AGG_DAX.items()}     # library/functions.yaml


def incorta_date_part(n: TimeShift) -> str:
    """ago() / toDate()'s datePart: the library's Incorta string for the period (period_to_date date_parts: MONTH,
    QUARTER, YEAR), FISCAL YEAR when the DAX gives a fiscal year-end. The engine keeps "Month" / "Quarter" / "Year"."""
    parts = lib().date_parts()["incorta"]
    return parts["Fiscal"] if n.year_end else parts.get(n.part, n.part)


class IncortaFormula(ToolFormula):
    agg_names = AGG_NAMES
    null = "null"

    def __init__(self, tool: str = "incorta", **kw):
        super().__init__(tool, **kw)

    def string(self, v) -> str:
        return '"' + str(v).replace("\\", "\\\\").replace('"', '\\"') + '"'

    @staticmethod
    def _flatten(n, op) -> list:
        if isinstance(n, Bin) and n.op == op:
            return IncortaFormula._flatten(n.left, op) + IncortaFormula._flatten(n.right, op)
        return [n]

    def bin(self, n: Bin) -> str:
        op = n.op
        if op in ("AND", "OR"):
            parts = self._flatten(n, op)
            return f"{op.lower()}({', '.join(_unparen(self.r(x)) for x in parts)})"
        if op in ("=", "<>") and isinstance(n.left, Fn) and n.left.name == "COALESCE" \
                and isinstance(n.right, Lit) and len(n.left.args) == 2 and isinstance(n.left.args[1], Lit) \
                and n.left.args[1].value == n.right.value and not isinstance(n.left.args[0], Lookup):
            x, v = self.r(n.left.args[0]), self.lit(n.right.value)
            return f"or(isNull({x}), {x} = {v})" if op == "=" else f"and(not(isNull({x})), {x} != {v})"
        if op == "<>":
            op = "!="
        return f"({self.r(n.left)} {op} {self.r(n.right)})"

    def un(self, n: Un) -> str:
        if n.op == "NEG":
            return super().un(n)
        return f"not({self.r(n.x)})"

    def div_text(self, n: SafeDiv, a: str, b: str, alt: str) -> str:
        zero = _unparen(self.r(Bin("=", Fn("COALESCE", (n.den, Lit(0))), Lit(0))))   # DAX: blank or 0 below the line
        return f"if({zero}, {alt}, {a} / {b})"                                       # -> the alternate (blank)

    def blank_arith(self, n: BlankArith) -> str:
        a, b = (self.r(x) if isinstance(x, Lit) else self.r(Fn("COALESCE", (x, Lit(0))))   # DAX: a blank side of + / -
                for x in (n.left, n.right))                                         # counts as 0; a constant is never blank
        return f"({a} {n.op} {b})"

    def case_text(self, n: Case, default) -> str:
        conds = [_unparen(self.r(c)) for c, _v in n.whens]
        if len(n.whens) > 1 and self.pv and all(any(ref in c for ref in self.pv.values()) for c in conds):
            # a parameter table switching measures (selector case iii): case(<PV> = v1, m1, <PV> = v2, m2, else)
            args = [x for c, (_w, v) in zip(conds, n.whens) for x in (c, self.r(v))]
            return f"case({', '.join(args + [self.r(default)])})"
        out = self.r(default)
        for c, v in zip(reversed(conds), [v for _c, v in reversed(n.whens)]):
            out = f"if({c}, {self.r(v)}, {out})"
        return out

    def agg_text(self, a: Agg, name: str) -> str:
        extra = "".join(f", {m}" for m in self.mods)
        if isinstance(a.arg, Star):
            if a.pred is not None:
                return f"sum(if({self.r(a.pred)}, 1, 0){extra})"
            key = self.key_of(a.table) if self.key_of else None
            return f"count({key or a.table + '.<key column>'}{extra})"
        x = self.r(a.arg)
        p = _unparen(self.r(a.pred)) if a.pred is not None else None
        if a.distinct:
            if p is not None:
                return f"distinct(if({p}, {x}, null){extra})"
            return f"distinct({x}{extra})"
        if p is not None:
            if a.func == "SUM":
                return f"sum(if({p}, {x}, 0){extra})"
            if a.func == "COUNT":
                return f"sum(if({p}, 1, 0){extra})"
            return f"{name}(if({p}, {x}, null){extra})"
        return f"{name}({x}{extra})"

    def calendar_count(self, n: CalendarCount) -> str:
        if self.mods:                               # a column of the date table's MV, not a fact aggregate
            raise _Unsupported()
        self.used.add("calendar")
        return f"max({self.col(Col(n.table, n.key))})"

    def lookup(self, n: Lookup) -> str:
        self.used.add("lookup")
        args = [self.col(n.result)]
        for k, v in n.keys:
            args += [self.col(k), self.r(v)]
        if n.default is not None and not isinstance(n.default, Null):
            args.append(self.r(n.default))
        return f"lookup({', '.join(args)})"

    def time_shift(self, n: TimeShift) -> str:
        """The shift as an extra argument of every aggregate of its expression (library time_shift / period_to_date):
        ago(<date>, <rollBack>, "<DATEPART>"), toDate(<date>, "<DATEPART>"). A shift inside a shift by the same period
        adds up (one ago()); a translated period to date inside a shift is ago(toDate(<date>, ...), <rollBack>, ...)."""
        if n.kind == "ago" and gaps(n):          # a day shift, a shift by another period inside: no ago() form
            raise _Unsupported()
        d = self.col(n.date)
        outer = self._ago
        if n.kind == "ago":
            self.used.add("ago")
            part = self.date_part(n)
            if outer is not None and outer[0] == d and outer[2] == part:     # ago of ago: one move by the sum
                at, rollback = outer[3], outer[1] + n.n
                self.mods[at] = f'ago({d}, {rollback}, "{part}")'
            else:
                at, rollback = len(self.mods), n.n
                self.mods.append(f'ago({d}, {rollback}, "{part}")')
            self._ago = (d, rollback, part, at)
            try:
                return self.r(n.expr)
            finally:
                self._ago = outer
                if outer is not None and at == outer[3]:
                    self.mods[at] = f'ago({d}, {outer[1]}, "{outer[2]}")'
                else:
                    self.mods.pop()
        self.used.add("toDate")
        to_date = f'toDate({d}, "{self.date_part(n)}")'
        if outer is not None and outer[0] == d and ptd_ready(n) and outer[3] == len(self.mods) - 1:
            self.mods[outer[3]] = f'ago({to_date}, {outer[1]}, "{outer[2]}")'      # the period to date, moved
            self._ago = None
            try:
                return self.r(n.expr)
            finally:
                self._ago = outer
                self.mods[outer[3]] = f'ago({d}, {outer[1]}, "{outer[2]}")'
        self.mods.append(to_date)
        try:
            out = self.r(n.expr)
        finally:
            self.mods.pop()
        if n.n:                                      # through the previous month-end: at month grain, the period to
            self.used.add("toDate_lag")              # date less the month itself (0, not blank, in its first month)
            return f"({out} - {self.r(n.expr)})"
        return out

    def total(self, n: Total) -> str:
        self.used.add("groupBy")
        dims = self.level_dims(n) if callable(self.level_dims) else (self.level_dims or [])
        self.mods.append(f"groupBy({', '.join(dims)})")
        try:
            return self.r(n.expr)
        finally:
            self.mods.pop()

    def rank(self, n: Rank) -> str:
        inner = self.r(n.expr)
        self.used.add("rank")
        dims = self.rank_dims(n) if callable(self.rank_dims) else (self.rank_dims or [])
        fn = "denseRank" if n.dense else "rank"
        return f"{fn}(groupBy({', '.join(dims)}), orderBy({inner}, {'false' if n.desc else 'true'}))"

    def fn(self, n: Fn) -> str:
        if n.name == "COALESCE" and isinstance(n.args[0], Lookup) and n.args[0].default is None:
            return self.lookup(Lookup(n.args[0].result, n.args[0].keys, n.args[1]))
        return super().fn(n)

    def fn_text(self, n: Fn, a: list[str]) -> str:
        if n.name == "CONCAT":
            def needs_cast(arg):
                if isinstance(arg, Lit):
                    return not isinstance(arg.value, str)
                if isinstance(arg, Col):
                    return bool(self.typer) and self.typer(arg.table, arg.column) not in ("string", None)
                return True
            parts = [f"string({x})" if needs_cast(arg) else x for arg, x in zip(n.args, a)]
            return f"concat({', '.join(parts)})"
        if n.name == "TIMEFMT":
            return f'formatDate({a[0]}, "{time_format(n)[1]}")'
        if n.name in ("TOSTRING", "NUMFMT"):
            return f"string({a[0]})"
        return super().fn_text(n, a)

    def date_part(self, n: TimeShift) -> str:
        return incorta_date_part(n)

    def _pv_typed(self, ref: str, col: Col, alt) -> str:
        """One typed variable per column (the dashboard filter's type): where the formula uses it as another type
        (SELECTEDVALUE's alternate is a number on a text column, say) convert it with Incorta's documented conversion
        functions (targets/incorta/capabilities.yaml conversion_functions): a text variable read as a whole number is
        long(double($pv)), as a decimal double($pv); a whole-number variable read as text string($pv). No documented
        form (a decimal or date read as text, a date read as a number): the variable as is, marked pv_convert_missing."""
        if not isinstance(alt, Lit) or isinstance(alt.value, bool) or self.typer is None:
            return ref
        want = "number" if isinstance(alt.value, (int, float)) else "string" if isinstance(alt.value, str) else None
        typ = str(self.typer(col.table, col.column) or "string")
        have = "long" if typ in ("long", "int", "bigint") else "double" if typ in ("double", "decimal") else             "date" if typ in ("date", "timestamp") else "string"
        if want is None or want == have or (want == "number" and have in ("long", "double")):
            return ref
        key = {("string", "number"): "string_as_long" if isinstance(alt.value, int) else "string_as_double",
               ("long", "string"): "long_as_string"}.get((have, want))
        out = lib().convert(key, ref) if key else None
        if out is None:
            self.used.add("pv_convert_missing")
            return ref
        self.used.add(f"pv_convert:{lib().convert(key, '')}")
        return out


def formula(ir) -> str:
    """A measure's Incorta formula draft (no insight context), or why there is none."""
    return draft(IncortaFormula(), ir)
