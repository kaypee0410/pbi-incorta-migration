"""Hand-written period filters on a date (library: manual_period_to_date, date_filter_shift).

One detector on the parsed DAX, shared by the home engine (analyze/incorta_homes.py) and the translator
(analyze/dax_translate.py, which turns a match into a TimeShift), so the two never disagree.

The shapes (A = the anchor: MAX(d), SELECTEDVALUE(d[, alt]) or LASTDATE(d), or a VAR that holds one; EDATE(A, -k) moves
it k months back):

  period to date   CALCULATE(<m>, FILTER(ALL(<date table or d>), d <= U && YEAR(d) = YEAR(A)
                                  [&& QUARTER(d) = QUARTER(A) | && MONTH(d) = MONTH(A)]))
                   U = A or EOMONTH(A, 0)    -> YTD / QTD / MTD (EOMONTH(A, 0): through the end of A's month)
                   U = EOMONTH(A, -1)        -> YTD / QTD through the previous month-end (lag 1)
                   no YEAR / QUARTER / MONTH condition: a cumulative total -> None (running_total keeps it)
  date shift       YEAR(d) = YEAR(A) - n                                  -> the whole year n back
                   d >= DATE(YEAR(A), MONTH(A) - n, 1) && d <= EOMONTH(A, -n),
                   d > EOMONTH(A, -n-1) && d <= EOMONTH(A, -n)            -> the whole month n back
  Either inside FILTER(ALL / REMOVEFILTERS(<date table or d>), cond), or as CALCULATE(<m>, REMOVEFILTERS / ALL(<date
  table or d>), cond, ...). Any other condition on the date (or on another column) in the same filter: None.
"""
from __future__ import annotations

from dataclasses import dataclass

PART_MONTHS = {"Year": 12, "Quarter": 3, "Month": 1}
_PART_FN = {"YEAR": "Year", "QUARTER": "Quarter", "MONTH": "Month"}
_REMOVAL = ("ALL", "REMOVEFILTERS", "ALLNOBLANKROW")


@dataclass(frozen=True)
class PeriodSpec:
    kind: str                     # "todate" (period to date) | "ago" (a whole period back)
    date: tuple                   # (table, column)
    part: str                     # Year | Quarter | Month
    n: int = 0                    # ago: periods back; todate: months left out at the end (lag 0 or 1)
    move: int = 0                 # todate: months the anchor is moved back first (EDATE(A, -12): the previous year's)
    whole: bool = False           # see ir.TimeShift.whole
    anchor: str = "MAX"           # MAX | SELECTEDVALUE
    removal: int = 0              # id() of the ALL / REMOVEFILTERS node the shape consumes
    anchors: tuple = ()           # id() of the SELECTEDVALUE nodes it reads as the anchor (not a selector read)

    @property
    def rule(self) -> str:
        return "manual_period_to_date" if self.kind == "todate" else "date_filter_shift"


def _num(x) -> int | None:
    if not isinstance(x, tuple):
        return None
    if x[0] == "num":
        return int(x[1]) if float(x[1]).is_integer() else None
    if x[0] == "neg":
        v = _num(x[1])
        return -v if v is not None else None
    return None


def conjuncts(cond) -> list:
    if isinstance(cond, tuple) and cond and cond[0] == "bin" and str(cond[1]).upper() in ("&&", "AND"):
        return conjuncts(cond[2]) + conjuncts(cond[3])
    if isinstance(cond, tuple) and cond and cond[0] == "func" and cond[1] == "AND" and len(cond[2]) == 2:
        return conjuncts(cond[2][0]) + conjuncts(cond[2][1])
    return [cond]


