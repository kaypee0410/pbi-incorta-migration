# [DRAFT – NOT VERIFIED]
"""Tableau calculated-field drafts from the shared IR walker (analyze/formulas.py). Not registered; check each formula in
Tableau before relying on it."""
from __future__ import annotations

from ...analyze.formulas import ToolFormula, _Unsupported, draft, time_format
from ...analyze.ir import Agg, BlankArith, Case, Fn, IsNull, Null, Rank, Scalar, Star, Total


class TableauFormula(ToolFormula):
    agg_names = {"SUM": "SUM", "AVG": "AVG", "MIN": "MIN", "MAX": "MAX", "COUNT": "COUNT", "MEDIAN": "MEDIAN"}

    true, false = "TRUE", "FALSE"

    def __init__(self, tool: str = "tableau", **kw):
        super().__init__(tool, **kw)

    def col_text(self, c) -> str:
        return f"[{c.column}]"

    def blank_arith(self, n: BlankArith) -> str:
        a, b = self.r(n.left), self.r(n.right)
        return f"(ZN({a}) {n.op} ZN({b}))"

    def is_null(self, n: IsNull) -> str:
        return f"ISNULL({self.r(n.x)})"

    def in_list_text(self, x: str, vals: str) -> str:
        return f"{x} IN ({vals})"

    def scalar(self, n: Scalar) -> str:
        return "{FIXED : " + self.r(n.expr) + "}"

    def case_text(self, n: Case, default) -> str:
        parts = [f"IF {self.r(c)} THEN {self.r(v)}" if i == 0 else f"ELSEIF {self.r(c)} THEN {self.r(v)}"
                 for i, (c, v) in enumerate(n.whens)]
        if not isinstance(default, Null):
            parts.append(f"ELSE {self.r(default)}")
        return " ".join(parts) + " END"

    def agg_text(self, a: Agg, name: str) -> str:
        if isinstance(a.arg, Star):
            key = f"[{a.table} (Count)]"
            pred = f" where {self.r(a.pred)}" if a.pred is not None else ""
            return f"SUM({key})" + pred
        x = self.r(a.arg)
        if a.pred is not None:
            x = f"IF {self.r(a.pred)} THEN {x} END"
        return f"COUNTD({x})" if a.distinct else f"{name}({x})"

    def total(self, n: Total) -> str:
        if n.columns and not n.tables:
            return "{EXCLUDE " + ", ".join(self.col(c) for c in n.columns) + " : " + self.r(n.expr) + "}"
        raise _Unsupported()

    def rank(self, n: Rank) -> str:
        inner = self.r(n.expr)
        return f"{'RANK_DENSE' if n.dense else 'RANK'}({inner}, '{'desc' if n.desc else 'asc'}')"

    def fn_text(self, n: Fn, a: list[str]) -> str:
        name = n.name
        if name == "COALESCE":
            return f"ZN({a[0]})" if len(a) == 2 and a[1] == "0" else f"IFNULL({a[0]}, {a[1]})"
        if name == "CONCAT":
            return " + ".join(a)
        if name in ("YEAR", "MONTH", "DAY", "QUARTER"):
            return f"{name}({a[0]})" if name != "QUARTER" else f"DATEPART('quarter', {a[0]})"
        if name == "TIMEFMT":
            fmt, java = time_format(n)
            if fmt == "%b":
                return f"LEFT(DATENAME('month', {a[0]}), 3)"
            if fmt == "%B":
                return f"DATENAME('month', {a[0]})"
            return f"DATENAME('{java}', {a[0]})"
        if name == "ROUND":
            return f"ROUND({', '.join(a)})"
        if name in ("ABS", "FLOOR", "CEIL", "SQRT", "UPPER", "LOWER", "TRIM", "LENGTH", "LEFT", "RIGHT"):
            fname = {"LENGTH": "LEN", "CEIL": "CEILING"}.get(name, name)
            return f"{fname}({', '.join(a)})"
        if name.startswith("LIKE_"):
            fn = {"LIKE_CONTAINS": "CONTAINS", "LIKE_STARTS": "STARTSWITH", "LIKE_ENDS": "ENDSWITH"}[name]
            return f"{fn}({a[0]}, {a[1]})"
        raise _Unsupported()


def formula(ir) -> str:
    """A measure's Tableau calculated-field draft, or why there is none."""
    return draft(TableauFormula(), ir)
