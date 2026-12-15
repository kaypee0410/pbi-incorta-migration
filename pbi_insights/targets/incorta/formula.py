"""Incorta formula drafts: the shared IR walker (analyze/formulas.py) with Incorta's library data: aggregate function
names (library/functions.yaml), datePart strings (date_parts) and the documented conversion functions."""
from __future__ import annotations

from ...analyze.formulas import IR_AGG_DAX, ToolFormula, draft
from ...analyze.ir import Col, Lit, TimeShift
from ...library import lib

AGG_NAMES = {f: lib().incorta_function(d) for f, d in IR_AGG_DAX.items()}     # library/functions.yaml


def incorta_date_part(n: TimeShift) -> str:
    """ago() / toDate()'s datePart: the library's Incorta string for the period (period_to_date date_parts: MONTH,
    QUARTER, YEAR), FISCAL YEAR when the DAX gives a fiscal year-end. The engine keeps "Month" / "Quarter" / "Year"."""
    parts = lib().date_parts()["incorta"]
    return parts["Fiscal"] if n.year_end else parts.get(n.part, n.part)


class IncortaFormula(ToolFormula):
    agg_names = AGG_NAMES

    def __init__(self, tool: str = "incorta", **kw):
        super().__init__(tool, **kw)

    def date_part(self, n: TimeShift) -> str:
        return incorta_date_part(n)

    def _pv_typed(self, ref: str, col: Col, alt) -> str:
        """One typed variable per column (the dashboard filter's type): where the formula uses it as another type
        (SELECTEDVALUE's alternate is a number on a text column, say) convert it with Incorta's documented conversion
        functions (incorta_capabilities.yaml conversion_functions): a text variable read as a whole number is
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
