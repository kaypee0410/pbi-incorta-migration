# [DRAFT – NOT VERIFIED]
"""Tableau calculated-field drafts from the shared IR walker (analyze/formulas.py). Not registered; check each formula in
Tableau before relying on it."""
from __future__ import annotations

from ...analyze.formulas import ToolFormula, draft


class TableauFormula(ToolFormula):
    agg_names = {"SUM": "SUM", "AVG": "AVG", "MIN": "MIN", "MAX": "MAX", "COUNT": "COUNT", "MEDIAN": "MEDIAN"}

    def __init__(self, tool: str = "tableau", **kw):
        super().__init__(tool, **kw)


def formula(ir) -> str:
    """A measure's Tableau calculated-field draft, or why there is none."""
    return draft(TableauFormula(), ir)
