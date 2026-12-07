"""DAX -> IR translator (rule-based).

Covers the patterns most report measures use: aggregations, CALCULATE with boolean / FILTER filters,
DIVIDE and arithmetic with DAX BLANK rules, IF / SWITCH, iterators over a table (SUMX ...),
SELECTEDVALUE / HASONEVALUE, FILTER(ALL(T), ...) as a filter-independent value, and the common scalar
text / date / math functions. Anything else becomes a `Review` node with a reason, so the workbook
can flag it instead of guessing.
"""
from __future__ import annotations

import calendar
import logging
import re
from dataclasses import dataclass, field, replace

from ..library import T, lib
from .dax_parser import DaxSyntaxError, functions_used, parse_dax
from .ir import (Agg, BlankArith, Bin, CalendarCount, Case, Col, CorrAgg, Fn, InList, IsNull, Lit, Lookup, Null, OuterCol, Rank,
                 Hidden, Review, SafeDiv, Scalar, Star, TimeShift, Total, Un, ago_ready, aggs_in, and_, cols_in, conjuncts, has_agg, has_outer,
                 is_boolean, is_constant, override, ptd_ready, removal_text, reviews_in, row_cols, top_aggs, transform,
                 walk, window_total_issue, windowable_total)
from .graph import RelGraph

AGG = {"SUM": "SUM", "AVERAGE": "AVG", "MIN": "MIN", "MAX": "MAX", "COUNT": "COUNT", "COUNTA": "COUNT",
       "MEDIAN": "MEDIAN"}
ITER = {"SUMX": "SUM", "AVERAGEX": "AVG", "MINX": "MIN", "MAXX": "MAX", "COUNTX": "COUNT", "COUNTAX": "COUNT",
        "MEDIANX": "MEDIAN"}
TIME_INTEL = {"DATEADD", "SAMEPERIODLASTYEAR", "PARALLELPERIOD", "DATESYTD", "DATESQTD", "DATESMTD",
              "DATESBETWEEN", "DATESINPERIOD", "TOTALYTD", "TOTALQTD", "TOTALMTD", "PREVIOUSDAY", "PREVIOUSMONTH",
              "PREVIOUSQUARTER", "PREVIOUSYEAR", "NEXTDAY", "NEXTMONTH", "NEXTQUARTER", "NEXTYEAR", "STARTOFMONTH",
              "STARTOFQUARTER", "STARTOFYEAR", "ENDOFMONTH", "ENDOFQUARTER", "ENDOFYEAR", "FIRSTDATE", "LASTDATE",
              "OPENINGBALANCEMONTH", "OPENINGBALANCEQUARTER", "OPENINGBALANCEYEAR", "CLOSINGBALANCEMONTH",
              "CLOSINGBALANCEQUARTER", "CLOSINGBALANCEYEAR"}
FILTER_MODIFIERS = {"ALL", "ALLEXCEPT", "ALLSELECTED", "ALLNOBLANKROW", "REMOVEFILTERS", "ALLCROSSFILTERED"}
RELATIONSHIP_FNS = {"USERELATIONSHIP", "CROSSFILTER", "TREATAS"}
SIMPLE_SCALAR = {"ABS": "ABS", "SQRT": "SQRT", "EXP": "EXP", "LN": "LN", "LOG10": "LOG10", "SIGN": "SIGN",
                 "INT": "FLOOR", "YEAR": "YEAR", "MONTH": "MONTH", "DAY": "DAY", "QUARTER": "QUARTER",
                 "HOUR": "HOUR", "MINUTE": "MINUTE", "SECOND": "SECOND", "UPPER": "UPPER", "LOWER": "LOWER",
                 "TRIM": "TRIM", "LEN": "LENGTH", "VALUE": "TONUMBER", "WEEKDAY": "WEEKDAY", "WEEKNUM": "WEEKNUM",
                 "EOMONTH": "EOMONTH", "EDATE": "EDATE"}
CMP_OPS = {"=", "==", "<>", "<", ">", "<=", ">="}
FLIP = {"=": "=", "<>": "<>", "<": ">", ">": "<", "<=": ">=", ">=": "<="}
TIME_PART = {"DAY": "Day", "MONTH": "Month", "QUARTER": "Quarter", "YEAR": "Year"}
TO_DATE = dict(lib().date_parts()["functions"])      # TOTALxTD / DATESxTD -> Year | Quarter | Month (period_to_date)
PTD_PATTERN = "Time intelligence (period to date)"   # a translated TOTALxTD / DATESxTD (classify_measure)
PREVIOUS = {"PREVIOUSDAY": "Day", "PREVIOUSMONTH": "Month", "PREVIOUSQUARTER": "Quarter", "PREVIOUSYEAR": "Year"}
NEXT = {"NEXTDAY": "Day", "NEXTMONTH": "Month", "NEXTQUARTER": "Quarter", "NEXTYEAR": "Year"}
SHIFT_FNS = {"DATEADD", "PARALLELPERIOD", "SAMEPERIODLASTYEAR"} | set(PREVIOUS) | set(NEXT)   # library time_shift
AGO_PATTERN = "Time intelligence (period back)"      # a translated shift (classify_measure)
SQL_GAP_PREFIXES = ("time intelligence (", "RANKX:", "REMOVEFILTERS / ALL:", "ISINSCOPE:",
                    "calendar period count (")
# automatic date / time levels SELECTEDVALUE reads (T[Date].[Level]): Power BI's hidden date table columns
DATE_LEVEL_FNS = {"YEAR": ("YEAR",), "MONTHNO": ("MONTH",), "QUARTERNO": ("QUARTER",), "DAY": ("DAY",),
                  "MONTH": ("TIMEFMT", "%B"), "QUARTER": ("QTR",)}


def _blank_as(value):
    return 0 if isinstance(value, (int, float)) and not isinstance(value, bool) else ""
DATE_TOKENS = [("yyyy", "%Y"), ("YYYY", "%Y"), ("yy", "%y"), ("YY", "%y"), ("mmmm", "%B"), ("MMMM", "%B"),
               ("mmm", "%b"), ("MMM", "%b"), ("dddd", "%A"), ("DDDD", "%A"), ("ddd", "%a"), ("DDD", "%a"),
               ("mm", "%m"), ("MM", "%m"), ("dd", "%d"), ("DD", "%d"), ("hh", "%H"), ("HH", "%H"), ("nn", "%M"),
               ("ss", "%S"), ("m", "%m"), ("M", "%m"), ("d", "%d"), ("D", "%d")]


log = logging.getLogger(__name__)


def year_end_arg(name: str, x) -> tuple[str | None, str | None]:
    """The year-end argument of TOTALYTD / DATESYTD -> (year_end, review): year_end "m/d" of a fiscal year, None for a
    calendar year (no argument, or a calendar year-end of the library: "12/31"); review: why it is not translated (not a
    literal string, not a month/day). A first number over 12 reads as day/month."""
    if x is None or x[0] == "empty":
        return None, None
    if x[0] != "str":
        return None, f"{name} with a year-end that is not a literal string"
    m = re.fullmatch(r"\s*(\d{1,2})\s*[/-]\s*(\d{1,2})\s*", str(x[1]))
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        month, day = (a, b) if a <= 12 else (b, a)
        if 1 <= month <= 12 and 1 <= day <= calendar.monthrange(2023, month)[1]:
            ye = f"{month}/{day}"
            return (None if ye in lib().date_parts()["calendar_year_end"] else ye), None
    return None, f'{name} with a year-end "{x[1]}" that is not a month/day'


def fiscal_start(year_end: str) -> str:
    """The first day of a fiscal year, "m/d", from its year-end "m/d" (the day after; 12/31 -> 1/1)."""
    m, d = (int(x) for x in year_end.split("/"))
    if d < calendar.monthrange(2023, m)[1]:
        return f"{m}/{d + 1}"
    return f"{m % 12 + 1}/1"


# ----------------------------------------------------------------------------------------- model index
class ModelIndex:
    """Case-insensitive lookups over a normalized model (DAX names are case-insensitive)."""

    def __init__(self, model: dict):
        self.model = model
        self.tables = {t["name"]: t for t in model.get("tables", [])}
        self._tables_ci = {n.lower(): n for n in self.tables}
        self.columns = {(c["table"], c["column"]): c for c in model.get("columns", [])}
        self._cols_ci = {(t.lower(), c.lower()): (t, c) for (t, c) in self.columns}
        self.measures = {m["name"]: m for m in model.get("measures", [])}
        self._meas_ci = {n.lower(): n for n in self.measures}

    def table(self, name: str | None) -> str | None:
        return self._tables_ci.get((name or "").lower())

    def column(self, table: str | None, column: str | None) -> tuple[str, str] | None:
        return self._cols_ci.get(((table or "").lower(), (column or "").lower()))

    def measure(self, name: str | None) -> str | None:
        return self._meas_ci.get((name or "").lower())

    def is_calculated(self, table: str, column: str) -> bool:
        c = self.columns.get((table, column))
        return bool(c and c.get("dax"))


@dataclass
class Translation:
    ir: object = None
    status: str = "Translated"
    notes: list = field(default_factory=list)
    reviews: list = field(default_factory=list)
    patterns: list = field(default_factory=list)
    measure_refs: list = field(default_factory=list)
    column_refs: list = field(default_factory=list)
    functions: list = field(default_factory=list)
    error: str | None = None
    explanation: str = ""
    is_alias: bool = False


@dataclass
class _Ctx:
    host: str
    mode: str = "measure"            # "measure" or "row"
    pred: object = None
    row_tables: tuple = ()
    vars: tuple = ()                 # ((name, ir), ...)
    any_table: bool = False          # predicate context: any column may be referenced row by row
    inline_calc: bool = False        # views: expand calculated columns into their SQL
    calc: bool = False               # calculated column, top row context: no filter context at all
    outer: tuple = ()                # tables whose direct column references mean the OUTER row
    nested: tuple = ()               # outer row contexts reachable with EARLIER
    tkeep: tuple = ()                # conditions of `pred` that come from FILTER(table): not just one column's filter
    avars: tuple = ()                # ((name, ast), ...): the VARs as written (analyze/periods.py reads the DAX)

    def var(self, name: str):
        for n, v in reversed(self.vars):
            if n.lower() == name.lower():
                return v
        return None


class _Acc:
    def __init__(self):
        self.notes, self.reviews, self.patterns = [], [], []
        self.measure_refs, self.column_refs = [], []

    def add(self, bucket: list, item):
        if item not in bucket:
            bucket.append(item)


