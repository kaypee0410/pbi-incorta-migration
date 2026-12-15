# [DRAFT – NOT VERIFIED]
"""QuickSight calculated-field drafts from the shared IR walker (analyze/formulas.py). Not registered; check each formula in
QuickSight before relying on it."""
from __future__ import annotations

from ...analyze.formulas import ToolFormula, draft
from ...analyze.ir import Agg, BlankArith, Case, Fn, Rank, SafeDiv, Star


class QuickSightFormula(ToolFormula):
    agg_names = {"SUM": "sum", "AVG": "avg", "MIN": "min", "MAX": "max", "COUNT": "count", "MEDIAN": "median"}

    def __init__(self, tool: str = "quicksight", **kw):
        super().__init__(tool, **kw)

    def col_text(self, c) -> str:
        return "{" + c.column + "}"

    def div_text(self, n: SafeDiv, a: str, b: str, alt: str) -> str:
        return f"ifelse({b} <> 0, {a} / {b}, {alt})"

    def blank_arith(self, n: BlankArith) -> str:
        a, b = self.r(n.left), self.r(n.right)
        return f"(coalesce({a}, 0) {n.op} coalesce({b}, 0))"

    def in_list_text(self, x: str, vals: str) -> str:
        return f"in({x}, [{vals}])"

    def case_text(self, n: Case, default) -> str:
        args = [x for c, v in n.whens for x in (self.r(c), self.r(v))]
        return f"ifelse({', '.join(args)}, {self.r(default)})"

    def agg_text(self, a: Agg, name: str) -> str:
        if isinstance(a.arg, Star):
            key = "{" + f"{a.table} key" + "}"
            pred = f" where {self.r(a.pred)}" if a.pred is not None else ""
            return f"count({key})" + pred
        x = self.r(a.arg)
        if a.distinct:
            return f"distinct_countIf({x}, {self.r(a.pred)})" if a.pred is not None else f"distinct_count({x})"
        if a.pred is not None:
            return f"{name}If({x}, {self.r(a.pred)})"
        return f"{name}({x})"

    def rank(self, n: Rank) -> str:
        inner = self.r(n.expr)
        return f"{'denseRank' if n.dense else 'rank'}([{inner} {'DESC' if n.desc else 'ASC'}])"

    def fn_text(self, n: Fn, a: list[str]) -> str:
        if n.name == "COALESCE":
            return f"coalesce({', '.join(a)})"
        if n.name in ("YEAR", "MONTH", "DAY", "QUARTER"):
            part = {"YEAR": "YYYY", "MONTH": "MM", "DAY": "DD", "QUARTER": "Q"}[n.name]
            return f"extract('{part}', {a[0]})"
        return super().fn_text(n, a)


def formula(ir) -> str:
    """A measure's QuickSight calculated-field draft, or why there is none."""
    return draft(QuickSightFormula(), ir)