class _Reader:
    def __init__(self, resolve, col_of):
        self.resolve, self.col_of = resolve, col_of
        self.date = None
        self.anchor_key = None
        self.anchor = "MAX"
        self.anchor_ids: list[int] = []

    def is_date(self, x) -> bool:
        x = self.resolve(x)
        c = self.col_of(x) if isinstance(x, tuple) and x and x[0] == "col" else None
        if not c:
            return False
        if self.date is None:
            self.date = c
        return c == self.date

    def anchor_of(self, x):
        """months back of an anchor (A or EDATE(A, -k)), or None. Every anchor of one filter reads the same column."""
        x = self.resolve(x)
        if not isinstance(x, tuple) or not x or x[0] != "func":
            return None
        if x[1] == "EDATE" and len(x[2]) == 2:
            k, inner = _num(x[2][1]), self.anchor_of(x[2][0])
            return inner - k if k is not None and k <= 0 and inner is not None else None
        if x[1] in ("MAX", "LASTDATE", "SELECTEDVALUE") and x[2] and self.is_date(x[2][0]):
            if x[1] == "SELECTEDVALUE":
                self.anchor = "SELECTEDVALUE"
                self.anchor_ids.append(id(x))
            return 0
        return None

    def eomonth(self, x):
        """EOMONTH(A', k) -> (months back of A', k), else None."""
        x = self.resolve(x)
        if isinstance(x, tuple) and x and x[0] == "func" and x[1] == "EOMONTH" and len(x[2]) == 2:
            k, back = _num(x[2][1]), self.anchor_of(x[2][0])
            if k is not None and back is not None:
                return back, k
        return None

    def part_of(self, x, of_date: bool):
        """YEAR / QUARTER / MONTH(d) (of_date) or of an anchor -> (part, months back of the anchor)."""
        x = self.resolve(x)
        if not (isinstance(x, tuple) and x and x[0] == "func" and x[1] in _PART_FN and len(x[2]) == 1):
            return None
        if of_date:
            return (_PART_FN[x[1]], 0) if self.is_date(x[2][0]) else None
        back = self.anchor_of(x[2][0])
        return (_PART_FN[x[1]], back) if back is not None else None


def _sides(c, rd: _Reader):
    """A comparison with the date (or YEAR / ... of it) on the left: (op, left kind, right)."""
    if not (isinstance(c, tuple) and c and c[0] == "bin" and c[1] in ("<=", "<", ">=", ">", "=", "==")):
        return None
    flip = {"<=": ">=", "<": ">", ">=": "<=", ">": "<", "=": "=", "==": "="}
    op, left, right = c[1], c[2], c[3]
    for a, b, o in ((left, right, op), (right, left, flip[op])):
        if rd.is_date(a):
            return o, "date", b
        p = rd.part_of(a, of_date=True)
        if p:
            return o, p[0], b
    return None