# ----------------------------------------------------------------------------------------- translator
class Translator:
    def __init__(self, idx: ModelIndex, graph=None):
        self.idx = idx
        self.graph = graph
        self._ast_cache: dict = {}
        self._measure_cache: dict = {}
        self._ir_cache: dict = {}
        self._stack: list = []
        self._calc_cache: dict = {}
        self.acc = _Acc()

    # ---- public ---------------------------------------------------------------------------------
    def measure(self, name: str) -> Translation:
        canon = self.idx.measure(name) or name
        if canon in self._measure_cache:
            return self._measure_cache[canon]
        m = self.idx.measures.get(canon)
        if not m:
            return Translation(status="Not found", error=f"Measure {name} not found")
        res = self._run(m["dax"], _Ctx(host=m["table"]), self_name=canon)
        self._measure_cache[canon] = res
        return res

    def calc_column(self, table: str, column: str, inline_calc: bool = False) -> Translation:
        c = self.idx.columns.get((table, column))
        if not c or not c.get("dax"):
            return Translation(status="Not calculated")
        key = (table, column, inline_calc)
        if key not in self._calc_cache:
            self._calc_cache[key] = self._run(
                c["dax"], _Ctx(host=table, mode="row", row_tables=(table,), inline_calc=inline_calc, calc=True),
                self_name=f"{table}[{column}]")
        return self._calc_cache[key]

    def never_blank(self, table: str, column: str) -> bool:
        """A calculated column that always returns a value (IF/SWITCH over literals), so a SQL COALESCE for
        DAX blank semantics is not needed."""
        if not self.idx.is_calculated(table, column) or f"{table}[{column}]" in self._stack:
            return False
        ir = self.calc_column(table, column).ir
        if isinstance(ir, Case):
            vals = [v for _, v in ir.whens] + [ir.default]
            return all(isinstance(v, Lit) and v.value is not None for v in vals)
        return isinstance(ir, Lit) and ir.value is not None

    def expression(self, dax: str, host: str, mode: str = "measure") -> Translation:
        return self._run(dax, _Ctx(host=host, mode=mode, row_tables=(host,) if mode == "row" else ()))

    # ---- machinery ---------------------------------------------------------------------------------
    def _parse(self, dax: str):
        if dax not in self._ast_cache:
            self._ast_cache[dax] = parse_dax(dax)
        return self._ast_cache[dax]

    def _run(self, dax: str, ctx: _Ctx, self_name: str | None = None) -> Translation:
        res = Translation()
        try:
            ast = self._parse(dax)
        except DaxSyntaxError as ex:
            res.status, res.error = "Parse error", str(ex)
            res.reviews.append(f"DAX could not be parsed: {ex}")
            return res
        outer_acc, self.acc = self.acc, _Acc()
        if self_name:
            self._stack.append(self_name)
        try:
            res.ir = self.tr(ast, ctx)
        except RecursionError:
            res.ir = Review("expression too deeply nested")
        except Exception as ex:  # noqa: BLE001 - an unexpected DAX shape is a review item, never a crash
            log.exception("DAX translation failed")
            res.ir = Review(f"translator could not handle this DAX ({type(ex).__name__}: {ex})")
        finally:
            if self_name:
                self._stack.pop()
            acc, self.acc = self.acc, outer_acc
        res.notes, res.patterns = acc.notes, acc.patterns
        res.reviews = acc.reviews + [r for r in reviews_in(res.ir) if r not in acc.reviews]
        res.measure_refs, res.column_refs = acc.measure_refs, acc.column_refs
        res.functions = sorted(functions_used(ast))
        res.explanation = explain(ast)
        if not res.reviews and any(ptd_ready(x) or ago_ready(x) for x in walk(res.ir)):
            try:
                res.explanation = self._ptd_explain(ast)
            except Exception:  # noqa: BLE001 - the plain template stays
                log.exception("period-to-date explanation failed")
        if ast[0] == "ref" and self.idx.measure(ast[1]):
            res.is_alias = True
            res.patterns.insert(0, "Alias")
        res.status = "Needs review" if res.reviews else ("Translated with notes" if res.notes else "Translated")
        return res

    def note(self, text: str):
        self.acc.add(self.acc.notes, text)

    def pattern(self, text: str):
        self.acc.add(self.acc.patterns, text)

    def review(self, reason: str) -> Review:
        self.acc.add(self.acc.reviews, reason)
        return Review(reason)

    # ---- node dispatch -----------------------------------------------------------------------------
    def tr(self, n, ctx: _Ctx):
        k = n[0]
        if k == "num":
            return Lit(n[1])
        if k in ("str", "bool"):
            return Lit(n[1])
        if k == "empty":
            return Null()
        if k == "col":
            return self.column_ref(n[1], n[2], ctx)
        if k == "ref":
            m = self.idx.measure(n[1])
            if m:
                return self.measure_ref(m, ctx)
            return self.column_ref(ctx.host, n[1], ctx)
        if k == "name":
            v = ctx.var(n[1])
            if v is not None:
                return v
            if self.idx.table(n[1]):
                return self.review(f"table {n[1]} used where a value is expected")
            return self.review(f"unknown name {n[1]}")
        if k == "table":
            return self.review(f"table '{n[1]}' used where a value is expected")
        if k == "var":
            c = ctx
            for name, e in n[1]:
                c = replace(c, vars=c.vars + ((name, self.tr(e, c)),), avars=c.avars + ((name, e),))
            return self.tr(n[2], c)
        if k == "neg":
            x = self.tr(n[1], ctx)
            return Lit(-x.value) if isinstance(x, Lit) and isinstance(x.value, (int, float)) else Un("NEG", x)
        if k == "not":
            return Un("NOT", self.cond(n[1], ctx))
        if k == "in":
            return self.in_list(n[1], n[2], ctx)
        if k == "bin":
            return self.binary(n[1], n[2], n[3], ctx)
        if k == "func":
            return self.func(n[1], n[2], ctx)
        if k == "datepart":                       # which rows the hidden date table keeps depends on the visual
            return self.review(f"auto date/time level {n[1][1]}[{n[1][2]}].[{n[2]}]: a column of Power BI's hidden "
                               f"date table for {n[1][2]}, not of {n[1][1]}")
        return self.review(f"unsupported construct {k}")

    # ---- references ----------------------------------------------------------------------------------
    def column_ref(self, table, column, ctx: _Ctx):
        res = self.idx.column(table, column)
        if not res and self.idx.measure(column):
            return self.measure_ref(column, ctx)      # 'Table'[Measure]: a measure referenced with its table
        if not res:
            return self.review(f"unknown column {table}[{column}]")
        t, c = res
        self.acc.add(self.acc.column_refs, f"{t}[{c}]")
        if t in ctx.outer:
            if ctx.inline_calc and self.idx.is_calculated(t, c) and f"{t}[{c}]" not in self._stack:
                self._stack.append(f"{t}[{c}]")
                try:
                    return self.tr(self._parse(self.idx.columns[(t, c)]["dax"]), replace(ctx, host=t))
                except DaxSyntaxError as ex:
                    return self.review(f"calculated column {t}[{c}] could not be parsed: {ex}")
                finally:
                    self._stack.pop()
            return OuterCol(t, c)
        if ctx.mode == "row" or ctx.any_table or t in ctx.row_tables:
            if ctx.inline_calc and self.idx.is_calculated(t, c):
                key = f"{t}[{c}]"
                if key in self._stack:
                    return self.review(f"circular calculated column {key}")
                self._stack.append(key)
                try:
                    return self.tr(self._parse(self.idx.columns[(t, c)]["dax"]), replace(ctx, host=t))
                except DaxSyntaxError as ex:
                    return self.review(f"calculated column {t}[{c}] could not be parsed: {ex}")
                finally:
                    self._stack.pop()
            return Col(t, c)
        return self.review(f"column {t}[{c}] used outside an aggregation (needs row context)")

    def measure_ref(self, name: str, ctx: _Ctx):
        self.acc.add(self.acc.measure_refs, name)
        if ctx.mode == "row":
            if not ctx.calc and name not in self._stack:   # a value no filter can reach is the same on every row
                sizes = len(self.acc.notes), len(self.acc.patterns), len(self.acc.reviews)
                ir = self.measure_ref(name, _Ctx(host=self.idx.measures[name]["table"]))
                if is_constant(ir):
                    return ir
                del self.acc.notes[sizes[0]:], self.acc.patterns[sizes[1]:], self.acc.reviews[sizes[2]:]
            return self.review(f"measure [{name}] evaluated per row (context transition): needs a grouped subquery")
        if name in self._stack:
            return self.review(f"circular reference to [{name}]")
        key = (name, repr(ctx.pred), repr(ctx.tkeep))
        if key in self._ir_cache:
            ir, notes, patterns = self._ir_cache[key]
            for x in notes:
                self.note(x)
            for x in patterns:
                self.pattern(x)
            return ir
        m = self.idx.measures[name]
        n0, p0 = len(self.acc.notes), len(self.acc.patterns)
        self._stack.append(name)
        try:
            ir = self.tr(self._parse(m["dax"]), _Ctx(host=m["table"], pred=ctx.pred, tkeep=ctx.tkeep))
        except DaxSyntaxError as ex:
            ir = self.review(f"measure [{name}] could not be parsed: {ex}")
        finally:
            self._stack.pop()
        self._ir_cache[key] = (ir, self.acc.notes[n0:], self.acc.patterns[p0:])
        return ir

    def column_arg(self, n, ctx: _Ctx):
        """Argument that must be a column (SUM(T[c]), DISTINCTCOUNT([c]))."""
        if n[0] == "col":
            res = self.idx.column(n[1], n[2])
        elif n[0] == "ref" and not self.idx.measure(n[1]):
            res = self.idx.column(ctx.host, n[1])
        else:
            return None
        if res:
            self.acc.add(self.acc.column_refs, f"{res[0]}[{res[1]}]")
        return res

    def table_arg(self, n) -> str | None:
        if n[0] in ("table", "name"):
            return self.idx.table(n[1])
        return None

    # ---- operators ---------------------------------------------------------------------------------
    def cond(self, n, ctx: _Ctx):
        ir = self.tr(n, ctx)
        if is_boolean(ir) or isinstance(ir, Review):
            return ir
        return Bin("<>", Fn("COALESCE", (ir, Lit(0))), Lit(0))

    def binary(self, op, l, r, ctx: _Ctx):
        if op in ("&&", "||"):
            return Bin("AND" if op == "&&" else "OR", self.cond(l, ctx), self.cond(r, ctx))
        L, R = self.tr(l, ctx), self.tr(r, ctx)
        if op in ("+", "-"):
            return self.arith(op, L, R)
        if op == "*":
            return Bin("*", L, R)
        if op == "/":
            self.note("'/' in DAX returns Infinity/NaN on division by zero; the SQL returns NULL (NULLIF).")
            return SafeDiv(L, R)
        if op == "^":
            return Fn("POWER", (L, R))
        if op == "&":
            return self.concat(L, R)
        if op in CMP_OPS:
            return self.compare(op, L, R)
        return self.review(f"operator {op}")

    @staticmethod
    def concat(L, R):
        parts = []
        for x in (L, R):
            parts.extend(x.args if isinstance(x, Fn) and x.name == "CONCAT" else (x,))
        return Fn("CONCAT", tuple(parts))

    def arith(self, op, L, R):
        if isinstance(L, Agg) and isinstance(R, Agg) and L.func == R.func == "SUM" and L.table == R.table \
                and L.pred == R.pred and L.replaced == R.replaced and not L.distinct and not R.distinct:
            return Agg("SUM", Bin(op, _coalesce0(L.arg), _coalesce0(R.arg)), L.table, False, L.pred, L.replaced)
        if isinstance(L, Lit) and isinstance(R, Lit) and all(isinstance(x.value, (int, float)) for x in (L, R)):
            return Lit(L.value + R.value if op == "+" else L.value - R.value)
        if has_agg(L) or has_agg(R):
            self.note("Blank + / - blank gives 0 in the SQL where DAX gives BLANK (only matters when a row has no data on either side).")
        return BlankArith(op, L, R)

    def compare(self, op, L, R):
        sql_op = "=" if op in ("=", "==") else op
        for row, value in ((L, R), (R, L)):
            if row_cols(row) and has_agg(value) and not row_cols(value) and not isinstance(value, Review):
                return self._compare_rows(op, sql_op, L, R, row)
        if op != "==":
            if has_agg(L) and isinstance(R, Lit) and not isinstance(L, Lit):
                L = Fn("COALESCE", (L, Lit(0 if isinstance(R.value, (int, float)) else "")))
            elif has_agg(R) and isinstance(L, Lit):
                R = Fn("COALESCE", (R, Lit(0 if isinstance(L.value, (int, float)) else "")))
            elif isinstance(R, Lit) and not isinstance(L, Lit) and self._blank_matters(sql_op, L, R.value):
                L = Fn("COALESCE", (L, Lit(_blank_as(R.value))))
            elif isinstance(L, Lit) and not isinstance(R, Lit) and self._blank_matters(FLIP[sql_op], R, L.value):
                R = Fn("COALESCE", (R, Lit(_blank_as(L.value))))
        return Bin(sql_op, L, R)

    def _compare_rows(self, op, sql_op, L, R, row):
        """Rows compared with a value of the visual: a BLANK on either side counts as 0, "", FALSE or 30-Dec-1899."""
        if op == "==":                                     # strictly equal: BLANK only equals BLANK
            return Bin("OR", Bin("AND", IsNull(L), IsNull(R)), Bin("=", L, R))
        zero = self._zero(row)
        if zero is None:
            return self.review("rows compared with a value of the visual whose type is not known")
        return Bin(sql_op, Fn("COALESCE", (L, zero)), Fn("COALESCE", (R, zero)))

    def _zero(self, x):
        """What BLANK counts as next to x."""
        if isinstance(x, (Col, OuterCol)):
            kind = str((self.idx.columns.get((x.table, x.column)) or {}).get("data_type") or "").lower()
            if "date" in kind:
                return Fn("DATE", (Lit(1899), Lit(12), Lit(30)))
            if "number" in kind or kind in ("int64", "double", "decimal"):
                return Lit(0)
            if kind in ("text", "string"):
                return Lit("")
            return Lit(False) if kind in ("true/false", "boolean") else None
        if isinstance(x, (BlankArith, SafeDiv)) or (isinstance(x, Bin) and x.op in ("+", "-", "*", "/")) \
                or (isinstance(x, Un) and x.op == "NEG"):
            return Lit(0)
        if isinstance(x, Fn):
            if x.name in ("YEAR", "MONTH", "DAY", "QUARTER", "WEEKDAY", "WEEKNUM", "HOUR", "MINUTE", "SECOND", "LENGTH", "ROUND",
                          "FLOOR", "CEIL", "ABS", "POWER", "MOD", "SQRT", "EXP", "LN", "DATEDIFF"):
                return Lit(0)
            if x.name in ("DATE", "EDATE", "EOMONTH"):
                return Fn("DATE", (Lit(1899), Lit(12), Lit(30)))
            if x.name in ("CONCAT", "LEFT", "RIGHT", "SUBSTRING", "UPPER", "LOWER", "TRIM", "REPLACE", "TIMEFMT", "TOSTRING"):
                return Lit("")
            if x.name == "COALESCE":
                return self._zero(x.args[0])
        return None

    def _blank_matters(self, op, x, value) -> bool:
        """DAX compares BLANK as 0 or "": `x = ""` and `x <> 1` are TRUE for a blank x, where SQL gives NULL."""
        if value is None or isinstance(value, bool) or has_agg(x) or isinstance(x, (Null, Review)):
            return False
        if isinstance(x, Fn) and x.name == "COALESCE":
            return False
        if isinstance(x, (Col, OuterCol)) and self.never_blank(x.table, x.column):
            return False
        zero = _blank_as(value)
        try:
            return {"=": zero == value, "<>": zero != value, "<": zero < value, "<=": zero <= value,
                    ">": zero > value, ">=": zero >= value}[op]
        except TypeError:
            return False

    def in_list(self, x, values, ctx: _Ctx):
        X = self.tr(x, ctx)
        if values[0] != "tablector":
            return self.review("IN against a table expression")
        items = []
        for v in values[1]:
            if v[0] == "tuple":
                return self.review("multi-column IN")
            items.append(self.tr(v, ctx))
        return InList(X, tuple(items))

    # ---- functions ---------------------------------------------------------------------------------
    def date_level(self, n, ctx: _Ctx):
        """T[Date].[Level] (an automatic date / time level) -> (that level of the date column, its table), or None."""
        spec = DATE_LEVEL_FNS.get(str(n[2]).upper())
        col = self.column_arg(n[1], ctx) if spec else None
        if not col:
            return None
        c = Col(*col)
        if spec[0] == "TIMEFMT":
            return Fn("TIMEFMT", (c, Lit(spec[1]))), col[0]
        if spec[0] == "QTR":
            return Fn("CONCAT", (Lit("Qtr "), Fn("QUARTER", (c,)))), col[0]
        return Fn(spec[0], (c,)), col[0]

    def func(self, name: str, args: list, ctx: _Ctx):
        a = args
        if name in ("CALCULATE", "COUNTROWS", "SUMX") and ctx.mode == "measure" and ctx.pred is None and not ctx.calc:
            cal = self._calendar(("func", name, args), ctx)
            if cal is not None:
                return cal
        if name == "SELECTEDVALUE" and a and a[0][0] == "datepart":
            e = self.date_level(a[0], ctx)
            if e is not None:                         # the one value of the level: the row's / the filter's
                expr, table = e
                alt = self.tr(a[1], ctx) if len(a) > 1 else Null()
                self.note("SELECTEDVALUE of a date level becomes that level of the date column (COUNT DISTINCT = 1).")
                return Case(((Bin("=", Agg("COUNT", expr, table, True, ctx.pred), Lit(1)),
                              Agg("MAX", expr, table, False, ctx.pred)),), alt)
        if name == "ISINSCOPE" and len(a) == 1:
            col = self.column_arg(a[0], ctx)
            if col:                                   # known per visual from its grouping (Incorta formulas)
                return Fn("ISINSCOPE", (Col(*col),))
        level = next((x for x in a if isinstance(x, tuple) and x and x[0] == "datepart"), None)
        if level is not None:                         # MAX(T[Date].[MonthNo]), SELECTEDVALUE(...): the level's reason
            return self.tr(level, ctx)
        if name in AGG:
            if name in ("MIN", "MAX") and len(a) == 2:
                return Fn("LEAST" if name == "MIN" else "GREATEST", (self.tr(a[0], ctx), self.tr(a[1], ctx)))
            col = self.column_arg(a[0], ctx) if a else None
            if not col:
                return self.review(f"{name} over an expression (use {name}X)")
            if ctx.calc:
                return self._corr(AGG[name], Col(*col), col[0], False, None, ctx)
            return Agg(AGG[name], Col(*col), col[0], False, ctx.pred)
        if name in ("DISTINCTCOUNT", "DISTINCTCOUNTNOBLANK", "APPROXIMATEDISTINCTCOUNT"):
            col = self.column_arg(a[0], ctx) if a else None
            if not col:
                return self.review(f"{name} over an expression")
            self.pattern("Distinct count")
            if name == "DISTINCTCOUNT":
                self.note("DISTINCTCOUNT counts BLANK as a value; COUNT(DISTINCT) ignores NULL.")
            if ctx.calc:
                return self._corr("COUNT", Col(*col), col[0], True, None, ctx)
            return Agg("COUNT", Col(*col), col[0], True, ctx.pred)
        if name == "COUNTBLANK":
            col = self.column_arg(a[0], ctx) if a else None
            if not col:
                return self.review("COUNTBLANK over an expression")
            return Agg("SUM", Case(((IsNull(Col(*col)), Lit(1)),), Lit(0)), col[0], False, ctx.pred)
        if name == "COUNTROWS":
            return self.countrows(a[0] if a else ("empty",), ctx)
        if name in ITER:
            return self.iterator(name, a, ctx)
        if name == "CALCULATE":
            return self.calculate(a, ctx)
        if name == "DIVIDE":
            num, den = self.tr(a[0], ctx), self.tr(a[1], ctx)
            alt = self.tr(a[2], ctx) if len(a) > 2 and a[2][0] != "empty" else None
            self.pattern("Ratio")
            return SafeDiv(num, den, alt)
        if name == "IF":
            if len(a) > 1 and _one_value_read(a[0], a[1]):      # IF(HASONEVALUE(c), VALUES(c)[, alt]) = SELECTEDVALUE
                return self.func("SELECTEDVALUE", [a[1][2][0]] + list(a[2:3]), ctx)
            c = self.cond(a[0], ctx)
            then = self.tr(a[1], ctx) if len(a) > 1 else Null()
            other = self.tr(a[2], ctx) if len(a) > 2 else Null()
            simple = _guarded_division(c, then, other)
            if simple is not None:
                self.pattern("Ratio")
                return simple
            self.pattern("Conditional")
            return Case(((c, then),), other)
        if name == "SWITCH":
            return self.switch(a, ctx)
        if name in ("AND", "OR"):
            return Bin(name, self.cond(a[0], ctx), self.cond(a[1], ctx))
        if name == "NOT":
            return Un("NOT", self.cond(a[0], ctx))
        if name == "ISBLANK":
            return IsNull(self.tr(a[0], ctx))
        if name == "BLANK":
            return Null()
        if name in ("TRUE", "FALSE"):
            return Lit(name == "TRUE")
        if name == "COALESCE":
            return Fn("COALESCE", tuple(self.tr(x, ctx) for x in a))
        if name == "IFERROR":
            self.note("IFERROR dropped: SQL has no error trap; divisions are already NULL-safe.")
            return self.tr(a[0], ctx)
        if name == "SELECTEDVALUE":
            col = self.column_arg(a[0], ctx) if a else None
            if not col:
                return self.review("SELECTEDVALUE over an expression")
            alt = self.tr(a[1], ctx) if len(a) > 1 else Null()
            self.note("SELECTEDVALUE becomes 'the single value in each row of the visual' (COUNT DISTINCT = 1).")
            return Case(((Bin("=", Agg("COUNT", Col(*col), col[0], True, ctx.pred), Lit(1)),
                          Agg("MAX", Col(*col), col[0], False, ctx.pred)),), alt)
        if name == "ISONORAFTER":                    # one pair: a >= b (ASC, the default) / a <= b (DESC)
            if len(a) not in (2, 3):
                return self.review("ISONORAFTER over several pairs (a lexicographic comparison)")
            order = str(a[2][1]).upper() if len(a) == 3 and a[2][0] in ("name", "str") else "ASC"
            if order not in ("ASC", "DESC"):
                return self.review(f"ISONORAFTER with sort order {order}")
            return Bin(">=" if order == "ASC" else "<=", self.tr(a[0], ctx), self.tr(a[1], ctx))
        if name == "HASONEVALUE":
            col = self.column_arg(a[0], ctx) if a else None
            if not col:
                return self.review("HASONEVALUE over an expression")
            return Bin("=", Agg("COUNT", Col(*col), col[0], True, ctx.pred), Lit(1))
        if name == "RELATED":
            col = self.column_arg(a[0], ctx) if a else None
            if not col:
                return self.review("RELATED over an expression")
            self.pattern("Uses RELATED (join)")
            return Col(*col) if ctx.mode == "row" or ctx.row_tables else self.review("RELATED outside row context")
        if name == "FORMAT":
            return self.format_(a, ctx)
        if name in ("CONCATENATE",):
            return self.concat(self.tr(a[0], ctx), self.tr(a[1], ctx))
        if name == "LEFT" or name == "RIGHT":
            n = self.tr(a[1], ctx) if len(a) > 1 else Lit(1)
            return Fn(name, (self.tr(a[0], ctx), n))
        if name == "MID":
            return Fn("SUBSTRING", tuple(self.tr(x, ctx) for x in a[:3]))
        if name == "SUBSTITUTE":
            return Fn("REPLACE", tuple(self.tr(x, ctx) for x in a[:3]))
        if name in ("ROUND", "ROUNDUP", "ROUNDDOWN", "MROUND"):
            digits = self.tr(a[1], ctx) if len(a) > 1 else Lit(0)
            if name != "ROUND":
                self.note(f"{name} approximated with ROUND.")
            return Fn("ROUND", (self.tr(a[0], ctx), digits))
        if name in ("CEILING", "FLOOR", "ISO.CEILING"):
            if len(a) > 1:
                self.note(f"{name} significance argument ignored (rounds to whole numbers).")
            return Fn("CEIL" if "CEILING" in name else "FLOOR", (self.tr(a[0], ctx),))
        if name in ("MOD", "POWER"):
            return Fn(name, (self.tr(a[0], ctx), self.tr(a[1], ctx)))
        if name == "TRUNC":
            return Fn("FLOOR", (self.tr(a[0], ctx),))
        if name == "DATE":
            return Fn("DATE", tuple(self.tr(x, ctx) for x in a[:3]))
        if name == "TODAY":
            return Fn("CURRENT_DATE", ())
        if name in ("NOW", "UTCNOW"):
            return Fn("CURRENT_TIMESTAMP", ())
        if name == "DATEDIFF":
            unit = a[2][1] if len(a) > 2 and a[2][0] in ("name", "str") else "DAY"
            return Fn("DATEDIFF", (Lit(str(unit).upper()), self.tr(a[0], ctx), self.tr(a[1], ctx)))
        if name in SIMPLE_SCALAR:
            if name in ("WEEKDAY", "WEEKNUM", "EOMONTH", "EDATE"):
                self.note(f"{name} has dialect-specific SQL: check the generated function.")
            return Fn(SIMPLE_SCALAR[name], tuple(self.tr(x, ctx) for x in a))
        if name == "CONTAINSSTRING" and len(a) == 2:
            return Fn("LIKE_CONTAINS", (self.tr(a[0], ctx), self.tr(a[1], ctx)))
        if name == "LOOKUPVALUE":
            return self.lookupvalue(a, ctx)
        if name in ("EARLIER", "EARLIEST"):
            col = self.column_arg(a[0], ctx) if a else None
            if col and col[0] in ctx.nested:
                return OuterCol(*col)
            return self.review(f"{name} outside a nested row context")
        if name == "RANKX":
            return self.rankx(a, ctx)
        if name in ("TOTALYTD", "TOTALQTD", "TOTALMTD"):
            return self.total_to_date(name, a, ctx)
        if name in TIME_INTEL:
            self.pattern("Time intelligence")
            return self.review(f"time intelligence ({name}): needs a date-offset join to a date table")
        if name in FILTER_MODIFIERS:
            return self.review(f"{name} used as a value")
        return self.review(f"{name} is not translated automatically")

    def lookupvalue(self, a, ctx: _Ctx):
        res = self.column_arg(a[0], ctx) if a else None
        if not res or len(a) < 3:
            return self.review("LOOKUPVALUE needs a result column and search column / value pairs")
        pairs, i = [], 1
        while i + 1 < len(a):
            sc = self.column_arg(a[i], ctx)
            if not sc or sc[0] != res[0]:
                return self.review("LOOKUPVALUE search column is not in the result table")
            pairs.append((Col(*sc), self.tr(a[i + 1], ctx)))
            i += 2
        default = self.tr(a[i], ctx) if i < len(a) else None
        self.pattern("Lookup (LOOKUPVALUE)")
        self.note("LOOKUPVALUE fails when several rows match; the SQL takes the MAX of the matches and "
                  "Incorta lookup() needs a key on the search column(s).")
        return Lookup(Col(*res), tuple(pairs), default)

    def rankx(self, a, ctx: _Ctx):
        if len(a) < 2:
            return self.review("RANKX needs a table and an expression")
        if ctx.mode == "row":
            return self.review("RANKX in a calculated column: needs a window function over the table")
        tbl, over = a[0], None
        if tbl[0] == "func" and tbl[1] in ("ALL", "REMOVEFILTERS", "ALLNOBLANKROW", "ALLSELECTED") and tbl[2]:
            cols = [self.column_arg(x, ctx) for x in tbl[2]]
            if all(cols):
                over = tuple(Col(*c) for c in cols)
            elif all(self.table_arg(x) for x in tbl[2]):
                over = tuple(self.table_arg(x) for x in tbl[2])
            if tbl[1] == "ALLSELECTED":
                self.note("RANKX over ALLSELECTED ranks only the values the slicers leave; the Incorta rank does the same.")
        elif self.table_arg(tbl):
            over = (self.table_arg(tbl),)
        if over is None:
            return self.review("RANKX over a computed table")
        if len(a) > 2 and a[2][0] != "empty":
            return self.review("RANKX with a value argument (rank of another value)")
        desc = True
        if len(a) > 3:
            o = a[3]
            if o[0] in ("name", "str"):
                desc = str(o[1]).upper() != "ASC"
            elif o[0] == "num":
                desc = o[1] == 0
        dense = len(a) > 4 and a[4][0] in ("name", "str") and str(a[4][1]).upper() == "DENSE"
        inner = self.tr(a[1], ctx)
        self.pattern("Ranking (RANKX)")
        return Rank(inner, over, desc, dense)

    def total_to_date(self, name: str, a, ctx: _Ctx):
        shifted = self.shift_call(a[1], ctx) if len(a) > 1 else None      # TOTALxTD(x, <shift>(d)): moved dates
        if isinstance(shifted, str):
            return self.review(shifted)
        date = (shifted[0].table, shifted[0].column) if shifted else (self.column_arg(a[1], ctx) if len(a) > 1 else None)
        if not date:
            return self.review(f"{name} without a date column")
        extra = list(a[2:])
        year_end = None
        if name == "TOTALYTD" and (len(extra) > 1 or (extra and extra[-1][0] == "str")):
            year_end, bad = year_end_arg(name, extra.pop())
            if bad:
                return self.review(bad)
        new = keep = None
        pctx = replace(ctx, mode="row", any_table=True)
        for f in extra:
            kind, payload = self.filter_arg(f, pctx)
            if kind == "none":
                continue
            if kind not in ("pred", "keep", "tkeep"):
                return self.review(payload if kind == "review" else f"{name} with a {kind} filter")
            if kind == "pred":
                new = and_(new, payload)
            else:
                keep = and_(keep, payload[1] if kind == "tkeep" else payload)
        pred = and_(override(ctx.pred, new), keep)
        self.pattern("Time intelligence")
        node = self._ptd(TimeShift(self.tr(a[0], replace(ctx, pred=pred)), Col(*date), "todate", 0, TO_DATE[name],
                                   year_end=year_end))
        return self._shift(TimeShift(node, node.date, "ago", shifted[1], shifted[2])) if shifted else node

    def _ptd(self, node: TimeShift) -> TimeShift:
        """A TOTALxTD / DATESxTD TimeShift with the active relationships from each table it aggregates to the date
        table (TimeShift.joins, child -> parent, with the tables its filters read). Unchanged, a SQL gap, when one has
        none: the date column on the fact itself, no relationship or only an inactive one."""
        if any(isinstance(n, TimeShift) for n in walk(node.expr)):
            return node
        joins = self._date_joins(node)
        return replace(node, joins=joins) if joins else node

    def _date_joins(self, node: TimeShift) -> tuple:
        """((fact, ((child, child column, parent, parent column), ...)), ...): the active relationships from each table
        the shift's expression aggregates to its date table, with the tables its filters read. () when one has none
        (the date column on the fact itself, no relationship or only an inactive one)."""
        g, d = self.graph, node.date.table
        aggs = aggs_in(node.expr)
        if g is None or not aggs:
            return ()
        joins = []
        for t in dict.fromkeys(x.table for x in aggs):
            if t == d or d not in g.reachable(t):
                return ()
            reach = g.expanded(t)
            needed = {d} | {c.table for x in aggs if x.table == t for c in cols_in(x) if c.table in reach}
            joins.append((t, tuple(g.join_edges(t, needed - {t}))))
        return tuple(joins)

    def _shift(self, node: TimeShift):
        """A shift of the dates in view (kind ago) with its date joins (_date_joins; none: a SQL gap, as before). A shift
        inside it by another period or of another date column is a review (Incorta ago() moves by one datePart); one by
        the same period adds up (ago of ago)."""
        for x in walk(node.expr):
            if isinstance(x, TimeShift) and x.kind == "ago" and (x.part != node.part or x.date != node.date):
                return self.review(T("time_shift", "review_mixed", a=f"{abs(x.n)} {x.part.lower()}",
                                     b=f"{abs(node.n)} {node.part.lower()}"))
            if isinstance(x, TimeShift) and x.kind == "todate" and x.date != node.date:
                return self.review(T("time_shift", "review_mixed", a=f"{x.date.table}[{x.date.column}]",
                                     b=f"{node.date.table}[{node.date.column}]"))
        joins = self._date_joins(node)
        return replace(node, joins=joins) if joins else node

    _PERIOD_KEY = {"Month": "period_month", "Quarter": "period_quarter", "Year": "period_year"}

    def _ptd_explain(self, ast) -> str:
        """Plain English of a measure with a translated period to date: where the DAX has TOTALxTD, or CALCULATE with
        DATESxTD, "<Add up | Average | Count> <expr> from the start of the <period> to the latest <date> in view"
        (period_to_date texts); the rest as written (explain). The measures it reads that hold a period to date are
        expanded, and so are the measures inside the call, down to their aggregate and filters."""
        seen: set = set()

        def hook(n, depth):
            if not isinstance(n, tuple) or not n:
                return None
            if n[0] == "ref":
                m = self.idx.measure(n[1])
                if not m or m in seen or m in self._stack or \
                        not any(ptd_ready(x) or ago_ready(x) for x in walk(self.measure(m).ir)):
                    return None
                seen.add(m)
                try:
                    return explain(self._parse(self.idx.measures[m]["dax"]), depth, hook)
                finally:
                    seen.discard(m)
            if n[0] != "func":
                return None
            name, a = n[1], n[2]
            if name in ("TOTALYTD", "TOTALQTD", "TOTALMTD") and len(a) > 1:
                extra, ye = list(a[2:]), None
                if name == "TOTALYTD" and (len(extra) > 1 or (extra and extra[-1][0] == "str")):
                    ye = year_end_arg(name, extra.pop())[0]
                return self._ptd_sentence(name, a[0], a[1], extra, ye, depth, hook)
            if name == "CALCULATE" and len(a) > 1:
                tds = [x for x in a[1:] if x[0] == "func" and x[1] in ("DATESYTD", "DATESQTD", "DATESMTD") and x[2]]
                if len(tds) == 1:
                    td = tds[0]
                    ye = year_end_arg(td[1], td[2][1])[0] if len(td[2]) > 1 else None
                    return self._ptd_sentence(td[1], a[0], td[2][0], [x for x in a[1:] if x is not td], ye, depth,
                                              hook)
                shifts = [x for x in a[1:] if x[0] == "func" and x[1] in SHIFT_FNS and x[2]]
                if len(shifts) == 1:
                    verb, what, conds = self._ptd_inner(a[0], hook)
                    conds = conds + [explain(f, depth + 1, hook) for f in a[1:] if f is not shifts[0] and f[0] != "empty"]
                    where = T("period_to_date", "explain_where", conditions=" and ".join(conds)) if conds else ""
                    text = self._shift_phrase(shifts[0], " ".join(x for x in (verb, what) if x) + where)
                    return f"({text})" if depth else text
            return None

        return explain(ast, 0, hook)

    @staticmethod
    def _shift_phrase(s, expr: str) -> str:
        """expr, moved by the shift call s (library time_shift explain texts): "<expr> for the same dates <n> <part>(s)
        back | forward", "<expr> for the whole previous | next <part>" (PARALLELPERIOD / PREVIOUSxxx / NEXTxxx)."""
        name, a = s[1], s[2]

        def num(v):
            if v[0] == "num":
                return int(v[1])
            return -int(v[1][1]) if v[0] == "neg" and v[1][0] == "num" else None
        if name == "SAMEPERIODLASTYEAR":
            n, part = 1, "Year"
        elif name in PREVIOUS or name in NEXT:
            n, part = (1, PREVIOUS[name]) if name in PREVIOUS else (-1, NEXT[name])
        else:
            n = -num(a[1]) if len(a) > 2 and num(a[1]) is not None else None
            part = TIME_PART.get(str(a[2][1]).upper()) if len(a) > 2 and a[2][0] in ("name", "str") else None
            if n is None or part is None:
                return f"{expr} ({explain(s)})"
        direction = T("time_shift", "explain_back" if n > 0 else "explain_forward")
        if (name in PREVIOUS or name in NEXT or name == "PARALLELPERIOD") and abs(n) == 1:
            return T("time_shift", "explain_whole", expr=expr, which="previous" if n > 0 else "next", part=part.lower())
        return T("time_shift", "explain", expr=expr, n=abs(n), part=part.lower(), plural="s" if abs(n) != 1 else "",
                 direction=direction)

    def _ptd_sentence(self, fn: str, expr, date_ast, filters: list, year_end, depth: int, hook) -> str:
        verb, what, conds = self._ptd_inner(expr, hook)
        conds = conds + [explain(f, depth + 1, hook) for f in filters if isinstance(f, tuple) and f and f[0] != "empty"]
        period = (T("period_to_date", "period_fiscal", year_end=year_end) if year_end
                  else T("period_to_date", self._PERIOD_KEY[TO_DATE[fn]]))
        shift = date_ast if date_ast[0] == "func" and date_ast[1] in SHIFT_FNS and date_ast[2] else None
        text = T("period_to_date", "explain", verb=verb, expr=what, period=period,
                 date=explain(shift[2][0] if shift else date_ast),
                 where=T("period_to_date", "explain_where", conditions=" and ".join(conds)) if conds else "").strip()
        if shift:                                     # DATESxTD(<shift>(d)): the period to date of the moved dates
            text = self._shift_phrase(shift, text)
        return f"({text})" if depth else text

    def _ptd_inner(self, x, hook, depth: int = 0) -> tuple[str, str, list]:
        """(verb, what, conditions) of the expression a period to date aggregates: a measure read is expanded down to
        its aggregate and its CALCULATE filters; anything else is "Compute <the expression as written>"."""
        verbs = lib().date_parts()["verbs"]
        if isinstance(x, tuple) and x and depth < 8:
            if x[0] == "ref" and self.idx.measure(x[1]):
                try:
                    return self._ptd_inner(self._parse(self.idx.measures[self.idx.measure(x[1])]["dax"]), hook,
                                           depth + 1)
                except DaxSyntaxError:
                    pass
            elif x[0] == "func" and x[2]:
                name, a = x[1], x[2]
                if name == "CALCULATE":
                    verb, what, conds = self._ptd_inner(a[0], hook, depth + 1)
                    shifts = [f for f in a[1:] if f[0] == "func" and f[1] in SHIFT_FNS and f[2]]
                    conds = conds + [explain(f, 1, hook) for f in a[1:] if f[0] != "empty" and f not in shifts]
                    if len(shifts) == 1:                    # a measure it reads moves the dates: the phrase, as one
                        where = T("period_to_date", "explain_where", conditions=" and ".join(conds)) if conds else ""
                        return "", self._shift_phrase(shifts[0], " ".join(x for x in (verb, what) if x) + where), []
                    return verb, what, conds
                if name in ITER and len(a) == 2 and name in verbs:
                    return verbs[name], f"{explain(a[1], 1, hook)} for each row of {explain(a[0], 1, hook)}", []
                if name in verbs:
                    return verbs[name], explain(a[0], 1, hook), []
        return T("period_to_date", "explain_compute"), explain(x, 1, hook), []

    def shift_call(self, x, ctx: _Ctx):
        """A shift of the dates in view (library time_shift: DATEADD, SAMEPERIODLASTYEAR, PARALLELPERIOD,
        PREVIOUSxxx, NEXTxxx) -> (date Col, n, part): n periods back (negative: forward, as Incorta ago()'s rollBack).
        A review text when Incorta ago() cannot express it (a day shift, a number that is not a literal, another
        argument); None when x is not a shift call."""
        if not (isinstance(x, tuple) and x and x[0] == "func" and x[1] in SHIFT_FNS):
            return None
        name, a = x[1], x[2]
        date = self.column_arg(a[0], ctx) if a else None
        if not date:
            return T("time_shift", "review_date", function=name)
        d = Col(*date)

        def num(v):
            if v[0] == "num" and float(v[1]).is_integer():
                return int(v[1])
            if v[0] == "neg" and v[1][0] == "num" and float(v[1][1]).is_integer():
                return -int(v[1][1])
            return None

        if name in ("DATEADD", "PARALLELPERIOD"):
            if len(a) < 3:
                return T("time_shift", "review_date", function=name)
            n = num(a[1])
            p = TIME_PART.get(str(a[2][1]).upper()) if a[2][0] in ("name", "str") else None
            if n is None:
                return T("time_shift", "review_number", function=name)
            if not p:
                return T("time_shift", "review_date", function=name)
            if p == "Day":
                return T("time_shift", "review_day", function=name)
            if name == "PARALLELPERIOD":
                self.note(T("time_shift", "note_parallel"))
            return d, -n, p
        if name == "SAMEPERIODLASTYEAR":
            return d, 1, "Year"
        part, back = (PREVIOUS[name], 1) if name in PREVIOUS else (NEXT[name], -1)
        if part == "Day":
            return T("time_shift", "review_day", function=name)
        self.note(T("time_shift", "note_whole", function=name, which="previous" if back > 0 else "next",
                    part=part.lower()))
        return d, back, part

    def time_spec(self, name: str, a, ctx: _Ctx):
        """(date column, kind, n, part) for the time-intelligence filters Incorta's ago() / toDate() cover; a period to
        date over shifted dates (DATESxTD(<shift>(d))) adds (n, part) of the shift as a 7th item. A review text when a
        shift cannot be translated (shift_call); None for anything else."""
        if name in SHIFT_FNS:
            s = self.shift_call(("func", name, a), ctx)
            return s if s is None or isinstance(s, str) else (s[0], "ago", s[1], s[2])
        if name in ("DATESYTD", "DATESQTD", "DATESMTD"):
            shifted = self.shift_call(a[0], ctx) if a else None
            if isinstance(shifted, str):
                return shifted
            date = (shifted[0].table, shifted[0].column) if shifted else (self.column_arg(a[0], ctx) if a else None)
            if not date:
                return None
            year_end = None
            if len(a) > 1:
                if name != "DATESYTD" or len(a) > 2:
                    return None
                year_end, bad = year_end_arg(name, a[1])
                if bad:
                    self.review(bad)
                    return None
            spec = (Col(*date), "todate", 0, TO_DATE[name], False, year_end)
            return spec + ((shifted[1], shifted[2]),) if shifted else spec
        return None

    def switch(self, a, ctx: _Ctx):
        self.pattern("Conditional")
        if not a:
            return Null()
        first, rest = a[0], a[1:]
        default = self.tr(rest[-1], ctx) if len(rest) % 2 == 1 else Null()
        pairs = rest[:-1] if len(rest) % 2 == 1 else rest
        whens = []
        if first[0] == "bool" and first[1] is True or (first[0] == "func" and first[1] == "TRUE"):
            for i in range(0, len(pairs), 2):
                whens.append((self.cond(pairs[i], ctx), self.tr(pairs[i + 1], ctx)))
        else:
            subject = self.tr(first, ctx)
            for i in range(0, len(pairs), 2):
                whens.append((Bin("=", subject, self.tr(pairs[i], ctx)), self.tr(pairs[i + 1], ctx)))
        return Case(tuple(whens), default)

    def format_(self, a, ctx: _Ctx):
        x = self.tr(a[0], ctx)
        fmt = a[1][1] if len(a) > 1 and a[1][0] == "str" else None
        if fmt and fmt.strip() and all(ch.isalpha() or ch in " -/.,:" for ch in fmt) \
                and any(t in fmt for t in ("y", "m", "M", "d", "h", "H")):
            return Fn("TIMEFMT", (x, Lit(dax_date_format_to_strftime(fmt))))
        self.note(f"FORMAT(..., \"{fmt}\") is display formatting: set the number format in the BI tool instead.")
        m = re.fullmatch(r"(#,##0|#,0|0)(?:\.(0+))?(%)?", (fmt or "").strip())
        if m:                                              # FORMAT(x, "0.0%"): text with fixed decimals
            return Fn("NUMFMT", (x, Lit(len(m.group(2) or "")), Lit(bool(m.group(3))), Lit(m.group(1) != "0")))
        return Fn("TOSTRING", (x,))

    # ---- aggregation over tables -------------------------------------------------------------------
    def countrows(self, n, ctx: _Ctx):
        t = self.table_arg(n)
        if t:
            return self._corr("COUNT", Star(), t, False, None, ctx) if ctx.calc else Agg("COUNT", Star(), t, False, ctx.pred)
        if n[0] == "func" and n[1] == "FILTER" and len(n[2]) == 2:
            t = self.table_arg(n[2][0])
            if t:
                cond = self.cond(n[2][1], self._enter_row(ctx, t))
                if ctx.calc:
                    return self._corr("COUNT", Star(), t, False, cond, ctx)
                if self._sees_outer_row(ctx, t, cond):
                    return self.review("COUNTROWS over rows that depend on an outer row: needs a correlated subquery")
                return Agg("COUNT", Star(), t, False, and_(ctx.pred, cond))
        if n[0] == "func" and n[1] in ("VALUES", "DISTINCT") and n[2]:
            col = self.column_arg(n[2][0], ctx)
            if col:
                if ctx.calc:
                    return self._corr("COUNT", Col(*col), col[0], True, None, ctx)
                return Agg("COUNT", Col(*col), col[0], True, ctx.pred)
        return self.review("COUNTROWS over a computed table")

    def iterator(self, name: str, a, ctx: _Ctx):
        self.pattern("Iterator (row by row)")
        if len(a) < 2:
            return self.review(f"{name} needs a table and an expression")
        tbl, expr = a[0], a[1]
        t, filt = self.table_arg(tbl), None
        if not t and tbl[0] == "func" and tbl[1] == "FILTER" and len(tbl[2]) == 2:
            t = self.table_arg(tbl[2][0])
            filt = tbl[2][1]
        if not t:
            return self.review(f"{name} over a grouped or computed table: needs a GROUP BY subquery")
        ictx = self._enter_row(ctx, t)
        extra = self.cond(filt, ictx) if filt is not None else None
        row = self.tr(expr, replace(ictx, any_table=False))
        if has_agg(row):
            return self.review(f"{name} with a nested aggregation: needs a grouped subquery")
        if ctx.calc:
            return self._corr(ITER[name], row, t, False, extra, ctx)
        if self._sees_outer_row(ctx, t, row, extra):
            return self.review(f"{name} over rows that depend on an outer row: needs a correlated subquery")
        return Agg(ITER[name], row, t, False, and_(ctx.pred, extra))

    def _sees_outer_row(self, ctx: _Ctx, t: str, *irs) -> bool:
        """Inside another row context of a measure: do the rows of `t` depend on the outer row?"""
        if ctx.mode != "row" or ctx.calc:
            return False
        if any(row_cols(v) for _, v in ctx.vars):          # a VAR that holds a column of the outer row
            return True
        own = {t} | ((set(self.graph.reachable(t)) if self.graph else set()) - set(ctx.row_tables))
        return any(c.table not in own for ir in irs if ir is not None for c in row_cols(ir))

    def _enter_row(self, ctx: _Ctx, t: str) -> _Ctx:
        """Row context over table `t` (iterator or FILTER). Inside a calculated column the current row becomes
        the OUTER row: variables captured before, direct references to the other row tables and EARLIER all
        point to it (OuterCol), while references to `t` mean the rows being aggregated."""
        if not ctx.calc:
            return replace(ctx, mode="row", row_tables=ctx.row_tables + (t,))
        outer_tables = ctx.row_tables

        def to_outer(n):
            return OuterCol(n.table, n.column) if isinstance(n, Col) and n.table in outer_tables else n

        vars_ = tuple((name, transform(v, to_outer)) for name, v in ctx.vars)
        return replace(ctx, mode="row", calc=False, row_tables=(t,), vars=vars_, any_table=False,
                       outer=tuple(x for x in outer_tables if x != t), nested=outer_tables)

    def _corr(self, func: str, arg, table: str, distinct: bool, pred, ctx: _Ctx) -> CorrAgg:
        """Aggregate inside a calculated column: split its filter into correlation keys and inner conditions."""
        self.pattern("Aggregate per row (calculated column)")
        keys, inner, why = [], None, ""
        for c in conjuncts(pred):
            if not has_outer(c):
                inner = and_(inner, c)
            elif isinstance(c, Bin) and c.op == "=" and has_outer(c.left) != has_outer(c.right):
                keys.append((c.right, c.left) if has_outer(c.left) else (c.left, c.right))
            else:
                why = "per-row aggregate with a range condition on the current row (running total): needs a self-join"
        if has_outer(arg):
            why = "the aggregated expression uses the current row (EARLIER): needs a self-join"
        if func == "MEDIAN":
            self.note("MEDIAN per group: the SQL uses PERCENTILE_CONT(0.5) / percentile(x, 0.5) where the dialect has no MEDIAN.")
        return CorrAgg(func, arg, table, distinct, pred, tuple(keys), inner, ctx.host, why)

    def calculate(self, a, ctx: _Ctx):
        if not a:
            return Null()
        if ctx.calc:
            return self.review("CALCULATE in a calculated column (context transition): needs a grouped subquery")
        if ctx.mode == "row":                              # context transition: only a total nothing can filter survives it
            before = len(self.acc.reviews)
            inner = self._calculate(a, ctx)
            if is_constant(inner) or isinstance(inner, Review):
                return inner
            del self.acc.reviews[before:]
            return self.review("CALCULATE evaluated per row (context transition): needs a grouped subquery")
        return self._calculate(a, ctx)

    def _avar(self, ctx: _Ctx):
        def resolve(x, depth=0):
            while isinstance(x, tuple) and x and x[0] == "name" and depth < 10:
                v = next((e for n, e in reversed(ctx.avars) if n.lower() == str(x[1]).lower()), None)
                if v is None:
                    break
                x, depth = v, depth + 1
            return x
        return resolve

    def _calendar(self, node, ctx: _Ctx):
        """COUNTROWS / SUMX over the date table's rows in the anchor's period, no fact table (analyze/periods.py
        calendar_spec) -> CalendarCount: a column of the date table's MV, read as max(). None for anything else, or
        when its row condition does not translate."""
        from .periods import calendar_label, calendar_spec, date_key
        resolve = self._avar(ctx)
        spec = calendar_spec(node, resolve, lambda n: self.column_arg(n, ctx), self.table_arg,
                             lambda c: date_key(self.idx.model, c))
        if spec is None:
            return None
        before = (len(self.acc.reviews), len(self.acc.notes))
        rctx = replace(ctx, mode="row", host=spec.table, row_tables=(spec.table,), pred=None, any_table=False)
        cond = None
        for c in spec.conds:
            cond = and_(cond, self.cond(resolve(c), rctx))
        arg = self.tr(resolve(spec.arg), rctx) if spec.arg is not None else None
        if any(isinstance(n, (Review, Agg, CorrAgg, Scalar, Total, TimeShift, Lookup, OuterCol))
               for x in (cond, arg) if x is not None for n in walk(x)):
            del self.acc.reviews[before[0]:]
            del self.acc.notes[before[1]:]
            return None
        d = Col(*spec.date)
        key = f"{spec.func}|{spec.part}|{'todate' if spec.todate else 'period'}|{d!r}|{cond!r}|{arg!r}"
        label = calendar_label(spec, lambda n: (self.idx.column(n[1], n[2]) or (None, None))[1])
        self.pattern("Calendar period count")
        if spec.anchor == "SELECTEDVALUE":
            self.note(f"the period reads SELECTEDVALUE({d.table}[{d.column}]): with several dates selected Power BI has "
                      f"no anchor (blank); Incorta reads the insight's dates")
        return CalendarCount(spec.table, key, label, d, spec.part, spec.todate, spec.func,
                             Hidden(arg) if arg is not None else None, Hidden(cond) if cond is not None else None)

    def _period(self, a, ctx: _Ctx):
        """A hand-written period filter (analyze/periods.py): period to date, or the whole period n back of the
        anchor -> TimeShift (Incorta toDate() / ago(), the period MV per insight). None for anything else."""
        from .periods import calculate_spec
        resolve = self._avar(ctx)
        spec = calculate_spec(a, resolve, lambda n: self.column_arg(n, ctx), self.table_arg)
        if spec is None:
            return None
        d = Col(*spec.date)
        node = TimeShift(self.tr(a[0], ctx), d, spec.kind, spec.n, spec.part, spec.whole)
        if spec.move:                                      # the previous year's period to date
            m = spec.move
            n, part = (m // 12, "Year") if m % 12 == 0 else (m // 3, "Quarter") if m % 3 == 0 else (m, "Month")
            node = TimeShift(node, d, "ago", n, part)
        self.pattern("Time intelligence")
        if spec.anchor == "SELECTEDVALUE":
            self.note(f"the date filter reads SELECTEDVALUE({d.table}[{d.column}]): with several dates selected Power BI "
                      f"has no anchor (blank); Incorta reads the insight's date")
        return node

    def _calculate(self, a, ctx: _Ctx):
        period = self._period(a, ctx)
        if period is not None:
            return period
        expr, filters = a[0], a[1:]
        tfilters = []                                      # (table, condition) of FILTER(table, condition)
        new = keep = independent = shift = removed = None
        pctx = replace(ctx, mode="row", any_table=True)
        for f in filters:
            kind, payload = self.filter_arg(f, pctx)
            if kind == "pred":                             # the filters of one CALCULATE all apply together
                new = and_(new, payload)
            elif kind == "keep":
                keep = and_(keep, payload)
            elif kind == "tkeep":
                tfilters.append(payload)
            elif kind == "all":
                if independent:
                    return self.review("two FILTER(ALL(...)) in one CALCULATE")
                independent = payload
            elif kind == "time":
                if shift:
                    return self.review("two time-intelligence filters in one CALCULATE")
                shift = payload
            elif kind == "total":
                tables, cols, rkind, kept = removed or ((), (), payload[2], ())
                if rkind != payload[2]:
                    return self.review("ALL / REMOVEFILTERS and ALLSELECTED in one CALCULATE: needs a separate dataset")
                if removed and (kept or payload[3]):
                    return self.review("ALLEXCEPT together with another filter removal: needs a separate dataset")
                removed =(tables + tuple(x for x in payload[0] if x not in tables),
                           cols + tuple(x for x in payload[1] if x not in cols), rkind, kept + payload[3])
            elif kind == "none":
                continue
            else:
                return self.review(payload)
        if independent and (new is not None or keep is not None or tfilters):
            return self.review("FILTER(ALL(...)) combined with other filters: needs a separate dataset")
        if removed and removed[2] == "ALLSELECTED" and self._without(ctx.pred, removed) != ctx.pred:
            return self.review("ALLSELECTED under an outer CALCULATE that filters the same columns: ALLSELECTED uses the "
                               "filters of the visual's query, not those of the outer CALCULATE; check in Power BI")
        pred = self._without(ctx.pred, removed) if removed else ctx.pred
        if tfilters:                                       # FILTER(T) sees the outer filters on T and what it looks up
            seen = set()
            for t, _ in tfilters:
                seen |= {t} | (set(self.graph.reachable(t)) if self.graph else set())
            held = [c for c in conjuncts(ctx.pred) if row_cols(c) and {x.table for x in row_cols(c)} <= seen]
        else:
            held = []
        outer, pred = pred, override(pred, new)
        lost = [c for c in conjuncts(outer) if c not in conjuncts(pred)]
        if any(c in ctx.tkeep for c in lost):
            return self.review("a CALCULATE filter replaces one column of an outer FILTER(table): needs a separate dataset")
        for c in held:
            if c not in conjuncts(pred):
                pred = and_(pred, c)
        pred = and_(pred, keep)
        tkeep = tuple(c for c in ctx.tkeep if c in conjuncts(pred))
        for _, cond in tfilters:
            pred = and_(pred, cond)
            tkeep += tuple(conjuncts(cond))
        replaced = tuple(sorted((c.table, c.column) for c in row_cols(new))) if new is not None else ()
        ctx_in = replace(ctx, pred=pred, tkeep=tkeep)
        if independent and (shift or removed):
            return self.review("FILTER(ALL(...)) combined with time intelligence or REMOVEFILTERS")
        if shift or removed:
            inner = _replaces(self.tr(expr, ctx_in), replaced)
            if removed:
                inner = self._removal_total(inner, removed, may_be_constant=not (shift or tfilters))
                if isinstance(inner, Review):
                    return inner
            if shift:
                self.pattern("Time intelligence")
                inner = TimeShift(inner, *shift[:6])
                if inner.kind == "todate":
                    inner = self._ptd(inner)
                    if len(shift) > 6:                 # DATESxTD(<shift>(d)): the period to date of the moved dates
                        inner = self._shift(TimeShift(inner, inner.date, "ago", *shift[6]))
                else:
                    inner = self._shift(inner)
                if isinstance(inner, Review):
                    return inner
            if pred is not ctx.pred:
                self.pattern("Filtered aggregate (CALCULATE)")
            return inner
        if independent:
            table, cond = independent
            if has_agg(cond):
                return self.review(f"FILTER(ALL({table}), ...) compares rows with a value of the visual (running total): "
                                   f"needs a window function")
            inner = self.tr(expr, replace(ctx, pred=cond))
            agg_tables = {x.table for x in aggs_in(inner)}
            g = self._g()
            if (agg_tables == {table} and all(x.table in g.expanded(table) for x in cols_in(inner))
                    and not g.reverse_entry(g.expanded(table))):
                self.pattern("Filter-independent (ALL)")
                note = (f"ALL({table}) removes every filter on {table} and the tables it looks up, "
                        f"so this value ignores slicers and filters on them.")
                self.note(note)
                return Scalar(inner, table, note)
            # FILTER(ALL(T), cond) replaces every filter on expanded(T) with cond: a removal of T, then cond
            removal = ((table,), (), "ALL", ())
            inner = self.tr(expr, replace(ctx, pred=and_(self._without(ctx.pred, removal), cond)))
            if any(c.table not in g.expanded(a.table) for a in top_aggs(inner) for c in cols_in(a)):
                return self.review(f"FILTER(ALL({table}), ...) filters an aggregate of a table it cannot reach "
                                   f"(through {table}'s expanded table): needs a separate dataset")
            return self._removal_total(inner, removal, may_be_constant=True)
        if pred is not ctx.pred:
            self.pattern("Filtered aggregate (CALCULATE)")
        return _replaces(self.tr(expr, ctx_in), replaced)

    def _g(self) -> RelGraph:
        return self.graph if self.graph is not None else RelGraph([])

    def _removes(self, removed):
        tables, columns, _, kept = removed
        return self._g().removal(tables, columns, kept)

    def _without(self, pred, removed):
        """The filters of an outer CALCULATE that a removal (tables, columns, kind, kept) clears: a condition goes when
        every column it tests is cleared (ALL(T) clears T's expanded table)."""
        removes = self._removes(removed)
        out = None
        for c in conjuncts(pred):
            if not row_cols(c) or not all(removes(x.table, x.column) for x in row_cols(c)):
                out = and_(out, c)
        return out

    def _covers(self, removes, table: str) -> bool:
        """Does the removal clear every column of every table in expanded(table)?"""
        for t in self._g().expanded(table):
            cols = [c for (tt, c) in self.idx.columns if tt == t]
            if not (cols and all(removes(t, c) for c in cols)) and not (not cols and (removes.everything or t in removes.tables)):
                return False
        return True

    def _removal_total(self, inner, removed, may_be_constant: bool):
        """CALCULATE(inner, <removal>) after the removal cleared the outer filters it covers. One of:
        no effect (the removal meets no table that filters the aggregates) -> inner;
        Case 1, filter-independent (it clears every column of each aggregate's expanded table) -> a constant;
        Case 2, a total at a coarser grain -> Total (a window when its aggregates are additive);
        a removal or an aggregate reached through a bidirectional / many-to-many / one-to-one relationship -> Review."""
        tables, cols, rkind, kept = removed
        g, removes = self._g(), self._removes(removed)
        aggs = top_aggs(inner)
        hosts = list(dict.fromkeys(a.table for a in aggs))
        for t in hosts + [t for t in tables if t != "*"]:
            why = g.reverse_entry(g.expanded(t))
            if why:
                return self.review(f"filter removal through a {why}: check in Power BI")
        total = Total(inner, tables, cols, "", rkind, kept)
        what = removal_text(total)

        def meets(h):
            exp_h = g.expanded(h)
            return removes.everything or bool(removes.tables & exp_h) or any(c.table in exp_h for c in cols)
        if not aggs and is_constant(inner):
            return inner
        if aggs and not any(meets(h) for h in hosts):
            self.note(f"The removal on {what} clears no filter of the aggregated tables ({', '.join(hosts)}): no effect.")
            return inner
        blocked = any(isinstance(n, (Review, Total, Scalar, TimeShift, Rank, CorrAgg, Lookup)) for n in walk(inner))

        def constant(a) -> bool:                           # nothing the report filters can reach this aggregate
            return (self._covers(removes, a.table) and not (a.pred is not None and has_agg(a.pred))
                    and {c.table for c in cols_in(a)} <= g.expanded(a.table))
        if may_be_constant and rkind == "ALL" and aggs and not blocked and all(constant(a) for a in aggs):
            self.pattern("Filter-independent (ALL)")
            self.note(f"ALL / REMOVEFILTERS removes every filter on {', '.join(hosts)} and the tables it looks up, so "
                      f"this value ignores slicers and filters on them.")
            if len(hosts) == 1:
                return replace(total, independent=hosts[0])
            return transform(inner, lambda n: Total(n, tables, cols, n.table, rkind, kept) if isinstance(n, Agg) else n)
        if window_total_issue(total):
            self.pattern("Share of total (REMOVEFILTERS)")
            return total
        self.pattern("Total at a coarser grain (ALL)")
        if rkind == "ALLSELECTED":
            self.note(f"ALLSELECTED({what}) keeps the slicers and page filters (they stay in the WHERE); the SQL window "
                      f"removes only the visual's own grouping by {what}.")
        elif kept:
            self.note(f"ALLEXCEPT({what}): the total is a window over the visual's rows, partitioned by the visual's "
                      f"dimensions that ALLEXCEPT keeps or that lie outside the expanded table.")
        else:
            self.note(f"ALL / REMOVEFILTERS on {what}: the total is a window over the visual's rows, partitioned by the "
                      f"visual's dimensions except those (and the tables they look up).")
        return total

    def filter_arg(self, f, pctx: _Ctx):
        if f[0] == "func":
            name, a = f[1], f[2]
            if name == "FILTER" and len(a) == 2:
                tbl, cond = a
                t = self.table_arg(tbl)
                if t:                                      # rows of T in the current context: adds to its filters
                    return "tkeep", (t, self.cond(cond, replace(pctx, row_tables=(t,))))
                if tbl[0] == "func" and tbl[1] in ("ALL", "ALLNOBLANKROW", "REMOVEFILTERS") and tbl[2]:
                    ts = [self.table_arg(x) for x in tbl[2]]
                    if len(ts) == 1 and ts[0]:
                        return "all", (ts[0], self.cond(cond, replace(pctx, row_tables=(ts[0],))))
                    if all(x[0] in ("col", "ref") for x in tbl[2]):
                        return "pred", self.cond(cond, pctx)          # FILTER(ALL(col), cond) == boolean filter
                return "review", "FILTER over a computed table (VALUES, ALLSELECTED ...)"
            if name == "KEEPFILTERS" and a:
                kind, payload = self.filter_arg(a[0], pctx)
                if kind == "total":                        # every value, intersected with the current filter: nothing
                    self.note("KEEPFILTERS(ALL(...)) keeps the current filters (no total is computed); confirm in "
                              "Power BI if the result looks off.")
                    return "none", None
                self.note("KEEPFILTERS: the filter intersects instead of replacing; SQL does the same.")
                if kind == "all":
                    return "review", "KEEPFILTERS(FILTER(ALL(...))): needs a separate dataset"
                return ("keep" if kind == "pred" else kind), payload
            if name in ("REMOVEFILTERS", "ALL", "ALLSELECTED", "ALLNOBLANKROW"):
                kind = "ALLSELECTED" if name == "ALLSELECTED" else "ALL"   # ALLNOBLANKROW: as ALL, as a modifier
                if not a:
                    return "total", (("*",), (), kind, ())
                ts = [self.table_arg(x) for x in a]
                if all(ts):
                    return "total", (tuple(ts), (), kind, ())
                cols = [self.column_arg(x, pctx) for x in a]
                if all(cols):
                    return "total", ((), tuple(Col(*c) for c in cols), kind, ())
            if name == "ALLEXCEPT" and len(a) >= 2 and self.table_arg(a[0]):
                kept = [self.column_arg(x, pctx) for x in a[1:]]
                if all(kept):
                    return "total", ((self.table_arg(a[0]),), (), "ALL", tuple(Col(*c) for c in kept))
            if name in FILTER_MODIFIERS:
                return "review", f"{name}(...) removes filters: needs a window function or a separate dataset"
            if name in RELATIONSHIP_FNS:
                return "review", f"{name} changes how tables relate: build the join explicitly"
            if name in TIME_INTEL:
                self.pattern("Time intelligence")
                spec = self.time_spec(name, a, pctx)
                if isinstance(spec, str):
                    return "review", spec
                if spec:
                    return "time", spec
                return "review", f"time intelligence ({name}): needs a date-offset join to a date table"
            if name in ("VALUES", "DISTINCT", "SUMMARIZE", "CALCULATETABLE", "TOPN", "DATATABLE"):
                return "review", f"{name}(...) as a filter table"
        if f[0] in ("table", "name") and self.table_arg(f):
            return "review", "a whole table used as a filter"
        return "pred", self.cond(f, pctx)


def dax_date_format_to_strftime(fmt: str) -> str:
    """'MMM yyyy' -> '%b %Y' (longest token first, left to right)."""
    tokens = sorted(DATE_TOKENS, key=lambda t: -len(t[0]))
    out, i = [], 0
    while i < len(fmt):
        for tok, rep in tokens:
            if fmt.startswith(tok, i):
                out.append(rep)
                i += len(tok)
                break
        else:
            out.append(fmt[i])
            i += 1
    return "".join(out)


def _replaces(node, cols: tuple):
    """Note on every aggregate of `node` the columns whose filters the CALCULATE around it replaced."""
    if not cols:
        return node
    return transform(node, lambda n: replace(n, replaced=tuple(dict.fromkeys(n.replaced + cols))) if isinstance(n, Agg) else n)


def _guarded_division(c, then, other):
    """IF(d <> 0, n / d, BLANK()) and IF(d = 0, BLANK(), n / d) are just a NULL-safe division."""
    def is_zero_test(node, op):
        return (isinstance(node, Bin) and node.op == op and node.right == Lit(0)
                and isinstance(node.left, Fn) and node.left.name == "COALESCE" and node.left.args[1] == Lit(0))
    if is_zero_test(c, "<>") and isinstance(then, SafeDiv) and then.alt is None and then.den == c.left.args[0] \
            and isinstance(other, Null):
        return then
    if is_zero_test(c, "=") and isinstance(other, SafeDiv) and other.alt is None and other.den == c.left.args[0] \
            and isinstance(then, Null):
        return other
    return None


def _coalesce0(x):
    return x if isinstance(x, (Lit, Null)) else Fn("COALESCE", (x, Lit(0)))


# ----------------------------------------------------------------------------------------- explanation
_WORD = {"SUM": "sum of", "AVERAGE": "average of", "MIN": "minimum of", "MAX": "maximum of", "COUNT": "count of",
         "COUNTA": "count of", "DISTINCTCOUNT": "distinct count of", "MEDIAN": "median of"}


def _one_value_read(cond, then) -> bool:
    """IF(HASONEVALUE(c), VALUES(c) | DISTINCT(c), ...): the one value of c, as SELECTEDVALUE(c, ...) reads it."""
    return (isinstance(cond, tuple) and cond[:2] == ("func", "HASONEVALUE") and len(cond[2]) == 1
            and isinstance(then, tuple) and then[0] == "func" and then[1] in ("VALUES", "DISTINCT")
            and len(then[2]) == 1 and then[2][0] == cond[2][0] and then[2][0][0] == "col")


def explain(n, depth: int = 0, hook=None) -> str:
    """Plain-English template of a DAX expression (measure names kept, not expanded). `hook(node, depth)` may give the
    text of a node itself (None: the default), as the period-to-date sentence does (Translator._ptd_explain)."""
    if depth > 6:
        return "..."
    if hook is not None:
        own = hook(n, depth)
        if own is not None:
            return own
    k = n[0]
    if k == "num":
        return str(n[1])
    if k == "str":
        return f"'{n[1]}'"
    if k == "bool":
        return str(n[1]).upper()
    if k == "col":
        return f"{n[1]}[{n[2]}]"
    if k == "datepart":
        return f"{n[1][1]}[{n[1][2]}].[{n[2]}]"
    if k == "ref":
        return f"[{n[1]}]"
    if k in ("table", "name"):
        return str(n[1])
    if k == "neg":
        return f"-{explain(n[1], depth + 1, hook)}"
    if k == "not":
        return f"not ({explain(n[1], depth + 1, hook)})"
    if k == "var":
        return explain(n[2], depth + 1, hook) + " (using variables " + ", ".join(v for v, _ in n[1]) + ")"
    if k == "in":
        return f"{explain(n[1], depth + 1, hook)} in {explain(n[2], depth + 1, hook)}"
    if k == "tablector":
        return "{" + ", ".join(explain(x, depth + 1, hook) for x in n[1]) + "}"
    if k == "bin":
        words = {"+": "+", "-": "-", "*": "x", "/": "÷", "&": "&", "&&": "and", "||": "or"}
        return f"{explain(n[2], depth + 1, hook)} {words.get(n[1], n[1])} {explain(n[3], depth + 1, hook)}"
    if k == "func":
        name, a = n[1], n[2]
        ex = [explain(x, depth + 1, hook) for x in a]
        if name in _WORD and a:
            return f"{_WORD[name]} {ex[0]}"
        if name == "COUNTROWS" and a:
            return f"number of rows of {ex[0]}"
        if name == "CALCULATE" and a:
            return f"{ex[0]}" + (f" where {' and '.join(ex[1:])}" if len(ex) > 1 else "")
        if name == "FILTER" and len(a) == 2:
            inner = a[0]
            if inner[0] == "func" and inner[1] in ("ALL", "REMOVEFILTERS"):
                return f"all {explain(inner[2][0], depth + 1, hook) if inner[2] else ''} rows with {ex[1]} (ignoring report filters)"
            return f"{ex[0]} rows with {ex[1]}"
        if name == "DIVIDE" and len(a) >= 2:              # an operand that is itself an expression: in parentheses
            num, den = (f"({e})" if x[0] in ("bin", "neg") else e for x, e in zip(a[:2], ex[:2]))
            return f"{num} ÷ {den}" + (" (blank when divided by zero)" if len(a) == 2 else f" ({ex[2]} when divided by zero)")
        if name == "IF" and len(a) >= 2:
            return f"if {ex[0]} then {ex[1]}" + (f", otherwise {ex[2]}" if len(a) > 2 else ", otherwise blank")
        if name == "BLANK":
            return "blank"
        if name.endswith("X") and name[:-1] in ("SUM", "AVERAGE", "MIN", "MAX", "COUNT") and len(a) == 2:
            return f"{_WORD.get(name[:-1], name[:-1].lower())} {ex[1]} for each row of {ex[0]}"
        return f"{name}(" + ", ".join(ex) + ")"
    return str(n)


# ----------------------------------------------------------------------------------------- classification
def classify_measure(tr: Translation, ast_is_alias: bool, graph=None) -> tuple[str, str]:
    """Primary pattern and complexity (Low / Medium / High) of a translated measure."""
    ir = tr.ir
    if tr.status in ("Parse error", "Not found"):
        return "Could not parse", "High"
    if ast_is_alias:
        return "Alias", "Low"
    if tr.reviews:
        hard = [r for r in tr.reviews if not r.startswith(SQL_GAP_PREFIXES)]
        if "Time intelligence" in tr.patterns and not [r for r in hard if "time intelligence" not in r]:
            return "Time intelligence (needs review)", "High"
        if not hard and "Ranking (RANKX)" in tr.patterns:
            return "Ranking (needs review)", "High"
        if not hard and "Share of total (REMOVEFILTERS)" in tr.patterns:
            return "Share of total (needs review)", "High"
        return "Needs review", "High"
    if isinstance(ir, Lit):
        return "Constant", "Low"
    if any(isinstance(x, Scalar) or (isinstance(x, Total) and x.independent) for x in _walk_top(ir)):
        return "Filter-independent (ALL)", "Medium"        # anywhere, also inside an aggregate's filter
    if any(windowable_total(x) for x in _walk_top(ir)):
        return "Total at a coarser grain (ALL)", "Medium"
    aggs = aggs_in(ir)
    tables = {a.table for a in aggs}
    sel = _selector_aggs(ir) if lib().group("selector") & set(tr.functions) else set()
    grain = {a.table for a in aggs if a not in sel}          # a selection test is a condition, not a grain
    if graph and len(grain) > 1 and any(t2 in graph.reachable(t1) for t1 in grain for t2 in grain if t1 != t2):
        return "Mixed grain (fact + dimension)", "High"
    if graph and tables and all(graph.is_dimension(t) for t in tables):
        return "Dimension-grain aggregate", "Medium"
    if any(ago_ready(x) for x in _walk_top(ir)):
        return AGO_PATTERN, "Medium"
    if any(ptd_ready(x) for x in _walk_top(ir)):
        return PTD_PATTERN, "Medium"
    if "Iterator (row by row)" in tr.patterns:
        return "Iterator (row by row)", "Medium"
    if isinstance(ir, Agg):
        if ir.pred is not None:
            return "Filtered aggregate (CALCULATE)", "Low"
        return ("Distinct count" if ir.distinct else "Simple aggregate"), "Low"
    if isinstance(ir, SafeDiv) or (isinstance(ir, Bin) and ir.op == "/"):
        return "Ratio of aggregates", "Low"
    if isinstance(ir, Case):
        return "Conditional", "Medium"
    if isinstance(ir, (BlankArith, Bin)):
        return "Composite (arithmetic)", "Low"
    return "Expression", "Medium"


def _is_one_value_test(x) -> bool:
    """COUNT(DISTINCT c) = 1: HASONEVALUE(c), and the test of SELECTEDVALUE(c)."""
    return isinstance(x, Bin) and x.op == "=" and isinstance(x.left, Agg) and x.left.func == "COUNT" and         x.left.distinct and isinstance(x.left.arg, Col) and isinstance(x.right, Lit) and x.right.value == 1


def _selector_aggs(ir) -> set:
    """The aggregates that only read the visual's selection on a column (library function group `selector`, as the
    translator writes them): COUNT(DISTINCT c) = 1 (HASONEVALUE) and MAX(c) under that test (SELECTEDVALUE). An
    aggregate that also appears anywhere else in the measure is not one of them."""
    sel, other = [], []
    for x in walk(ir):
        if _is_one_value_test(x):
            sel.append(x.left)
        elif isinstance(x, Case):
            for c, v in x.whens:
                if _is_one_value_test(c) and isinstance(v, Agg) and v.func == "MAX" and v.arg == c.left.arg and                         v.table == c.left.table and v.pred == c.left.pred:
                    sel.append(v)
        if isinstance(x, Agg):
            other.append(x)
    for a in sel:
        other.remove(a)
    return {a for a in sel if a not in other}


def _walk_top(ir):
    from .ir import walk as _w
    return _w(ir, into_scalar=False)
