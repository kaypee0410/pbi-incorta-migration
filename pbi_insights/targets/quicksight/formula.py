# [DRAFT – NOT VERIFIED]
"""QuickSight calculated-field drafts from the shared IR walker (analyze/formulas.py). Not registered; check each formula in
QuickSight before relying on it."""
from __future__ import annotations

from ...analyze.formulas import ToolFormula, draft


class QuickSightFormula(ToolFormula):
    agg_names = {"SUM": "sum", "AVG": "avg", "MIN": "min", "MAX": "max", "COUNT": "count", "MEDIAN": "median"}

    def __init__(self, tool: str = "quicksight", **kw):
        super().__init__(tool, **kw)


def formula(ir) -> str:
    """A measure's QuickSight calculated-field draft, or why there is none."""
    return draft(QuickSightFormula(), ir)