def period_filter(conds: list, resolve, col_of) -> PeriodSpec | None:
    """The conditions of one date filter (conjuncts) -> a PeriodSpec, or None (see the module doc)."""
    rd = _Reader(resolve, col_of)
    upper = lower = None
    parts: dict[str, int] = {}            # part -> months back of its anchor (an equality with the anchor's part)
    shifted: dict[str, tuple] = {}        # part -> (n, months back) of PART(d) = PART(A) - n
    for c in conds:
        s = _sides(resolve(c) if isinstance(c, tuple) and c and c[0] == "name" else c, rd)
        if s is None:
            return None
        op, kind, rhs = s
        rhs = resolve(rhs)
        if kind == "date":
            if op == "<=":
                back = rd.anchor_of(rhs)
                eom = rd.eomonth(rhs) if back is None else None
                if back is not None:
                    upper = ("anchor", back, 0)
                elif eom and eom[1] <= 0:
                    upper = ("eom", eom[0], -eom[1])
                else:
                    return None
            elif op in (">=", ">"):
                eom = rd.eomonth(rhs[2][0]) if op == ">=" and isinstance(rhs, tuple) and rhs[0] == "bin" and \
                    rhs[1] == "+" and _num(rhs[3]) == 1 else rd.eomonth(rhs) if op == ">" else None
                if eom and eom[1] < 0:
                    lower = ("som", eom[0], -eom[1] - 1)          # the first day of the month (-k-1) back
                elif op == ">=" and isinstance(rhs, tuple) and rhs[0] == "func" and rhs[1] == "DATE" \
                        and len(rhs[2]) == 3 and _num(rhs[2][2]) == 1:
                    y, mo = rd.part_of(rhs[2][0], of_date=False), rhs[2][1]
                    mo = resolve(mo)
                    n = 0
                    if isinstance(mo, tuple) and mo and mo[0] == "bin" and mo[1] == "-" and _num(mo[3]) is not None:
                        n, mo = _num(mo[3]), mo[2]
                    m = rd.part_of(mo, of_date=False)
                    if not (y and m and y[0] == "Year" and m[0] == "Month" and y[1] == m[1]):
                        return None
                    lower = ("som", y[1], n)
                else:
                    return None
            else:
                return None
        else:                                 # PART(d) = PART(A) [- n]
            if op != "=":
                return None
            n = 0
            if isinstance(rhs, tuple) and rhs and rhs[0] == "bin" and rhs[1] == "-" and _num(rhs[3]) is not None:
                n, rhs = _num(rhs[3]), resolve(rhs[2])
            p = rd.part_of(rhs, of_date=False)
            if not p or p[0] != kind or n < 0:
                return None
            if n:
                shifted[kind] = (n, p[1])
            else:
                parts[kind] = p[1]
    if rd.date is None:
        return None
    # ---- the whole year n back: YEAR(d) = YEAR(A) - n and nothing else
    if shifted and not parts and upper is None and lower is None:
        if set(shifted) == {"Year"} and shifted["Year"][1] == 0:
            return PeriodSpec("ago", rd.date, "Year", n=shifted["Year"][0], whole=True, anchor=rd.anchor, anchors=tuple(rd.anchor_ids))
        return None
    if shifted:
        return None
    # ---- the whole month n back: [first day of the month n back, EOMONTH(A, -n)]
    if lower is not None:
        if parts or upper is None or upper[0] != "eom" or lower[1] != 0 or upper[1] != 0 or lower[2] != upper[2] \
                or upper[2] < 1:
            return None
        return PeriodSpec("ago", rd.date, "Month", n=upper[2], whole=True, anchor=rd.anchor, anchors=tuple(rd.anchor_ids))
    # ---- period to date
    if upper is None or "Year" not in parts:
        return None                           # no period condition: a cumulative total (running_total)
    move = upper[1]
    if any(b != move for b in parts.values()):
        return None
    part = "Month" if "Month" in parts else "Quarter" if "Quarter" in parts else "Year"
    lag = upper[2] if upper[0] == "eom" else 0
    if lag > 1 or (lag and part == "Month"):      # MTD through the previous month-end is empty
        return None
    if part != "Month" and move % PART_MONTHS[part]:
        return None
    return PeriodSpec("todate", rd.date, part, n=lag, move=move, whole=upper[0] == "eom", anchor=rd.anchor,
                      anchors=tuple(rd.anchor_ids))


def calculate_spec(args: list, resolve, col_of, table_of) -> PeriodSpec | None:
    """CALCULATE's arguments [expr, filters...] -> the PeriodSpec its filters make, or None. The filters must be just
    the period filter: FILTER(ALL / REMOVEFILTERS(<date table or d>), cond), or REMOVEFILTERS / ALL(<date table or d>)
    plus conditions."""
    filters = [resolve(f) if isinstance(f, tuple) and f and f[0] == "name" else f for f in args[1:]]
    if not filters:
        return None

    def removal_target(f):
        if not (isinstance(f, tuple) and f and f[0] == "func" and f[1] in _REMOVAL and len(f[2]) == 1):
            return None
        a = f[2][0]
        t = table_of(a)
        if t:
            return ("table", t)
        c = col_of(a) if isinstance(a, tuple) and a and a[0] == "col" else None
        return ("col", c) if c else None

    def covers(target, date) -> bool:
        return target is not None and (target == ("table", date[0]) or target == ("col", date))

    if len(filters) == 1 and filters[0][0] == "func" and filters[0][1] == "FILTER" and len(filters[0][2]) == 2:
        tbl, cond = filters[0][2]
        target = removal_target(resolve(tbl))
        spec = period_filter(conjuncts(resolve(cond)), resolve, col_of) if target else None
        if spec and covers(target, spec.date):
            return PeriodSpec(**{**spec.__dict__, "removal": id(resolve(tbl))})
        return None
    rem = [f for f in filters if removal_target(f)]
    if len(rem) != 1:
        return None
    conds = [c for f in filters if f is not rem[0] for c in conjuncts(f)]
    spec = period_filter(conds, resolve, col_of) if conds else None
    if spec and covers(removal_target(rem[0]), spec.date):
        return PeriodSpec(**{**spec.__dict__, "removal": id(rem[0])})
    return None
