"""Incorta's capability checks on the neutral IR: what Incorta cannot build from a translated measure, as review
texts (library time_shift). The core translates what the DAX means; these limits are Incorta's (ago() moves one date
column by MONTH, QUARTER or YEAR)."""
from __future__ import annotations

from ...analyze.ir import SHIFT_MONTHS, TimeShift, walk
from ...library import T

DAY_SHIFT_FNS = ("DATEADD", "NEXTDAY", "PARALLELPERIOD", "PREVIOUSDAY")    # the DAX shifts that can move by day


def _day_function(functions) -> str:
    # shortcut: the IR does not keep the DAX function, so the measure's own functions name it; with none or several
    # candidates (a day shift read from another measure) the text says "a date shift"
    named = [f for f in DAY_SHIFT_FNS if f in set(functions or ())]
    return named[0] if len(named) == 1 else "a date shift"


def gaps(node, functions=()) -> list[str]:
    """Review texts for the shifts of `node` Incorta ago() cannot express: a shift by another period than month,
    quarter or year (a day shift), a shift inside a shift by another period or of another date column. `functions`:
    the DAX functions of the measure (Translation.functions), to name the day shift's function."""
    out = []
    for n in walk(node):
        if not isinstance(n, TimeShift) or n.kind != "ago":
            continue
        why = T("time_shift", "review_day", function=_day_function(functions)) if n.part not in SHIFT_MONTHS else None
        for x in walk(n.expr) if why is None else ():
            if isinstance(x, TimeShift) and x.kind == "ago" and (x.part != n.part or x.date != n.date):
                why = T("time_shift", "review_mixed", a=f"{abs(x.n)} {x.part.lower()}",
                        b=f"{abs(n.n)} {n.part.lower()}")
            elif isinstance(x, TimeShift) and x.kind == "todate" and x.date != n.date:
                why = T("time_shift", "review_mixed", a=f"{x.date.table}[{x.date.column}]",
                        b=f"{n.date.table}[{n.date.column}]")
            if why:
                break
        if why and why not in out:
            out.append(why)
    return out
