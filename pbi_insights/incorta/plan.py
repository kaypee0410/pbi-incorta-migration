"""Rule engine: the analysis of one .pbix → an Incorta build plan, following spec.md in this folder.

Every object of the Power BI model gets one Incorta home: a physical schema table (data file or SQL),
a physical formula column, a materialized view, a join, a business view column or formula, or an insight
formula. Each row carries a status (Proposed / Needs design / Not needed) and its reason, so a developer can
approve the plan row by row.

Measures have one rule engine: their home, Incorta function, checks and schema prerequisites come from
targets/incorta/homes.py, and the tab classes from targets/incorta/tabs.py (classify_tabs). This module keeps the tables,
joins and MVs, and `placement` (where the formula is written: an insight, a business view, an insight-grain MV).
Key and scope flags (TREATAS over a key set) become 0/1 columns on Y's source MV (_flag_columns).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import logging
import re
from collections import Counter

from ..analyze.dax_parser import walk as dax_walk
from ..analyze.dax_translate import ModelIndex, Translator, fiscal_start
from ..targets.incorta.adapter import note_advice
from ..targets.incorta.capabilities import gaps as incorta_gaps
from ..analyze.formulas import _Unsupported
from ..targets.incorta.formula import IncortaFormula
from ..analyze.graph import RelGraph
from ..analyze.ir import (Agg, Bin, CalendarCount, Case, Col, CorrAgg, Fn, Lit, Lookup, Rank, Review, SafeDiv, Scalar, Star, TimeShift,
                          Total, aggs_in, children, conjuncts, context_values, ptd_ready, top_aggs, transform, walk)
from ..extract.mquery import split_top_level
from ..library import T, lib
from . import sparksql
from .stack import StackFormula, check_stack, col_key, stack_sql

log = logging.getLogger(__name__)
MANUAL = "[MANUAL CHECK REQUIRED]"
PROPOSED, NEEDS_DESIGN, NOT_NEEDED = "Proposed", "Needs design", "Not needed"
BLOCKED = T("blocked", "status", refs="").strip()          # "Blocked by [X]": uses a measure that needs design


def is_open(status) -> bool:
    """A measure row that cannot be built yet: Needs design, or Blocked by a measure that does."""
    return status == NEEDS_DESIGN or str(status or "").startswith(BLOCKED)
TODO_HOME = lib().todo_home
_STACK = "\0stack"           # _stitch_one: the insight goes to a stacked fact MV
FILE_CONNECTORS = {"Csv.Document": "CSV file", "Excel.Workbook": "Excel workbook", "Json.Document": "JSON file",
                   "Xml.Tables": "XML file", "Parquet.Document": "Parquet file", "Folder.Files": "Folder of files"}
TYPE_MAP = {"text": "string", "whole number": "long", "int64": "long", "decimal number": "double",
            "fixed decimal number": "double", "double": "double", "date/time": "timestamp", "datetime": "timestamp",
            "date": "date", "time": "string", "true/false": "boolean", "boolean": "boolean", "binary": "binary"}
M_TYPE = {"type date": "date", "type datetime": "timestamp", "type datetimezone": "timestamp", "type text": "string",
          "type number": "double", "int64.type": "long", "type logical": "boolean", "currency.type": "double",
          "percentage.type": "double", "type time": "string", "number.type": "double", "decimal.type": "double",
          "double.type": "double", "single.type": "double", "int32.type": "long", "int16.type": "long",
          "int8.type": "long", "text.type": "string", "date.type": "date", "datetime.type": "timestamp",
          "datetimezone.type": "timestamp", "logical.type": "boolean"}
# Incorta / Spark type of each Power Query type (Decimal number -> DOUBLE, Whole number -> BIGINT, ...)
SPARK_TYPE = {"double": "DOUBLE", "long": "BIGINT", "date": "DATE", "string": "STRING", "timestamp": "TIMESTAMP",
              "boolean": "BOOLEAN"}
VISUAL_MAP = {
    "card": "KPI", "cardVisual": "KPI", "multiRowCard": "KPI (one per measure)", "kpi": "KPI", "gauge": "Gauge",
    "clusteredBarChart": "Bar chart", "stackedBarChart": "Stacked bar chart",
    "hundredPercentStackedBarChart": "100% stacked bar chart", "clusteredColumnChart": "Column chart",
    "stackedColumnChart": "Stacked column chart", "hundredPercentStackedColumnChart": "100% stacked column chart",
    "lineChart": "Line chart", "areaChart": "Area chart", "stackedAreaChart": "Stacked area chart",
    "lineClusteredColumnComboChart": "Combo chart (column + line)",
    "lineStackedColumnComboChart": "Combo chart (stacked column + line)", "pieChart": "Pie chart",
    "donutChart": "Donut chart", "scatterChart": "Scatter chart", "treemap": "Treemap", "map": "Map",
    "filledMap": "Map (filled)", "shapeMap": "Map (filled)", "tableEx": "Aggregated table", "table": "Aggregated table",
    "pivotTable": "Pivot table", "matrix": "Pivot table", "slicer": "Dashboard filter (prompt)",
    "funnel": "Funnel chart", "waterfallChart": "Waterfall chart", "ribbonChart": "Stacked column chart",
    "textbox": "Text (recreate by hand)", "image": "Image (recreate by hand)", "shape": "Shape (recreate by hand)",
    "basicShape": "Shape (recreate by hand)", "actionButton": "Button (not migrated)",
}
_REF = re.compile(r"^(.*)\[(.*)\]$")


class ResultSetFormula(IncortaFormula):
    """A measure's formula in the insight on a result set: an aggregate of a base measure reads the result set's
    column of that measure, sum(<rs>.<leaf>); inside a filter removal (Total) it reads the level-based total column,
    max(<rs>.<leaf>_All), which the result set computed before the removed-column filters choose rows."""

    def __init__(self, rs: str, leaves: list[tuple], own_total: str = "", rank_dims=None):
        super().__init__("incorta", rank_dims=rank_dims)
        self.rs, self.leaves, self.own_total = rs, leaves, own_total
        self._total = 0
        self.read: list[str] = []          # the base measures (result set columns) the formula reads

    @staticmethod
    def _key(a):
        return (a.func, a.arg, a.table, a.distinct, a.pred)

    def agg(self, a) -> str:
        leaf = next((n for x, n in self.leaves if self._key(x) == self._key(a)), None)
        if leaf is None:
            raise _Unsupported()
        if leaf not in self.read:
            self.read.append(leaf)
        return T("ignore_filter", "formula_total" if self._total else "formula_leaf", rs=self.rs, leaf=ident(leaf))

    def total(self, n) -> str:
        if self.own_total and not self._total:
            return T("ignore_filter", "formula_own_total", rs=self.rs, column=self.own_total)
        self._total += 1
        try:
            return self.r(n.expr)
        finally:
            self._total -= 1


def _blank_when(n, blank_aggs: set) -> bool:
    """Is the DAX expression BLANK when the aggregates in blank_aggs (repr) are BLANK? DIVIDE(BLANK, x) and
    DIVIDE(x, BLANK) are BLANK (no alternate result), BLANK * x and BLANK / x too, BLANK + BLANK only."""
    from ..analyze.ir import BlankArith
    if isinstance(n, Agg):
        return repr(n) in blank_aggs
    if isinstance(n, SafeDiv):
        return _blank_when(n.num, blank_aggs) or (n.alt is None and _blank_when(n.den, blank_aggs))
    if isinstance(n, (Bin, BlankArith)):
        if n.op in ("*", "/"):
            return _blank_when(n.left, blank_aggs) or _blank_when(n.right, blank_aggs)
        if n.op in ("+", "-"):
            return _blank_when(n.left, blank_aggs) and _blank_when(n.right, blank_aggs)
    return False


class MVPartFormula(IncortaFormula):
    """A measure's formula in an insight on an insight MV that stores additive parts: each aggregate reads its part,
    sum(<mv>.<part>) when the MV's extra grain columns (dashboard filter columns, distinct count keys) split it and
    max(<mv>.<part>) when they repeat it (the same value on every MV row of an insight row); min / max for MIN / MAX;
    sum(<sum>) / sum(<cnt>) for an average; distinct(if(<has> > 0, <key>, null)) for a distinct count. The measure's
    own expression combines them, so DIVIDE keeps its blank-on-zero rule."""

    def __init__(self, obj: str, parts: dict):
        super().__init__("incorta")
        self.obj, self.parts = obj, parts

    def agg(self, a) -> str:
        p = self.parts.get(repr(a))
        if p is None:
            raise _Unsupported()
        o, cols, k = self.obj, p["columns"], p["kind"]
        if k == "distinct":
            return T("additive_parts", "formula_distinct", object=o, has=cols[0], key=cols[1])
        if k in ("min", "max"):
            return T("additive_parts", "formula_minmax", func=k, object=o, column=cols[0])
        if k == "avg":
            s = T("additive_parts", "formula_part", read=p["read"], object=o, column=cols[0])
            c = T("additive_parts", "formula_part", read=p["read"], object=o, column=cols[1])
            return T("additive_parts", "formula_avg", sum=s, count=c)
        return T("additive_parts", "formula_part", read=p["read"], object=o, column=cols[0])


PM_MONTHS = dict(lib().param("prior_period_mv", "months"))
GRAIN_ORDER = ["Day", "Week", "Month", "Quarter", "Year"]          # finest first


def pm_suffix(n: int, part: str) -> str:
    """The column suffix of a prior-period shift: 1 Month -> PM, 1 Quarter -> PQ, 1 Year -> PY, 2 Month -> P2M."""
    if n == 1:
        return T("prior_period_mv", "suffix_one", part=part[0])
    return T("prior_period_mv", "suffix_n", n=n, part=part[0])


def months_shift(months: int) -> tuple:
    """A move of `months` months as (n, part): 12 -> (1, Year), 3 -> (1, Quarter), 2 -> (2, Month)."""
    return (months // 12, "Year") if months % 12 == 0 else (months // 3, "Quarter") if months % 3 == 0 else \
        (months, "Month")


def period_suffix(part: str, lag: int = 0, move: int = 0) -> str:
    """The column suffix of a period copy spec: YTD, QTD, MTD; through the previous month-end YTDL; the previous
    year's PY_YTD."""
    sfx = dict(lib().param("prior_period_mv", "todate_suffix"))[part]
    if lag:
        sfx = T("prior_period_mv", "suffix_lag", suffix=sfx)
    if move:
        sfx = T("prior_period_mv", "suffix_moved", prefix=pm_suffix(*months_shift(move)), suffix=sfx)
    return sfx


def period_kmin(lag: int, move: int) -> int:
    """The first month offset a fact row is copied to: the row itself carries its own period to date (k = 0) unless
    the period ends at the previous month-end (lag) or is moved (move)."""
    return lag if (lag or move) else 1


def period_copies(part: str, lag: int = 0, move: int = 0) -> float:
    """Average copies per fact row of one period spec (each row lands in the later months of its period)."""
    plen = PM_MONTHS[part]
    kmin = period_kmin(lag, move)
    return sum(max(0, (plen - 1 - pos) - kmin + 1) for pos in range(plen)) / plen


def pm_sql(source: str, columns: list[str], date: str, summed: list[str], shifts: list[tuple], dialect: str = "spark",
           date_type: str = "date", periods: list[tuple] = ()) -> str:
    """The prior-period / period MV: the current rows (Row_Type = 'current', each <col>_<suffix> = 0, except the
    period to date of a spec with no lag and no move, which the row carries itself) UNION ALL, for each shift (n,
    part), a copy of the rows with the date moved forward by the offset (Row_Type = 'prior_copy', the summed columns 0,
    <col>_<suffix> = the column), UNION ALL, for each period spec (part, lag, move), each row copied into the later
    months of its period (Row_Type = '<suffix>_copy', CROSS JOIN the month offsets). A dashboard filter on one month
    then selects the previous month's rows as <col>_PM and the period to date as sum(<col>_YTD); sums need no filter,
    counts keep Row_Type = 'current'."""
    def t(key, **kw):
        return T("prior_period_mv", key, **kw)

    def ts(x):
        return t("move_timestamp", moved=x) if date_type == "timestamp" else x

    def moved(k):
        months = shifts[k][0] * PM_MONTHS[shifts[k][1]]
        return ts(t("move_duckdb" if dialect == "duckdb" else "move_spark", date=date, months=months))
    sfx = [pm_suffix(n, part) for n, part in shifts]
    psfx = [period_suffix(*x) for x in periods]
    blocks = []
    for k in range(-1, len(shifts) + len(periods)):
        period = k >= len(shifts)
        sel = []
        for c in columns:
            if k >= 0 and c == date:
                if period:
                    part, lag, move = periods[k - len(shifts)]
                    sel.append(t("select_moved", column=c, moved=ts(t(
                        "move_duckdb_k" if dialect == "duckdb" else "move_spark_k", date=date, months=move))))
                else:
                    sel.append(t("select_moved", moved=moved(k), column=c))
            elif k >= 0 and c in summed:
                sel.append(t("select_zero", column=c))
            else:
                sel.append(c)
        for j, sf in enumerate(sfx):
            sel += [t("select_shifted" if j == k else "select_zero_shifted", column=c, suffix=sf) for c in summed]
        for j, sf in enumerate(psfx):
            own = (k == len(shifts) + j) or (k < 0 and not periods[j][1] and not periods[j][2])
            sel += [t("select_shifted" if own else "select_zero_shifted", column=c, suffix=sf) for c in summed]
        if k < 0:
            sel.append(t("row_type_current"))
            blocks.append(lib().sql("prior_period_block", what=t("block_current"), select=",\n  ".join(sel),
                                    source=source))
        elif not period:
            sel.append(t("row_type_copy"))
            blocks.append(lib().sql("prior_period_block", what=t("block_copy", n=shifts[k][0],
                                                                  part=shifts[k][1].lower()),
                                    select=",\n  ".join(sel), source=source))
        else:
            j = k - len(shifts)
            part, lag, move = periods[j]
            plen = PM_MONTHS[part]
            sel.append(t("row_type_period", suffix=psfx[j]))
            what = t("block_period", part=part.lower(), lag=t("note_period_lag") if lag else "",
                     move=t("note_period_move", months=move) if move else "")
            blocks.append(lib().sql("period_copy_block", what=what, select=",\n  ".join(sel), source=source,
                                    ks=", ".join(f"({i})" for i in range(plen)), kmin=period_kmin(lag, move),
                                    plen=plen, date=date))
    return t("union").join(blocks)


def period_check_sql(c: str, suffix: str, month: str, part: str, lag: int, move: int) -> str:
    """DuckDB: the months where sum(<c>_<suffix>) of the period MV (_pm) differs from the running sum of <c> over the
    fact's rows (_f) from the start of the period of (month - move) through (month - move - lag)."""
    unit = part.lower()
    return (f"WITH ms AS (SELECT {month} m, sum({c}) v FROM _f GROUP BY 1), "
            f"spine AS (SELECT CAST(unnest(generate_series((SELECT min(m) FROM ms), (SELECT max(m) FROM ms) + "
            f"INTERVAL 36 MONTH, INTERVAL 1 MONTH)) AS DATE) t), "
            f"exp AS (SELECT s.t, sum(ms.v) v FROM spine s JOIN ms ON ms.m <= s.t - INTERVAL ({move + lag}) MONTH "
            f"AND ms.m >= date_trunc('{unit}', s.t - INTERVAL ({move}) MONTH) GROUP BY 1 HAVING sum(ms.v) <> 0), "
            f"got AS (SELECT {month.replace('_f', '_pm')} t, sum({c}_{suffix}) v FROM _pm GROUP BY 1 "
            f"HAVING sum({c}_{suffix}) <> 0) "
            f"SELECT count(*) FROM got FULL JOIN exp ON got.t = exp.t WHERE got.t IS NULL OR exp.t IS NULL "
            f"OR abs(got.v - exp.v) > 1e-6 * greatest(1, abs(exp.v))")


def current_rows(ir, facts):
    """Every aggregate of a fact with a prior-period MV that is not a plain sum (counts, distinct counts, averages,
    min / max) keeps the current rows: Row_Type = 'current'. Sums need nothing: the copies hold 0."""
    if not facts or ir is None:
        return ir

    def fn(n):
        if isinstance(n, Agg) and n.table in facts and not (n.func == "SUM" and not n.distinct
                                                            and not isinstance(n.arg, Star)):
            cur = Bin("=", Col(n.table, "Row_Type"), Lit("current"))
            if n.pred is not None and cur in conjuncts(n.pred):
                return n
            return Agg(n.func, n.arg, n.table, n.distinct, cur if n.pred is None else Bin("AND", cur, n.pred),
                       n.replaced)
        return n
    return transform(ir, fn)


class PriorPeriodFormula(IncortaFormula):
    """A measure's formula in an insight on the prior-period MV (the fact's object): inside ago(n, part) a summed
    column of the fact reads <col>_<suffix>. Anything else in the shift (toDate, a shift of another size, a count)
    is not rendered."""

    def __init__(self, fact: str, shifts: list[tuple], summed: set, periods: list[tuple] = (), **kw):
        super().__init__("incorta", **kw)
        self.fact, self.shifts, self.summed, self.periods = fact, shifts, summed, list(periods)
        self.shift = None

    def col(self, c) -> str:
        if self.shift and c.table == self.fact and c.column in self.summed:
            return f"{super().col(c)}_{self.shift}"
        return super().col(c)

    def agg(self, a) -> str:
        if self.shift and (a.table != self.fact or a.func != "SUM" or isinstance(a.arg, Star) or a.distinct):
            raise _Unsupported()
        return super().agg(a)

    def time_shift(self, n) -> str:
        if self.shift:
            raise _Unsupported()
        spec = period_spec(n)
        if spec is not None:                       # period to date: <col>_YTD ... (the copies hold it)
            if spec[:3] not in self.periods:
                raise _Unsupported()
            self.shift, inner = period_suffix(*spec[:3]), spec[3]
        elif n.kind == "ago" and (n.n, n.part) in self.shifts and not isinstance(n.expr, TimeShift):
            self.shift, inner = pm_suffix(n.n, n.part), n.expr
        else:
            raise _Unsupported()
        try:
            return self.r(inner)
        finally:
            self.shift = None


def period_spec(n) -> tuple | None:
    """A period-to-date TimeShift (toDate, or the ago() of one: the previous year's) -> (part, lag, move, expr), else
    None."""
    if n.kind == "todate" and not isinstance(n.expr, TimeShift) and n.part in PM_MONTHS and not n.year_end:
        return n.part, n.n, 0, n.expr          # a fiscal year (year_end) is not a calendar period copy
    inner = n.expr if n.kind == "ago" and n.n > 0 and isinstance(n.expr, TimeShift) else None
    if inner is not None and inner.kind == "todate" and n.part in PM_MONTHS and inner.part in PM_MONTHS \
            and not isinstance(inner.expr, TimeShift) and not inner.year_end:
        return n.expr.part, n.expr.n, n.n * PM_MONTHS[n.part], n.expr.expr
    return None


def top_shifts(ir) -> list:
    """The outermost TimeShift nodes of an IR (a previous year's period to date is one: ago(toDate(...)))."""
    out = []

    def go(n):
        if isinstance(n, TimeShift):
            out.append(n)
            return
        for c in children(n):
            go(c)
    if ir is not None:
        go(ir)
    return out


def _removal_kinds(ir) -> set[str]:
    """Kinds (ALL, ALLSELECTED) of the filter removals in a measure."""
    return {n.kind for n in walk(ir) if isinstance(n, Total)} if ir is not None else set()


def ident(name: str) -> str:
    """Incorta-safe object / column name: letters, digits and underscores ("GP %" → GP_pct)."""
    s = str(name).replace("%", " pct ").replace("#", " num ").replace("$", " usd ").replace("&", " and ") \
        .replace("/", " per ").replace("+", " plus ")
    s = re.sub(r"[^0-9A-Za-z_]+", "_", s).strip("_")
    s = re.sub(r"_+", "_", s)
    if not s:                     # nothing Latin left (e.g. a Chinese name): stable placeholder, see is_placeholder
        return "X_" + hashlib.sha1(str(name).encode("utf-8")).hexdigest()[:6]
    return s if s[0].isalpha() else f"N_{s}"


def is_placeholder(name: str) -> bool:
    """ident() of a name with no Latin letters or digits: callers may find a better name (file, renamed column)."""
    return bool(re.fullmatch(r"X_[0-9a-f]{6}", str(name)))


def schema_name(stem: str) -> str:
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(stem))
    return ident(s).upper()


def parse_ref(text: str):
    m = _REF.match(str(text or "").strip())
    return (m.group(1).strip("'"), m.group(2)) if m else None


def one_line(text, limit: int = 400) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[: limit - 3] + "..."


class IncortaNames:
    """Power BI table / column → Incorta schema object / column names."""

    def __init__(self, schema: str, business_schema: str):
        self.schema = schema
        self.bs = business_schema
        self.objects: dict[str, str] = {}      # PBI table -> Incorta object insights and joins read (table or MV)
        self.raw: dict[str, str] = {}          # PBI table -> loaded Incorta table (file / SQL)
        self.mv_only: dict[str, set] = {}      # PBI table -> columns that exist only in its MV
        self.colmap: dict[tuple, str] = {}
        self.views: dict[str, str] = {}        # PBI table or display folder -> business view

    def column(self, table: str, col: str) -> str:
        key = (table, col)
        if key not in self.colmap:
            base, n = ident(col), 2
            taken = {v.lower() for (t, _), v in self.colmap.items() if t == table}
            name = base
            while name.lower() in taken:
                name, n = f"{base}_{n}", n + 1
            self.colmap[key] = name
        return self.colmap[key]

    def object(self, table: str) -> str:
        return f"{self.schema}.{self.objects.get(table, ident(table))}"

    def object_raw(self, table: str) -> str:
        return f"{self.schema}.{self.raw.get(table, self.objects.get(table, ident(table)))}"

    def object_for(self, table: str, cols) -> str:
        return self.object(table) if set(cols) & self.mv_only.get(table, set()) else self.object_raw(table)

    def full(self, table: str, col: str) -> str:
        return f"{self.object(table)}.{self.column(table, col)}"

    def bv(self, view: str, label: str) -> str:
        return f"{self.bs}.{ident(view)}.{ident(label)}"


class IncortaPlanner:
    def __init__(self, data: dict, schema: str | None = None, business_schema: str | None = None,
                 report_name: str | None = None):
        self.data = data
        self.model = data["model"]
        self.report = data["report"]
        self.sources = data.get("sources") or {}
        self.idx = ModelIndex(self.model)
        self.translator = Translator(self.idx, data.get("graph"))
        stem = report_name or re.sub(r"\.(pbix|pbit)$", "", str(data["summary"].get("file") or "Report"), flags=re.I)
        self.report_name = stem
        self.names = IncortaNames(schema or schema_name(stem), business_schema or ident(stem))
        self.measures = [m for m in data.get("measures", []) if m.get("scope") != "Not used"]
        self.mindex = {m["name"]: m for m in data.get("measures", [])}
        plans = [_plain(p) for p in data.get("plans", [])]
        self.plans = [p for p in plans if p.get("approach") != "Static"]
        self.static = [p for p in plans if p.get("approach") == "Static"]
        self.tables = {t["name"]: t for t in self.model.get("tables", []) if not t.get("auto_date")}
        self.cols = {(c["table"], c["column"]): c for c in self.model.get("columns", []) if not c.get("auto_date")}
        self.used: dict[tuple, set] = {}
        self.decisions: list[dict] = []
        self.checks: list[dict] = []
        self.today = dt.date.today().isoformat()

    # ------------------------------------------------------------------------------------------ helpers
    def is_calc(self, t: str, c: str) -> bool:
        return bool((self.cols.get((t, c)) or {}).get("dax"))

    def ctype(self, t: str, c: str) -> str:
        col = self.cols.get((t, c)) or {}
        src = self.sources.get(t, {}).get("m") or {}
        for name, mt in src.get("types") or []:
            if str(name).lower() in (c.lower(), str(col.get("source_column") or "").lower()):
                return M_TYPE.get(str(mt).lower().strip(), TYPE_MAP.get(str(col.get("data_type", "")).lower(), "string"))
        return TYPE_MAP.get(str(col.get("data_type", "")).lower(), "string")

    def changed_types(self, t: str) -> dict:
        """Model column -> Spark type, from the query's Changed Type (Table.TransformColumnTypes) steps; a later step
        wins. Calculated columns and `type any` are left out."""
        out = {}
        src = self.sources.get(t, {}).get("m") or {}
        for name, mt in src.get("types") or []:
            typ = M_TYPE.get(str(mt).lower().strip())
            col = next((c for (tt, c), col in self.cols.items() if tt == t and str(name).lower()
                        in (c.lower(), str(col.get("source_column") or "").lower())), None)
            if typ and col and not self.is_calc(t, col):
                out[col] = SPARK_TYPE[typ]
        return out

    def _type_note(self, name: str, row: dict):
        """Source Map note: the Changed Type casts and where they are applied."""
        casts = self.changed_types(name)
        if not casts:
            return
        listed = ", ".join(f"{self.names.column(name, c)} -> {t}" for c, t in casts.items())
        if row.get("pq_mv"):
            row["notes"].append(f"Changed Type casts, in MV {row['pq_mv']}: {listed}")
        else:
            row["notes"].append(f"Changed Type types: {listed}. Set them as the column types of the physical table "
                                f"(its dataset SQL runs in the source database's own SQL); an MV over the table casts "
                                f"them in Spark SQL")

    def add_used(self, t: str, c: str, why: str):
        if (t, c) in self.cols:
            self.used.setdefault((t, c), set()).add(why)

    def decision(self, topic, decision, options, recommendation, reason, source="Rule", *, rule: str,
                 about=()):
        """A Decision Log entry. `key` (decisions.key: the rule id + the objects it is about, never the text) is what
        a recorded decision file names; `id` (D#) is the row number of this run."""
        from .decisions import key as decision_key
        d = {"id": f"D{len(self.decisions) + 1}", "key": decision_key(rule, about), "round": 1, "topic": topic,
             "decision": decision, "options": options, "recommendation": recommendation, "reason": reason,
             "owner": "", "date": self.today, "status": PROPOSED, "source": source}
        self.decisions.append(d)
        return d["id"]

    def check(self, obj, issue, impact, action, risk="Medium", *, rule="other", cause=None, insights=(), measures=()):
        """One Manual Check. rule (a pattern id) and cause (its reason without the affected lists) group the checks
        (group_checks); insights / measures are what it affects."""
        c = {"id": f"MC{len(self.checks) + 1}", "object": obj, "issue": issue, "impact": impact, "risk": risk,
             "action": action, "rule": rule, "cause": cause or issue, "insights": list(dict.fromkeys(insights)),
             "measures": list(dict.fromkeys(measures))}
        self.checks.append(c)
        return c["id"]

    def formula(self, ir, level_dims=None, rank_dims=None, inline=False, plan=None):
        scope = {(d["table"], d["column"]) for d in plan.get("dims") or []} if plan is not None else None
        f = IncortaFormula("incorta", namer=self.names.full, key_of=self.key_of, level_dims=level_dims,
                        rank_dims=rank_dims, typer=self.ctype, pv=self._pv_refs(plan), scope=scope,
                        reads=getattr(self, "_read_subst", None))
        try:
            return f.r(current_rows(ir, getattr(self, "pm", None))), f.used
        except _Unsupported:
            return None, f.used

    def _pv_refs(self, plan=None) -> dict:
        """(table, column) -> how a formula reads its presentation variable (selector cases ii / iii), except for the
        insight's own grouping columns, where SELECTEDVALUE is the row's value (case i)."""
        eng = getattr(self, "home_engine", None)
        if eng is None or not eng.pvs:
            return {}
        dims = {(d["table"], d["column"]) for d in (plan or {}).get("dims") or []}
        return {c: lib().pv_ref(e["name"]) for c, e in eng.pvs.items() if c not in dims}

    def _m2m_checks(self):
        """One High Manual Check per column that crosses a many-to-many relationship (m2m_slicer prerequisites of
        the tabs), with the measures it affects."""
        seen: dict[tuple, list] = {}
        for t in self.tab_closure.get("tabs", []):
            for p in t.get("schema_prereqs") or []:
                if p["type"] != "m2m_slicer":
                    continue
                key = (tuple(p["columns"][0]), p.get("relationship", ""), p.get("fact", ""), p.get("kind", ""))
                ms = seen.setdefault(key, [])
                ms += [m for m in p.get("measures") or [] if m not in ms]
        for (col, rel, fact, kind), ms in seen.items():
            column = f"{col[0]}[{col[1]}]"
            issue = T("m2m_slicer", "check", manual=MANUAL, kind=kind, column=column, relationship=rel, fact=fact)
            self.check(column, issue, ", ".join(ms), T("m2m_slicer", "action"), "High", rule="m2m_slicer",
                       cause=issue.replace(MANUAL, "").strip(), measures=ms)

    def pv_type(self, t: str, c: str) -> str:
        """A presentation variable's type from its column: date / long / double / string."""
        typ = self.ctype(t, c)
        return "date" if typ in ("date", "timestamp") else typ if typ in ("long", "double") else "string"

    def _reads_pv(self, mn: str) -> bool:
        """The measure reads a presentation variable: its formula does, or its expression (measures expanded) has a
        one-value read (SELECTEDVALUE / HASONEVALUE guard) of a column a variable is bound to (also without a formula)."""
        row = next((r for r in self.measure_rows if r["measure"] == mn), None) or {}
        if "pv" in row.get("features", []):
            return True
        eng = getattr(self, "home_engine", None)
        tr = (self.mindex.get(mn) or {}).get("translation")
        if eng is None or not eng.pvs or tr is None or tr.ir is None:
            return False
        from ..analyze.formulas import _is_one_value_guard
        return any(isinstance(n, Case) and n.whens and _is_one_value_guard(n.whens[0][0])
                   and any(isinstance(x, Col) and (x.table, x.column) in eng.pvs for x in walk(n.whens[0][0]))
                   for n in walk(tr.ir))

    def _period_column(self, t: str, c: str) -> bool:
        """A date / period column: its variable's type is date, or a word of its name is a period word
        (targets/incorta/capabilities.yaml presentation_variables.period_words)."""
        words = set(re.findall(r"[a-z]+", re.sub(r"([a-z])([A-Z])", r"\1 \2", c).lower()))
        return self.pv_type(t, c) == "date" or bool(words & set(lib().pv["period_words"]))

    def presentation_variables(self) -> list[dict]:
        """The presentation variables the formulas read (selector cases ii / iii), each typed from its column with the
        column's values and SELECTEDVALUE's alternate as default. The slicer on the column is either driven by the
        variable (option a: `column = $<name>`, single-select) or a normal multi-select filter plus a separate prompt
        (option b): one Decision Log entry per report, default (a) for date / period columns and (b) for the others;
        pv_filters() writes the filters from it (again after recorded decisions). A measure reading a variable inside
        a result set is a Manual Check (library/targets/incorta/capabilities.yaml)."""
        eng = getattr(self, "home_engine", None)
        out, defaults = [], {}
        for (t, c), e in sorted((eng.pvs if eng else {}).items()):
            ref = lib().pv_ref(e["name"])
            flts = [f for f in self.filters if (f["table"], f["column"]) == (t, c)]
            default = "a" if self._period_column(t, c) else "b"
            for f in flts:
                f.setdefault("field", self._bv_col(t, c))
                f.setdefault("notes", [])
                mode = str(f.get("mode") or "")
                if mode and mode.lower() not in ("basic", "dropdown"):
                    single = T("selector_filter_pv", "range_note", column=f"{t}[{c}]", visual=f.get("visual", ""), mode=mode)
                elif not f.get("single") and not lib().pv["multi_select"]:
                    single = T("selector_filter_pv", "single_note", column=f"{t}[{c}]", visual=f.get("visual", ""))
                else:
                    single = ""
                f.update(pv=e["name"], pv_default=default, pv_single=single)
            if flts:
                defaults[f"{t}[{c}]"] = default
            out.append({"name": e["name"], "table": t, "column": c, "bound_to": f"{t}[{c}]",
                        "kind": ", ".join(e["kinds"]), "type": self.pv_type(t, c),
                        "values": T("selector_filter_pv", "values", source=self.names.full(t, c)),
                        "default": ", ".join(e["defaults"]), "reference": ref, "filters": [],
                        "measures": list(e["measures"]), "notes": []})
        # slicers on parameter tables (no active relationship): a prompt only, never a dashboard filter
        by_col: dict[tuple, list] = {}
        for x in getattr(self, "prompts", []):
            by_col.setdefault((x["table"], x["column"]), []).append(x)
        pvs = {(v["table"], v["column"]): v for v in out}
        for (t, c), xs in sorted(by_col.items()):
            v = pvs.get((t, c))
            if v is None:
                snake = re.sub(r"[^a-z0-9]+", "_", f"{t} {c}".lower()).strip("_") or "t"
                e = {"name": T("selector_filter_pv", "name", column=snake), "kinds": [], "defaults": [], "measures": []}
                v = {"name": e["name"], "table": t, "column": c, "bound_to": f"{t}[{c}]",
                     "kind": "", "type": self.pv_type(t, c),
                     "values": T("selector_filter_pv", "values", source=self.names.full(t, c)),
                     "default": T("selector_filter_pv", "default_blank"), "reference": lib().pv_ref(e["name"]),
                     "filters": [], "measures": [], "notes": []}
                out.append(v)
            v["prompt_only"] = True
            v["kind"] = ", ".join([k for k in [v["kind"], T("parameter_prompt", "kind")] if k])
            v["prompts"] = sorted({x["tab"] for x in xs})
            v["filters"] = [T("parameter_prompt", "filter", tab=tab, ref=v["reference"]) for tab in v["prompts"]]
            v["notes"] = [T("parameter_prompt", "note", column=f"{t}[{c}]")] + (
                [] if v["measures"] else [T("parameter_prompt", "unread", column=f"{t}[{c}]")])
        out.sort(key=lambda v: (v["table"], v["column"]))
        if defaults:
            opt = {"a": T("selector_filter_pv", "option_a"), "b": T("selector_filter_pv", "option_b")}
            self.decision(T("selector_filter_pv", "decision_topic"),
                          T("selector_filter_pv", "decision", n=sum(1 for f in self.filters if f.get("pv")),
                            filters=", ".join(defaults),
                            defaults=", ".join(f"{k} {opt[v]}" for k, v in defaults.items())),
                          T("selector_filter_pv", "decision_options"),
                          T("selector_filter_pv", "decision_recommendation"),
                          T("selector_filter_pv", "decision_reason"), rule="selector_filter_pv")
            self.decisions[-1]["pv_defaults"] = defaults
        for i in self.insight_rows:
            rs = i.get("result_set_spec") or {}
            in_rs = [mn for mn in rs.get("formulas") or {} if self._reads_pv(mn)]
            if in_rs and not lib().pv["result_sets"]:
                issue = T("selector_filter_pv", "result_set", manual=MANUAL, measures=", ".join(in_rs), insight=i["id"])
                i["notes"].append(issue)
                self.check(i["id"], issue.replace(MANUAL, "").strip(), T("selector_filter_pv", "result_set_impact"),
                           T("selector_filter_pv", "result_set_action"), "High", rule="selector_filter_pv",
                           cause=T("selector_filter_pv", "result_set_cause"), insights=[i["id"]], measures=in_rs)
        return out

    def key_of(self, table: str) -> str | None:
        t = self.table_rows.get(table) if hasattr(self, "table_rows") else None
        if t and t.get("key"):
            return self.names.full(table, t["key_cols"][0])
        return None

    # ------------------------------------------------------------------------------------------ build
    def build(self) -> dict:
        self._tab_engine()
        self._used_by_report()
        self._calc_closure()
        self.joins = self._joins()
        self._calc_closure()
        self._power_query_graph()
        self.table_rows = self._tables()
        self.formula_cols, self.mvs = self._calc_columns()
        self.mvs = self._pq_mvs() + self.mvs
        self._flag_columns()
        self._calendar_columns()
        self._pm_mvs()
        self._link_joins()
        self.measure_rows = self._measures()
        self._insight_mvs()
        self.insight_rows, self.filters = self._insights()
        self._stitch()
        self.reach_before = self._filter_reach()
        self._fix_filter_reach(self.reach_before)
        self.reach_after = self._filter_reach()
        self._reach_checks(self.reach_after)
        self.bs_rows = self._business_schema()
        self._model_decisions()
        self._never_blank()
        return self._result()

    def _never_blank(self):
        """Decision Log entries for measures that keep rows without fact rows in Power BI (incorta/neverblank.py)."""
        from .neverblank import add_decisions
        try:
            add_decisions(self)
        except Exception as ex:  # noqa: BLE001 - a rule failure never stops the plan, and is never silent
            self.rule_error("never_blank", ex)

    def rule_error(self, rule: str, ex: Exception) -> None:
        """A rule that failed on this report: logged and kept in plan["rule_errors"] (the run's warnings, the corpus
        reconcile output), so a guard that fires is seen and fixed at its root (CLAUDE.md: robustness)."""
        text = lib().decision_text("rule_error", rule=rule, error=f"{type(ex).__name__}: "
                                   f"{str(ex).splitlines()[0][:200]}" if str(ex) else type(ex).__name__)
        log.warning("%s", text)
        self.__dict__.setdefault("rule_errors", []).append(text)

    # ---- step 1: what the report uses -------------------------------------------------------------------
    def _used_by_report(self):
        for p in self.plans:
            for d in p.get("dims") or []:
                self.add_used(d["table"], d["column"], p["id"])
                if d.get("sort_by"):
                    self.add_used(d["table"], d["sort_by"], f"{p['id']} (sort)")
            for ln in p.get("lineage") or []:
                if ln.get("column"):
                    self.add_used(ln["column"][0], ln["column"][1], p["id"])
        for v in self.report.get("visuals", []):
            for f in v.get("visual_filters") or []:
                if f.get("field_kind") == "Column":
                    self.add_used(f.get("table"), f.get("field"), "visual filter")
        for pg in self.report.get("pages", []):
            for f in pg.get("filters") or []:
                if f.get("field_kind") == "Column":
                    self.add_used(f.get("table"), f.get("field"), f"page filter {pg.get('name')}")
        for f in self.report.get("report_filters") or []:
            if f.get("field_kind") == "Column":
                self.add_used(f.get("table"), f.get("field"), "report filter")
        for m in self.measures:
            for bc in m.get("base_columns") or []:
                ref = parse_ref(bc)
                if ref:
                    self.add_used(ref[0], ref[1], f"measure {m['name']}")
        for t in self.tab_closure.get("tabs", []):     # a flag reads X and writes on Y: both are built
            for pr in t.get("schema_prereqs", []):
                if pr["type"] in ("key_flag", "scope_flag"):
                    for tc in pr["columns"]:
                        self.add_used(tc[0], tc[1], f"flag {pr.get('column') or ''}")

    def _calc_closure(self):
        changed = True
        while changed:
            changed = False
            for (t, c) in list(self.used):
                col = self.cols.get((t, c)) or {}
                if col.get("sort_by") and (t, col["sort_by"]) not in self.used:
                    self.add_used(t, col["sort_by"], f"sort of {c}")
                    changed = True
                if not col.get("dax"):
                    continue
                for ref in self.translator.calc_column(t, c).column_refs:
                    r = parse_ref(ref)
                    if r and r not in self.used and r in self.cols:
                        self.add_used(r[0], r[1], f"{t}[{c}]")
                        changed = True

    # ---- step 3: joins ----------------------------------------------------------------------------------
    def _concat_shape(self, t, c):
        if not self.is_calc(t, c):
            return None
        ir = self.translator.calc_column(t, c).ir
        if isinstance(ir, Fn) and ir.name == "CONCAT" and all(isinstance(a, (Col, Lit)) for a in ir.args):
            cols = [a for a in ir.args if isinstance(a, Col)]
            if cols and all(x.table == t and not self.is_calc(t, x.column) for x in cols):
                shape = tuple("C" if isinstance(a, Col) else ("L", a.value) for a in ir.args)
                return shape, [x.column for x in cols]
        return None

    def _uses_userelationship(self, r) -> bool:
        for m in self.measures:
            dax = m.get("dax") or ""
            if "USERELATIONSHIP" in dax.upper() and r["from_column"].lower() in dax.lower():
                return True
        return False

    def _joins(self) -> list[dict]:
        used_tables = {t for t, _ in self.used}
        out = []
        for r in self.model.get("relationships", []):
            if r.get("auto_date"):
                continue
            child, parent = r["from_table"], r["to_table"]
            card = f"{r.get('from_cardinality')}-to-{r.get('to_cardinality')}"
            if r.get("from_cardinality") == "one" and r.get("to_cardinality") == "many":
                child, parent = parent, child
            ccol, pcol = (r["from_column"], r["to_column"]) if child == r["from_table"] else (r["to_column"], r["from_column"])
            desc = (f"{r['from_table']}[{r['from_column']}] → {r['to_table']}[{r['to_column']}] "
                    f"({card}, {'both directions' if str(r.get('cross_filter')).lower().startswith('both') else 'single'}"
                    f", {'active' if r.get('active') else 'inactive'})")
            j = {"pbi_relationship": desc, "child_table": child, "parent_table": parent, "child_pbi": [ccol],
                 "parent_pbi": [pcol], "type": "Left outer (child → parent)", "alias": "", "notes": [],
                 "status": PROPOSED}
            if child not in used_tables or parent not in used_tables:
                j["status"], j["notes"] = NOT_NEEDED, ["one side is not used by any insight or measure"]
                out.append(j)
                continue
            if not r.get("active"):
                if self._uses_userelationship(r):
                    alias = f"{ident(parent)}_{ident(ccol)}"
                    j["alias"] = alias
                    j["notes"].append(f"inactive in Power BI and used with USERELATIONSHIP: join to alias {alias}")
                else:
                    j["status"] = NOT_NEEDED
                    j["notes"].append("inactive in Power BI and no measure activates it (USERELATIONSHIP): no join "
                                      "or alias needed")
                    out.append(j)
                    continue
            if r.get("from_cardinality") == "many" and r.get("to_cardinality") == "many":
                j["status"] = NEEDS_DESIGN
                j["notes"].append("many-to-many: use a bridge table as the common parent and set the base table")
            if str(r.get("cross_filter")).lower().startswith("both"):
                j["notes"].append("both directions in Power BI: Incorta joins filter child → parent only; set the base "
                                  "table on insights that filter the other way")
            cs, ps = self._concat_shape(child, ccol), self._concat_shape(parent, pcol)
            if cs and ps and cs[0] == ps[0]:
                j["child_pbi"], j["parent_pbi"] = cs[1], ps[1]
                j["composite_from"] = (ccol, pcol)
                j["notes"].append(f"{child}[{ccol}] and {parent}[{pcol}] concatenate the same columns: composite join "
                                  f"on {', '.join(cs[1])} = {', '.join(ps[1])} (no key column to build)")
            for c in j["child_pbi"]:
                self.add_used(child, c, "join")
            for c in j["parent_pbi"]:
                self.add_used(parent, c, "join (key)")
            out.append(j)
        return out

    # ---- step 1 + 2: tables ------------------------------------------------------------------------------
    def _pq_steps(self, t: str) -> list[tuple]:
        expr = (self.tables.get(t) or {}).get("m_expression") or ""
        m = re.match(r"\s*let\s+(.*)\s+in\s+(.*?)\s*$", expr, re.S)
        if not m:
            return []
        steps = []
        for part in split_top_level(m.group(1)):
            name, _, val = part.partition("=")
            name = name.strip()
            name = name[2:-1] if name.startswith('#"') else name
            fn = re.match(r"([A-Za-z_][\w\.]*)\s*\(", val.strip())
            steps.append((name, fn.group(1) if fn else "Expression", val.strip()))
        return steps

    def _m_condition(self, t: str, text: str):
        """Power Query `each` row condition → Incorta load-filter formula (None when not simple)."""
        cond = re.sub(r"^\s*each\s+", "", text.strip())

        def col(name):
            return f"{self.names.object_raw(t)}.{self.names.column(t, name)}"

        def atom(a):
            a = a.strip()
            while a.startswith("(") and a.endswith(")") and _balanced(a[1:-1]):
                a = a[1:-1].strip()
            for words, fn in ((" or ", "or"), (" and ", "and")):
                parts = _split_words(a, words)
                if len(parts) > 1:
                    inner = [atom(p) for p in parts]
                    return None if None in inner else f"{fn}({', '.join(inner)})"
            if a.lower().startswith("not "):
                inner = atom(a[4:])
                return None if inner is None else f"not({inner})"
            m = re.match(r'^\[([^\]]+)\]\s*(<>|=|<=|>=|<|>)\s*(null|"(?:[^"]|"")*"|-?\d+(?:\.\d+)?|true|false)$', a, re.I)
            if not m:
                return None
            c, op, v = m.group(1), m.group(2), m.group(3)
            if (t, c) not in self.cols:
                return None
            if v.lower() == "null":
                return f"not(isNull({col(c)}))" if op == "<>" else (f"isNull({col(c)})" if op == "=" else None)
            if v.startswith('"'):
                inner = v[1:-1].replace('""', '"')
                v = '"' + inner.replace("\\", "\\\\").replace('"', '\\"') + '"'
            return f"{col(c)} {'!=' if op == '<>' else op} {v}"

        return atom(cond)

    def _power_query_graph(self):
        """Every Power Query query (loaded or connection-only), translated to Spark SQL in dependency order."""
        from .m2sql import MODEL_HINT, PowerQueryGraph

        queries, outputs, params, functions = {}, {}, {}, {}
        for name, t in self.tables.items():
            if not t.get("calculated") and t.get("m_expression"):
                queries[name] = t["m_expression"]
        for e in self.model.get("expressions") or []:
            name, code = e.get("name"), e.get("expression") or ""
            if not name or name in queries:
                continue
            pv = _param_value(code)
            if pv is not None:
                params[name] = pv
            elif not re.match(r"\s*(\(|let\s+\w+\s*=\s*\()[^)]*\)\s*(as\s+\w+\s*)?=>", code):
                queries[name] = code                     # connection-only query
            else:
                functions[name] = code                   # function query: used where a step calls it
        for (t, c), col in self.cols.items():
            if t in queries and not col.get("dax") and col.get("column_type") != "rowNumber" \
                    and not str(c).startswith("RowNumber"):
                outputs.setdefault(t, []).append((str(col.get("source_column") or c), c,
                                                  MODEL_HINT.get(str(col.get("data_type", "")).lower())))
        self.pq = PowerQueryGraph(queries, outputs, self.names.schema, namer=self.names.column, params=params,
                                  functions=functions)
        self.pq.translate_all()
        light = [q for q in self.pq.results if q in self.tables and self._light_query(q)]
        if light:                                  # these stay physical tables: re-translate the queries that read them
            for q in light:
                self.pq.objects[q] = self.pq.raw[q]
                self.pq.force_object[q] = self.pq.raw[q]
            self.pq.translate_all()

    LIGHT_STEPS = {"Table.TransformColumnTypes", "Table.RenameColumns", "Table.SelectColumns", "Table.RemoveColumns",
                   "Table.ReorderColumns", "Table.PromoteHeaders", "Table.Sort", "Table.Buffer", "Table.SelectRows",
                   "Table.Distinct", "Odbc.Query", "Sql.Database", "Sql.Databases", "Excel.Workbook", "Csv.Document",
                   "File.Contents", "Json.Document", "Expression", "Table.Skip", "Oracle.Database",
                   "PostgreSQL.Database", "MySQL.Database", "Snowflake.Databases", "GoogleBigQuery.Database",
                   "Value.NativeQuery"}

    def _light_query(self, name: str) -> bool:
        """One source and only steps the physical table itself can carry (types, names, columns, a simple row filter,
        a key): no MV, the table is the query (spec step 4: logic in the earliest layer)."""
        r = self.pq.results[name]
        if r.passthrough:
            return True
        if r.refs or r.unsupported or len(r.sources) != 1 or r.sources[0].kind == "folder" or name not in self.tables:
            return False
        if any(x.startswith(("unpivots", "skips a title")) for x in r.file_steps):
            return False
        for step, fn, val in self._pq_steps(name):
            if fn not in self.LIGHT_STEPS:
                return False
            if fn == "Table.SelectRows":
                cond = split_top_level(val[val.index("(") + 1: val.rindex(")")])[-1] if "(" in val else ""
                if self._m_condition(name, cond) is None:
                    return False
            if fn == "Table.Distinct" and "," not in val:
                return False
        return True

    def _pq_row(self, name: str, row: dict):
        """A Power Query query → its physical table (the external source as-is) and its MV (the steps)."""
        r = self.pq.results[name]
        src = r.sources[0] if r.sources else None
        obj = self.pq.object_name(name)
        row["pq"] = True
        row["physical"] = self.pq.raw[name] if src else ""
        row["pq_mv"] = "" if r.passthrough else obj
        row["refs"] = list(r.refs)
        row["file_steps"] = list(r.file_steps)
        row["raw_columns"] = list(r.raw_columns)
        if src is None:
            row.update(kind="Materialized view (Power Query)", source_type="Power Query (built from other queries)",
                       source_detail=", ".join(r.refs))
        elif src.kind in ("odbc", "sql"):
            label = f"ODBC DSN {src.target}" if src.kind == "odbc" else f"{src.connector} ({src.target}" + (
                f" / {src.database})" if src.database else ")")
            row.update(kind="Physical table (SQL)", source_type=label, dataset_sql=src.native_sql.strip())
            if src.kind == "odbc":
                row["notes"].append(f"Power BI reads DSN {src.target} over ODBC: create an Incorta data source for the "
                                    f"same database (the native query names it) and paste the dataset SQL")
        else:
            path = src.target or ""
            leaf = re.split(r"[\\/]", path.rstrip("\\/"))[-1] if path else ""
            row["file"] = leaf + (" (newest file in the folder)" if src.kind == "folder" else "")
            kind_label = FILE_CONNECTORS.get(src.connector, src.connector)
            row.update(kind="Physical table (data file)", source_type=f"Data files ({kind_label})",
                       source_detail=path)
            if r.file_steps:
                row["notes"].append("file selection in Power Query: " + "; ".join(r.file_steps))
            for n in src.notes:
                if n not in row["notes"]:
                    row["notes"].append(n)
            if src.kind == "folder":
                row["notes"].append(f"{MANUAL} Power BI picks the file in folder {path} at every refresh; in Incorta "
                                    f"upload the current file (same name every time) or point a folder data source at "
                                    f"it - see the decision")
        self.names.objects[name] = obj
        self.names.raw[name] = obj
        if r.unsupported:
            row["status"] = NEEDS_DESIGN
        if not r.passthrough:
            row["mv"] = obj
            row["notes"].append(f"the Power Query steps ({r.steps}) are rebuilt in the MV {obj}"
                                + (f", which reads {', '.join(self.pq.object_name(x) for x in r.refs)}" if r.refs else ""))
        for c in r.raw_columns:
            self.pq.raw_column(name, c)

    def _tables(self) -> dict:
        used_tables = {t for t, _ in self.used}
        feeds = {}
        for q in self.pq.upstream([t for t in used_tables if t in self.pq.queries]):
            feeds[q] = [d for d in self.pq.downstream(q)]
        rows = {}
        names = list(self.tables) + [q for q in self.pq.queries if q not in self.tables and q in feeds]
        for name in names:
            t = self.tables.get(name) or {"name": name, "row_count": None, "connection_only": True}
            src = (self.sources.get(name) or {}).get("m") or {}
            sql = (self.sources.get(name) or {}).get("sql") or {}
            cols = [c for (tt, _), c in self.cols.items() if tt == name]
            measures_here = [m for m in self.model.get("measures", []) if m.get("table") == name]
            row = {"pbi_table": name, "rows": t.get("row_count"), "include": name in used_tables or name in feeds,
                   "notes": [],
                   "decisions": [], "status": PROPOSED, "key_cols": [], "key": "", "load_filter": "",
                   "load_filter_m": [], "dataset_sql": "", "load_type": "Full", "kind": "", "source_type": "",
                   "source_detail": "", "file": "", "mv": "", "calc_table": bool(t.get("calculated"))}
            data_cols = [c for c in cols if c.get("column_type") != "rowNumber" and not str(c["column"]).startswith("RowNumber")]
            if name in feeds and name not in used_tables:
                row["notes"].append("not read by the report directly: feeds " + ", ".join(feeds[name]))
            if t.get("connection_only"):
                row["notes"].append("connection-only query in Power BI (not loaded): rebuilt because other queries read it")
            if measures_here and not t.get("calculated") and not any((name, c["column"]) in self.used for c in data_cols) \
                    and (t.get("row_count") or 0) <= 1 and name not in feeds:
                row.update(include=False, kind="Excluded", status=NOT_NEEDED,
                           reason=f"measure table ({len(measures_here)} measures, no data): its measures become "
                                  f"formula columns of business view {ident(name)}")
                rows[name] = row
                continue
            if not row["include"]:
                why = "not used by any insight, measure or join"
                if t.get("calculated") and "GENERATESERIES" in (t.get("calc_dax") or "").upper():
                    why += " (a what-if parameter: if a slicer needs it later, use an Incorta presentation variable)"
                row.update(kind="Excluded", status=NOT_NEEDED, reason=why)
                rows[name] = row
                continue
            if t.get("calculated"):
                row.update(kind="Materialized view (calculated table)", source_type="DAX calculated table",
                           source_detail=one_line(t.get("calc_dax"), 160))
                self.names.objects[name] = ident(name) + "_MV"
            elif name in self.pq.results and not self._light_query(name):
                self._pq_row(name, row)
            else:
                kind = src.get("source_kind")
                connector = src.get("connector") or ""
                if kind == "file":
                    path = src.get("server") or ""
                    row["file"] = re.split(r"[\\/]", path)[-1] if path else ""
                    row.update(kind="Physical table (data file)",
                               source_type=f"Data files ({FILE_CONNECTORS.get(connector, connector)})",
                               source_detail=row["file"])
                elif kind == "database":
                    row.update(kind="Physical table (SQL)", source_type=f"{connector} ({src.get('server') or '?'}"
                               f"{' / ' + src['database'] if src.get('database') else ''})")
                    native = src.get("native_query")
                    if native:
                        row["dataset_sql"] = native.strip()
                    elif src.get("source_objects"):
                        picked = [c for c in data_cols if (name, c["column"]) in self.used and not c.get("dax")]
                        back = (self.sources.get(name) or {}).get("back") or {}
                        sel = ",\n  ".join(
                            (f"{back.get(c.get('source_column') or c['column'], c.get('source_column') or c['column'])}"
                             f" AS {ident(c['column'])}") for c in picked) or "*"
                        row["dataset_sql"] = f"SELECT\n  {sel}\nFROM {src['source_objects'][-1]}"
                    if "TABLESAMPLE (random sample)" in (sql.get("flags") or []):
                        row["notes"].append("Power BI reads a random sample (TABLESAMPLE): decide whether Incorta loads "
                                            "the full table")
                elif kind == "embedded":
                    row.update(kind="Physical table (data file)", source_type="Data typed into Power BI (Enter data)",
                               source_detail="export it to a CSV and upload it as a data file")
                else:
                    row.update(kind="Physical table", source_type=connector or "unknown source")
                    row["notes"].append(f"{MANUAL} source {connector or 'not recognised'}: pick the matching Incorta "
                                        f"connector")
                tname = self.pq.raw.get(name, ident(name)) if hasattr(self, "pq") else ident(name)
                self.names.objects[name] = tname
                self.names.raw[name] = tname
                self._power_query(name, row)
                r = (self.pq.results.get(name) if hasattr(self, "pq") else None)
                if r and r.sources and r.sources[0].kind in ("odbc", "sql"):
                    src0 = r.sources[0]
                    row["source_type"] = (f"ODBC DSN {src0.target}" if src0.kind == "odbc" else
                                          f"{src0.connector} ({src0.target}" + (f" / {src0.database})" if src0.database else ")"))
                    row["dataset_sql"] = row["dataset_sql"] or src0.native_sql.strip()
            self._type_note(name, row)
            rows[name] = row
        # keys: the one side of each join (or the composite key)
        for j in self.joins:
            if j["status"] == NOT_NEEDED:
                continue
            p = rows.get(j["parent_table"])
            if p and p["include"] and not p["key_cols"]:
                p["key_cols"] = list(j["parent_pbi"])
        for name, row in rows.items():
            for c in [c for (tt, c) in self.cols if tt == name]:
                self.names.column(name, c)
            if row["key_cols"]:
                row["key"] = ", ".join(self.names.column(name, c) for c in row["key_cols"])
        return rows

    def _power_query(self, name: str, row: dict):
        for step, fn, val in self._pq_steps(name):
            if fn == "Table.SelectRows":
                cond = split_top_level(val[val.index("(") + 1: val.rindex(")")])[-1] if "(" in val else ""
                f = self._m_condition(name, cond)
                row["load_filter_m"].append(f"{step}: {one_line(cond, 200)}")
                if f is None:
                    row["notes"].append(f"{MANUAL} Power Query filter '{step}' ({one_line(cond, 120)}) is not a simple "
                                        f"condition: write it as the load filter or move it to an MV")
                elif f not in row["load_filter"]:
                    row["load_filter"] = f if not row["load_filter"] else f"and({row['load_filter']}, {f})"
            elif fn == "Table.Distinct":
                keys = re.findall(r'"((?:[^"]|"")*)"', val.split(",", 1)[1]) if "," in val else []
                if keys:
                    row["key_cols"] = [k for k in keys if (name, k) in self.cols]
                    row["notes"].append(f"Power Query removes duplicate {', '.join(keys)} rows ('{step}'): the Incorta "
                                        f"key on these columns keeps one row per key")
                else:
                    row["notes"].append(f"{MANUAL} Power Query removes duplicate rows ('{step}'): add a key or "
                                        f"deduplicate in an MV")
            elif fn in ("Table.Group", "Table.NestedJoin", "Table.Join", "Table.Pivot", "Table.Unpivot",
                        "Table.UnpivotOtherColumns", "Table.Combine", "Table.ExpandTableColumn", "Table.AddColumn",
                        "Table.ReplaceValue", "Table.FillDown", "Table.FillUp", "Table.SplitColumn"):
                row["notes"].append(f"{MANUAL} Power Query step '{step}' ({fn}) changes rows or columns: rebuild it in "
                                    f"the dataset SQL or an MV")

    # ---- step 4: calculated columns ------------------------------------------------------------------------
    def _calc_columns(self):
        fcols, mvs = [], []
        for name, row in self.table_rows.items():
            if not row["include"]:
                continue
            if row["calc_table"]:
                mvs.append(self._calc_table_mv(name, row))
                continue
            calc = [c for (t, c) in self.cols if t == name and self.is_calc(t, c) and (t, c) in self.used]
            if not calc:
                continue
            deps = {}
            needs_mv, reasons = False, []
            trs = {c: self.translator.calc_column(name, c) for c in calc}
            for c, tr in trs.items():
                deps[c] = [r[1] for r in map(parse_ref, tr.column_refs) if r and r[0] == name and self.is_calc(name, r[1])
                           and r[1] != c]
                ir = tr.ir
                if any(isinstance(n, CorrAgg) for n in walk(ir)):
                    needs_mv = True
                    reasons.append(f"{c} aggregates the table for each row ({_corr_text(ir)})")
                elif tr.source_reviews or incorta_gaps(ir, tr.functions):
                    needs_mv = True
                    reasons.append(f"{c}: {tr.reviews[0]}")
                elif self.formula(ir)[0] is None:
                    needs_mv = True
                    reasons.append(f"{c} uses a function with no Incorta formula equivalent")
            if needs_mv:
                mvs.append(self._table_mv(name, row, calc, deps, reasons))
                for c in calc:
                    fcols.append({"table": name, "column": c, "incorta_table": self.names.objects[name],
                                  "incorta_column": self.names.column(name, c), "home": f"MV {self.names.objects[name]}",
                                  "formula": f"(computed in {self.names.objects[name]}, see its SQL)",
                                  "dax": (self.cols[(name, c)].get("dax") or ""), "purpose": "",
                                  "status": PROPOSED, "notes": []})
                continue
            for c in calc:
                tr = trs[c]
                inline = bool(deps.get(c))
                ir = self.translator.calc_column(name, c, inline_calc=True).ir if inline else tr.ir
                text, used = self.formula(ir)
                notes = [note_advice(n) for n in tr.notes]
                if inline:
                    notes.append(f"repeats the logic of {', '.join(deps[c])}: an Incorta formula column cannot use another "
                                 f"formula column of the same table")
                if "lookup" in used:
                    for lk in [n for n in walk(ir) if isinstance(n, Lookup)]:
                        lt = self.table_rows.get(lk.result.table)
                        keys = [k.column for k, _ in lk.keys]
                        if lt is not None:
                            if not lt["key_cols"]:
                                lt["key_cols"] = keys
                                lt["key"] = ", ".join(self.names.column(lk.result.table, k) for k in keys)
                                lt["notes"].append(f"key {', '.join(keys)}: lookup() from {name}[{c}] needs it")
                            elif lt["key_cols"] != keys:
                                notes.append(f"{MANUAL} lookup() needs the key of {lk.result.table} to be "
                                             f"{', '.join(keys)}")
                status = PROPOSED
                if text and len(text) > 1500:
                    notes.append(f"{MANUAL} long formula after repeating the columns it uses: consider an MV")
                    status = NEEDS_DESIGN
                fcols.append({"table": name, "column": c, "incorta_table": self.names.objects[name],
                              "incorta_column": self.names.column(name, c), "home": "Physical formula column",
                              "formula": text or "", "dax": self.cols[(name, c)].get("dax") or "",
                              "purpose": _purpose(ir, tr), "status": status, "notes": notes})
        return fcols, mvs

    def _pq_mvs(self) -> list[dict]:
        """One MV per Power Query query with steps, in load order (inputs first)."""
        out = []
        schema = self.names.schema
        for name in self.pq.order():
            row = self.table_rows.get(name)
            if not row or not row["include"] or not row.get("pq") or not row.get("pq_mv"):
                continue
            r = self.pq.results[name]
            code = self.pq.queries[name]
            obj = row["pq_mv"]
            reads = [f"{schema}.{self.pq.object_name(x)}" for x in r.refs] + (
                [f"{schema}.{row['physical']}"] if row["physical"] else [])
            fns = _step_functions(code)
            if "Table.Combine" in fns:
                grain = f"union of {len(r.refs) or 'its'} inputs (Table.Combine)"
            elif "Table.Group" in fns:
                grain = "one row per group (Table.Group)"
            else:
                grain = f"one row per row of {row['physical'] or (r.refs[:1] or [name])[0]}" + (
                    " (after its filters)" if "Table.SelectRows" in fns else "")
            reviews = [f"step '{a}': {b}" for a, b in r.unsupported]
            if r.unsupported:
                sql = _untranslated_sql(name, r, code)
                self.check(f"{schema}.{obj}", f"Power Query step not translated: {reviews[0]}",
                           f"{name} and everything built from it", "write the remaining steps in the MV SQL (the M code is "
                           "in the .sql file)", "High", rule="power_query", cause="Power Query step not translated")
            else:
                sql = r.sql
            did = ""
            for dec in r.decisions:                          # m2sql.PQDecision: read by field, never by position
                did = self.decision(f"{name}: {dec.topic}", dec.question, "", "see the decision text",
                                    "Power Query and Spark SQL differ here; the MV follows Power BI until you decide",
                                    rule=f"power_query.{dec.kind}", about=[name, *dec.objects])
            src = row.get("file_steps") and any("newest" in x for x in row["file_steps"])
            if src:
                did = self.decision(f"{name}: newest file in a folder", "Power BI reads the newest file of the folder "
                                    f"{row['source_detail']} at every refresh.",
                                    "(a) upload the current file under one fixed name each period; (b) an Incorta folder "
                                    "data source that loads the latest file; (c) load every file and keep the latest in "
                                    "the MV", "(a)", "simplest to operate and to reconcile",
                                    rule="power_query.newest_file", about=[name])
            out.append({
                "name": obj, "pbi_table": name, "kind": "Power Query MV", "grain": grain, "language": "Spark SQL",
                "sql": sql, "reads": reads, "columns": [self.pq.column_of(name, c) for c in r.columns],
                "key": row.get("key", ""), "serves": self._insights_using(name),
                "reason": f"Power Query '{name}': {r.steps} steps ({', '.join(fns[:6])}"
                          + (", ..." if len(fns) > 6 else "") + ")" + (f"; reads {', '.join(r.refs)}" if r.refs else ""),
                "rule": "Power Query steps: one MV per query, reading the Incorta objects of its inputs",
                "notes": list(r.notes) + (["file: " + "; ".join(r.file_steps)] if r.file_steps else []),
                "reviews": reviews, "decision": did, "status": NEEDS_DESIGN if r.unsupported else PROPOSED,
                "depth": self.pq.depth(name), "steps": r.steps, "m_query": name,
                "feeds": [d for d in self.pq.downstream(name) if (self.table_rows.get(d) or {}).get("include")]})
        return out

    def _table_mv(self, name, row, calc, deps, reasons) -> dict:
        mv_name = ident(name) + ("_CALC_MV" if row.get("pq_mv") else "_MV")
        self.names.objects[name] = mv_name
        self.names.mv_only[name] = set(calc)
        source_cols = [c for (t, c) in self.cols if t == name and not self.is_calc(t, c) and (t, c) in self.used]
        label = (f"Incorta table {self.names.object_raw(name)} loaded from {row['file']}" if row.get("file")
                 else f"Incorta table {self.names.object_raw(name)}")
        casts = {c: t for c, t in self.changed_types(name).items() if c in source_cols}
        read = {r[1] for c in calc for r in map(parse_ref, self.translator.calc_column(name, c).column_refs)
                if r and r[0] == name}
        by_model = []
        for c in source_cols:              # a numeric or date column the calculated columns read is always cast
            t = SPARK_TYPE.get(self.ctype(name, c))
            if c in read and c not in casts and t in ("DOUBLE", "BIGINT", "DATE", "TIMESTAMP"):
                casts[c] = t
                by_model.append(c)
        sp = sparksql.table_mv_sql(name, source_cols, calc, deps, self.translator, self.names, label,
                                   types={c: self.ctype(name, c) for c in source_cols}, casts=casts)
        if casts:
            listed = ", ".join(f"{self.names.column(name, c)} -> {t}" for c, t in casts.items())
            row["notes"].append(f"casts in MV {mv_name}: {listed}"
                                + (f" ({', '.join(by_model)} by the model type: no Changed Type step)" if by_model
                                   else " (Changed Type steps)"))
        row["mv"] = mv_name
        row["notes"].append(f"insights and joins read {mv_name}, which adds the {len(calc)} calculated columns")
        did = self.decision(
            f"{name} calculated columns",
            f"Compute the {len(calc)} calculated columns of {name} in the MV {mv_name}",
            f"(a) MV {mv_name} over {ident(name)} (one MV at the table's grain); (b) a small MV for the per-row "
            f"aggregate joined back as a parent, plus physical formula columns that repeat the logic they use",
            "(a)", "; ".join(reasons) + ". Physical formula columns cannot aggregate or use another formula "
            "column of the same table, and the MV keeps each column readable.", rule="calc_column_agg", about=[name])
        return {"name": mv_name, "pbi_table": name, "kind": "Table MV (calculated columns)",
                "grain": f"one row per {name} row", "language": "Spark SQL", "sql": sp["sql"],
                "reads": [self.names.object_raw(name)], "columns": sp["columns"], "key": row.get("key", ""),
                "serves": self._insights_using(name), "reason": "; ".join(reasons), "rule": "MV rule 2 (window / "
                "multi-step logic)", "notes": sp["notes"], "reviews": sp["reviews"], "decision": did,
                "status": PROPOSED if not sp["reviews"] else NEEDS_DESIGN}

    def _calc_table_mv(self, name, row) -> dict:
        mv_name = self.names.objects[name]
        sp = sparksql.calc_table_sql(name, self.tables[name].get("calc_dax") or "", self.translator, self.names)
        for c in [c for (t, c) in self.cols if t == name]:
            self.names.column(name, c)
        reads = sorted({self.names.object_raw(t) for t in _tables_in_dax(self.tables[name].get("calc_dax") or "",
                                                                          self.tables) if t != name})
        if row["key_cols"] == [] and any(c == "Date" for (t, c) in self.cols if t == name):
            row["key_cols"], row["key"] = ["Date"], self.names.column(name, "Date")
        return {"name": mv_name, "pbi_table": name, "kind": "Calculated table MV", "grain": _grain_of_calc(name, self),
                "language": "Spark SQL", "sql": sp["sql"], "reads": reads, "columns": sp["columns"],
                "key": row.get("key", ""), "serves": self._insights_using(name),
                "reason": "DAX calculated table: Incorta builds the same rows with Spark SQL", "rule": "calculated table",
                "notes": sp["notes"], "reviews": sp["reviews"], "decision": "",
                "status": PROPOSED if not sp["reviews"] else NEEDS_DESIGN}

    def _insights_using(self, table: str) -> list[str]:
        out = []
        for p in self.plans:
            tables = {d["table"] for d in p.get("dims") or []}
            for mref in p.get("measures") or []:
                m = self.mindex.get(mref["name"] if isinstance(mref, dict) else mref)
                if m and m.get("translation") is not None and m["translation"].ir is not None:
                    tables |= {a.table for a in aggs_in(m["translation"].ir, into_scalar=True)}
                    tables |= {n.date.table for n in walk(m["translation"].ir) if isinstance(n, TimeShift)}
            if table in tables:
                out.append(p["id"])
        return out

    def _link_joins(self):
        for j in self.joins:
            j["child"] = self.names.object(j["child_table"])
            j["parent"] = self.names.object(j["parent_table"])
            j["child_columns"] = [self.names.column(j["child_table"], c) for c in j["child_pbi"]]
            j["parent_columns"] = [self.names.column(j["parent_table"], c) for c in j["parent_pbi"]]
            if j["status"] == NOT_NEEDED:
                j["key_unique"] = j["types_match"] = "-"
                continue
            ct = [self.ctype(j["child_table"], c) for c in j["child_pbi"]]
            pt = [self.ctype(j["parent_table"], c) for c in j["parent_pbi"]]
            norm = lambda x: {"timestamp": "date", "long": "number", "double": "number"}.get(x, x)  # noqa: E731
            fixed = False
            if [norm(x) for x in ct] != [norm(x) for x in pt] and len(ct) == 1 and ct[0] == "string" \
                    and pt[0] in ("long", "double"):
                f = next((f for f in self.formula_cols if f["table"] == j["child_table"]
                          and f["column"] == j["child_pbi"][0] and f["home"] == "Physical formula column"), None)
                if f and f["formula"]:
                    f["formula"] = f"{'int' if pt[0] == 'long' else 'double'}({f['formula']})"
                    f["notes"].append(f"cast to a number so join {j.get('id') or ''} compares the same type as "
                                      f"{j['parent_table']}[{j['parent_pbi'][0]}]".replace("  ", " "))
                    fixed = True
            if fixed:
                j["types_match"] = f"Yes after the cast ({pt[0]}): the child formula column is converted"
            elif [norm(x) for x in ct] == [norm(x) for x in pt]:
                j["types_match"] = "Yes (" + ", ".join(ct) + ")"
            else:
                j["types_match"] = "No: " + ", ".join(f"{a} vs {b}" for a, b in zip(ct, pt))
                j["notes"].append(f"{MANUAL} cast one side so both columns have the same type")
            p = self.table_rows.get(j["parent_table"]) or {}
            if p.get("key_cols") == j["parent_pbi"]:
                j["key_unique"] = f"Key on {j['parent']} ({p['key']})"
            else:
                j["key_unique"] = f"{MANUAL} make {', '.join(j['parent_columns'])} unique on {j['parent']}"
            for side in ("child", "parent"):
                tname = j[f"{side}_table"]
                for c in j[f"{side}_pbi"]:
                    if self.is_calc(tname, c) and tname not in self.names.mv_only:
                        j["notes"].append(f"{c} is a formula column on {tname}: Incorta can join on a child formula "
                                          f"column" + ("" if side == "child" else f"; {MANUAL} a parent key that is a "
                                                       f"formula column may need to move into the dataset SQL or an MV"))
        for k, j in enumerate([j for j in self.joins if j["status"] != NOT_NEEDED], 1):
            j["id"] = f"J{k}"
        for j in self.joins:
            j.setdefault("id", "-")

    # ---- the one rule engine for measures, and the tab classes ------------------------------------------
    def _tab_engine(self):
        """Measure homes from targets/incorta/homes.py; tab classes, checks and schema prerequisites from
        targets/incorta/tabs.py. A failure keeps the homes (engine alone) and leaves the tabs empty, with a warning."""
        from ..targets.incorta.homes import HomeEngine
        from ..targets.incorta.tabs import TabAnalyzer
        self.tab_closure = {"tabs": [], "counts": {}, "settings": {}, "warnings": []}
        self.home_engine = None
        try:
            ta = TabAnalyzer(self.data)
            self.home_engine = ta.engine
            self.tab_closure = ta.run()
        except Exception as ex:  # noqa: BLE001 - the plan is still built
            log.exception("tab classification failed")
            self.tab_closure["warnings"].append(f"Tab classification failed ({type(ex).__name__}: {ex})")
        if self.home_engine is None:
            graph = self.data.get("graph") or RelGraph(self.model.get("relationships", []))
            self.home_engine = HomeEngine(self.model, graph, sources=self.sources)

    def _flag_columns(self):
        """key_flag / scope_flag prerequisites (TREATAS over a key set) -> a 0/1 column on Y's source MV:
        CASE WHEN EXISTS (SELECT 1 FROM <X> x WHERE key and scope columns match) THEN 1 ELSE 0 END. Y without an MV
        gets <Y>_FLAGS_MV, which its insights then read. Y's MV runs after X's MV."""
        self.flags: list[dict] = []
        reg: dict[tuple, dict] = {}
        for t in self.tab_closure.get("tabs", []):
            for pr in t.get("schema_prereqs", []):
                if pr["type"] not in ("key_flag", "scope_flag") or pr.get("y") not in self.tables \
                        or pr.get("x") not in self.tables:
                    continue
                y, x = pr["y"], pr["x"]
                key = (y, x, tuple(tuple(tuple(c) for c in pair) for pair in pr["pairs"]))
                f = reg.get(key)
                if f is None:
                    base = ident(pr["column"].split("[", 1)[-1].rstrip("]")).lower()
                    name, n = base, 2
                    while any(g["y"] == y and g["column"] == name for g in self.flags):
                        name, n = f"{base}_{n}", n + 1
                    f = {"y": y, "x": x, "type": pr["type"], "column": name, "pairs": pr["pairs"], "tabs": [],
                         "measures": [], "reason": pr["reason"], "mv": "", "reads": ""}
                    reg[key] = f
                    self.flags.append(f)
                pr["column"] = f"{y}[{f['column']}]"          # the final name, in the tab files and sheets too
                f["tabs"] += [t["name"]] if t["name"] not in f["tabs"] else []
                f["measures"] += [m for m in pr.get("measures", []) if m not in f["measures"]]
        mv_names = {m["name"] for m in self.mvs}
        for y in dict.fromkeys(f["y"] for f in self.flags):
            fl = [f for f in self.flags if f["y"] == y]
            mv = next((m for m in self.mvs if m["pbi_table"] == y and m["name"] == self.names.objects.get(y)), None)
            if mv is None:
                self.names.raw.setdefault(y, self.names.objects.get(y, ident(y)))
                raw = self.names.object_raw(y)
                name = T("scope_flag", "flags_mv", y=ident(y))
                mv = {"name": name, "pbi_table": y, "kind": T("scope_flag", "flags_mv_kind"),
                      "grain": T("scope_flag", "flags_mv_grain", y=y),
                      "language": "Spark SQL", "sql": lib().sql("flags_mv_base", source=raw), "reads": [raw],
                      "columns": [],
                      "key": (self.table_rows.get(y) or {}).get("key", ""), "serves": self._insights_using(y),
                      "reason": T("scope_flag", "flags_mv_reason", y=y),
                      "rule": T("scope_flag", "flags_mv_rule"), "notes": [], "reviews": [],
                      "decision": "", "status": PROPOSED}
                self.names.objects[y] = name
                row = self.table_rows.get(y)
                if row is not None:
                    row["mv"] = name
                    row["notes"].append(T("scope_flag", "flags_mv_note", mv=name))
                self.mvs.append(mv)
                mv_names.add(name)
            cases, after = [], []
            for f in fl:
                xo = self.names.object(f["x"])
                cond = " AND ".join(f"x.{self.names.column(f['x'], xc[1])} = b.{self.names.column(y, yc[1])}"
                                    for xc, yc in f["pairs"])
                cases.append(lib().sql("flag_column", x_object=xo, condition=cond, column=f["column"]))
                self.names.colmap[(y, f["column"])] = f["column"]
                self.names.mv_only.setdefault(y, set()).add(f["column"])
                f["mv"], f["reads"] = mv["name"], xo
                if xo not in mv["reads"]:
                    mv["reads"].append(xo)
                x_mv = self.names.objects.get(f["x"])
                if x_mv in mv_names and x_mv != mv["name"] and x_mv not in after:
                    after.append(x_mv)
                mv["notes"].append(T("scope_flag", "mv_note", column=f["column"], type=f["type"], x=f["x"],
                                     pairs=", ".join(f"{xc[1]} = {yc[1]}" for xc, yc in f["pairs"]),
                                     measures=", ".join(f["measures"])))
            mv["sql"] = flag_sql(mv["sql"], cases)
            mv["flag_cases"] = cases
            mv["columns"] = list(mv.get("columns") or []) + [f["column"] for f in fl]
            mv["flags"] = [f["column"] for f in fl]
            mv["after"] = after
        self.mvs = run_order(self.mvs)

    def _calendar_columns(self):
        """calendar_period_count: each distinct count (CalendarCount in a measure's IR) -> one column of the date
        table's MV, SUM(CASE WHEN <attributes> THEN 1 END) OVER (PARTITION BY the period [ORDER BY the date]); a date
        table with no MV gets <date>_CALENDAR_MV (SELECT * from its table). Insights read max(<date>.<column>)."""
        self.calendar_cols: list[dict] = []
        found: dict[str, dict] = {}
        for m in self.measures:
            tr = m.get("translation")
            if tr is None or tr.ir is None:
                continue
            for n in walk(tr.ir):
                if isinstance(n, CalendarCount) and n.table in self.tables:
                    e = found.setdefault(n.key, {"node": n, "measures": []})
                    if m["name"] not in e["measures"]:
                        e["measures"].append(m["name"])
        if not found:
            return
        for table in dict.fromkeys(e["node"].table for e in found.values()):
            entries = [e for e in found.values() if e["node"].table == table]
            mv = next((x for x in self.mvs if x["pbi_table"] == table and x["name"] == self.names.objects.get(table)),
                      None)
            if mv is None:
                self.names.raw.setdefault(table, self.names.objects.get(table, ident(table)))
                raw = self.names.object_raw(table)
                name = T("calendar_period_count", "mv", table=ident(table))
                measures = list(dict.fromkeys(x for e in entries for x in e["measures"]))
                mv = {"name": name, "pbi_table": table, "kind": T("calendar_period_count", "mv_kind"),
                      "grain": T("calendar_period_count", "mv_grain", table=table), "language": "Spark SQL",
                      "sql": lib().sql("flags_mv_base", source=raw), "reads": [raw], "columns": [],
                      "key": (self.table_rows.get(table) or {}).get("key", ""), "serves": self._insights_using(table),
                      "reason": T("calendar_period_count", "mv_reason", measures=", ".join(measures)),
                      "rule": T("calendar_period_count", "mv_rule"), "notes": [], "reviews": [], "decision": "",
                      "status": PROPOSED}
                self.names.objects[table] = name
                row = self.table_rows.get(table)
                if row is not None:
                    row["mv"] = name
                    row["notes"].append(T("calendar_period_count", "mv_note", table=table, mv=name))
                self.mvs.append(mv)
            rnd = sparksql.SparkRender(self.names, table).renderer()
            taken = {v.lower() for (t, _), v in self.names.colmap.items() if t == table}
            cases = []
            for e in entries:
                n = e["node"]
                label, k = n.label, 2
                while label.lower() in taken:
                    label, k = f"{n.label}_{k}", k + 1
                taken.add(label.lower())
                self.names.colmap[(table, n.key)] = label
                self.names.mv_only.setdefault(table, set()).add(n.key)
                d = self.names.column(table, n.date.column)
                part = {"Year": [f"year({d})"], "Quarter": [f"year({d})", f"quarter({d})"],
                        "Month": [f"year({d})", f"month({d})"]}[n.part]
                cond = sparksql.render(rnd.r(n.cond.node), 0) if n.cond is not None else "TRUE"
                value = sparksql.render(rnd.r(n.arg.node), 0) if n.arg is not None else "1"
                order = f" ORDER BY {d} RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW" if n.todate else ""
                case = lib().sql("calendar_column", condition=" ".join(cond.split()), value=" ".join(value.split()),
                                 partition=", ".join(part), order=order, column=label)
                cases.append(case)
                what = T("calendar_period_count", "detail_todate" if n.todate else "detail", part=n.part.lower(),
                         table=table, rows=T("calendar_period_count", "rows_sum" if n.func == "SUM" else "rows"),
                         attrs=T("calendar_period_count", "detail_attrs", conds=" ".join(cond.split()))
                         if n.cond is not None else "")
                mv["notes"].append(T("calendar_period_count", "column_note", column=label, what=what,
                                     measures=", ".join(e["measures"])))
                self.calendar_cols.append({"table": table, "column": label, "key": n.key, "part": n.part,
                                           "todate": n.todate, "func": n.func, "date": d, "condition": cond,
                                           "value": value, "what": what, "measures": e["measures"],
                                           "mv": mv["name"], "sql": case})
            mv["sql"] = flag_sql(mv["sql"], cases)
            mv["calendar_cases"] = cases
            mv["calendar"] = [c["column"] for c in self.calendar_cols if c["mv"] == mv["name"]]
            mv["columns"] = list(mv.get("columns") or []) + mv["calendar"]

    def _calendar_route(self, p: dict, mnames: list, notes: list, objects: set):
        """Per insight: max(<date>.<column>) of a calendar count is exact where the insight groups by a date level
        inside the count's period (day; month inside a month / quarter / year; quarter inside a quarter / year), else
        when the dashboard selects one period: a Medium check, skipped in pv_filters() where a single-select
        presentation variable at that level or finer guarantees it."""
        by_part: dict[tuple, list] = {}
        cols: dict[tuple, list] = {}
        for mn in mnames:
            m = self.mindex.get(mn)
            if not m or m.get("translation") is None or m["translation"].ir is None:
                continue
            for n in walk(m["translation"].ir):
                if isinstance(n, CalendarCount) and (n.table, n.key) in self.names.colmap:
                    objects.add(self.names.object(n.table))
                    by_part.setdefault((n.table, n.part), [])
                    if mn not in by_part[(n.table, n.part)]:
                        by_part[(n.table, n.part)].append(mn)
                    c = f"{n.table}.{self.names.colmap[(n.table, n.key)]}"
                    cols.setdefault((n.table, n.part), [])
                    if c not in cols[(n.table, n.part)]:
                        cols[(n.table, n.part)].append(c)
        if not by_part:
            return
        notes.append(T("calendar_period_count", "formula_note",
                       columns=", ".join(c for cs in cols.values() for c in cs),
                       table=", ".join(dict.fromkeys(t for t, _ in by_part)),
                       mv=", ".join(dict.fromkeys(self.names.objects.get(t, t) for t, _ in by_part))))
        inside = {"Year": ("Day", "Month", "Quarter", "Year"), "Quarter": ("Day", "Month", "Quarter"),
                  "Month": ("Day", "Month")}
        iid, tab = p["id"], p.get("page")
        for (table, part), ms in sorted(by_part.items()):
            grain = self._date_grain(p, {table})
            if grain in inside[part]:
                continue
            pl = part.lower()
            self.check(iid, T("calendar_period_count", "one_period", measures=", ".join(ms),
                              columns=", ".join(cols[(table, part)]), part=pl),
                       T("calendar_period_count", "one_period_impact", part=pl),
                       T("calendar_period_count", "one_period_action", part=pl), rule="calendar_period_count",
                       cause=T("calendar_period_count", "one_period_cause", part=pl), insights=[iid], measures=ms)
            self.checks[-1]["period_one"] = {"tab": tab, "grain": part, "grains": list(inside[part])}

    def _flag_formulas(self, rows):
        """Measures whose TREATAS became a flag: sum(if(<Y object>.<flag> = 1, <Y object>.<col>, 0)), per tab (a
        measure can have a key flag on one tab and a scope flag on another)."""
        by_measure: dict[str, list] = {}
        for f in self.flags:
            for mn in f["measures"]:
                by_measure.setdefault(mn, []).append(f)
        for r in rows:
            fl = by_measure.get(r["measure"])
            if not fl:
                continue
            by_tab, every = {}, []
            for f in fl:
                obj = self.names.object(f["y"])
                aggs = [T("scope_flag", "formula", object=obj, flag=f["column"], column=self.names.column(f["y"], c))
                        for c in self._flagged_columns(r["measure"], f["y"])]
                every += [a for a in aggs if a not in every]
                if len(aggs) == 1:
                    for tab in f["tabs"]:
                        by_tab.setdefault(tab, aggs[0])
            r["flag_by_tab"], r["flag_formulas"] = by_tab, every
            marker = T("scope_flag", "translator_note_marker")
            r["notes"] = [n for n in r["notes"] if marker not in n]   # the flag does
            if len(every) == 1 or by_tab:
                r["formula"] = r["formula_expanded"] = every[0] if len(every) == 1 else "; ".join(
                    T("scope_flag", "formula_per_tab", tab=tab, formula=fx) for tab, fx in by_tab.items())
                if r["placement"] == T("needs_design", "placement"):
                    r["placement"] = T("scope_flag", "placement_one" if len(every) == 1 else "placement_per_tab")
                if r["home"] != TODO_HOME and not r.get("blocked_by"):
                    r["status"] = PROPOSED
            elif every:
                r["notes"].append(T("scope_flag", "note_write", formulas="; ".join(every)))
            r["notes"].append(T("scope_flag", "note_uses", columns=", ".join(f"{f['y']}.{f['column']}" for f in fl)))

    def _flagged_columns(self, name: str, y: str, depth: int = 0) -> list[str]:
        """Columns of Y that the measure sums inside a CALCULATE whose TREATAS targets Y (following [measure])."""
        canon = self.idx.measure(name) or name
        m = self.idx.measures.get(canon) or {}
        ast = self.home_engine.ast(canon, m.get("dax") or "")
        if not isinstance(ast, tuple) or depth > 3:
            return []
        out = []
        for n in dax_walk(ast):
            if n[0] != "func" or n[1] != "CALCULATE" or not n[2]:
                continue
            hits = [a for a in n[2][1:] if a[0] == "func" and a[1] == "TREATAS" and len(a[2]) >= 2
                    and a[2][-1][0] == "col" and (self.idx.column(a[2][-1][1], a[2][-1][2]) or ("",))[0] == y]
            if hits:
                out += self._sum_columns(n[2][0], y, depth)
        return list(dict.fromkeys(out))

    def _sum_columns(self, x, y: str, depth: int) -> list[str]:
        if x[0] == "func" and x[1] == "SUM" and x[2] and x[2][0][0] == "col":
            c = self.idx.column(x[2][0][1], x[2][0][2])
            return [c[1]] if c and c[0] == y else []
        if x[0] == "ref" and self.idx.measure(x[1]) and depth < 3:
            canon = self.idx.measure(x[1])
            ast = self.home_engine.ast(canon, (self.idx.measures.get(canon) or {}).get("dax") or "")
            return self._sum_columns(ast, y, depth + 1) if isinstance(ast, tuple) else []
        return []

    # ---- step 4: measures -----------------------------------------------------------------------------------
    def _tab_homes(self) -> dict:
        """Measure -> its latest home over the tabs (a removal that clears a tab's slicer makes it ignore_filter:
        result_set), with the insights where it is computed over a result set and the filter columns it ignores."""
        from ..targets.incorta.homes import RULE_BY_ID, later
        out: dict[str, dict] = {}
        for t in self.tab_closure.get("tabs", []):
            for m in t.get("measures", []):
                if m.get("kind") != "measure":
                    continue
                h, r = m.get("tab_home", m["home"]), m.get("tab_rule", m["rule"])
                e = out.setdefault(m["name"], {"home": h, "rule": r, "ignore_on": [], "removed": [], "checks": []})
                if later(e["home"], h) != e["home"]:
                    e["home"], e["rule"] = h, r
                elif h == e["home"] and r == "ignore_filter":
                    e["rule"] = r
                e["ignore_on"] += [v for v in m.get("ignore_filter_on", []) if v not in e["ignore_on"]]
                e["checks"] += [c for c in m.get("checks", []) if T("ignore_filter", "total_marker") in c]
            for v in t.get("visuals", []):
                spec = v.get("ignore_filter") or {}
                for n in spec.get("measures", []):
                    if n in out:
                        out[n]["removed"] += [c for c in spec["removed"] if c not in out[n]["removed"]]
        for e in out.values():
            if e["rule"] == "ignore_filter":
                e["function"] = RULE_BY_ID["ignore_filter"].incorta_function
            elif e["ignore_on"]:
                e["function"] = T("ignore_filter", "function_user")
        return out

    # ---- mv_read: <Y>_MV of an mv measure, as additive parts -------------------------------------------------
    def _mv_shape(self, name: str, depth: int = 0) -> tuple:
        """(kind, key) of the measure's outer expression, through CALCULATE, VAR ... RETURN and [measure] aliases:
        ratio (DIVIDE, /), avg, distinct (the counted column), add (SUM / COUNT kinds), min, max, else finished."""
        from ..analyze.dax_parser import DaxSyntaxError
        from ..analyze.shapes import _vars
        canon = self.idx.measure(name) or name
        ast = self.home_engine.ast(canon, (self.idx.measures.get(canon) or {}).get("dax") or "")
        if isinstance(ast, DaxSyntaxError) or depth > 4:
            return ("finished", None)
        variables, x = _vars(ast), ast
        for _ in range(20):
            if x[0] == "var" and len(x) > 2:
                x = x[2]
            elif x[0] == "name" and str(x[1]).lower() in variables:
                x = variables[str(x[1]).lower()]
            elif x[0] == "func" and x[1] == "CALCULATE" and x[2]:
                x = x[2][0]
            elif x[0] == "paren" and len(x) > 1:
                x = x[1]
            else:
                break
        if x[0] == "ref" and self.idx.measure(x[1]):
            return self._mv_shape(x[1], depth + 1)
        fn = x[1] if x[0] == "func" else None
        if fn == "DIVIDE" or (x[0] == "bin" and x[1] == "/"):
            return ("ratio", None)
        if fn in ("AVERAGE", "AVERAGEX", "AVERAGEA"):
            return ("avg", None)
        if fn in ("DISTINCTCOUNT", "DISTINCTCOUNTNOBLANK") and x[2] and x[2][0][0] == "col":
            col = self.idx.column(x[2][0][1], x[2][0][2])
            return ("distinct", tuple(col)) if col else ("finished", None)
        if fn in ("SUM", "SUMX", "COUNT", "COUNTA", "COUNTX", "COUNTAX", "COUNTROWS", "COUNTBLANK"):
            return ("add", None)
        if fn in ("MIN", "MAX", "MINX", "MAXX"):
            return (fn[:3].lower(), None)
        return ("finished", None)

    def _mv_read_mv(self, y: str, readers: list[str]) -> dict:
        """<Y>_MV: grain = the columns the visuals that use Y group and filter by (+ the counted key of a distinct
        count); Y stored as additive parts by its shape, so readers that sum or divide over it stay right with
        several or no values selected; finished values (single-select filters, High check) when it has none."""
        from ..targets.incorta.homes import measure_mv
        eng, names = self.home_engine, self.names
        name = measure_mv(y)
        obj = f"{names.schema}.{name}"
        kind, key = self._mv_shape(y)
        base = ident(y)
        kept = sorted(eng.kept(y))
        grain = [names.column(t, c) for t, c in kept]
        part = lambda col: T("additive_parts", "formula_part", read="sum", object=obj, column=col)  # noqa: E731
        if kind == "ratio":
            parts = [(f"{base}_num", "num"), (f"{base}_den", "den")]
            formula = T("mv_read", "formula_ratio", object=obj, num=parts[0][0], den=parts[1][0])
        elif kind == "avg":
            parts = [(f"{base}_sum", "sum"), (f"{base}_cnt", "cnt")]
            formula = T("additive_parts", "formula_avg", sum=part(parts[0][0]), count=part(parts[1][0]))
        elif kind == "distinct":
            if key not in kept:
                grain.append(names.column(*key))
            parts = [(f"{base}_has", "has")]
            formula = T("additive_parts", "formula_distinct", object=obj, has=parts[0][0], key=names.column(*key))
        elif kind in ("min", "max"):
            parts = [(f"{base}_{kind}", kind)]
            formula = T("additive_parts", "formula_minmax", func=kind, object=obj, column=parts[0][0])
        elif kind == "add":
            parts = [(base, "sum")]
            formula = part(base)
        else:
            parts = [(base, "finished")]
            formula = T("mv_read", "formula_finished", object=obj, column=base)
        cols = ", ".join(f"{t}[{c}]" for t, c in kept) or T("mv_read", "grain_none")
        row = self.home_engine.measure_home(y)
        if kind == "finished":
            note = T("mv_read", "note_finished", measure=y, why=T("mv_read", "why_shape"), columns=cols)
            self.check(name, T("mv_read", "finished_check", manual=MANUAL, mv=name, measure=y, columns=cols,
                               readers=", ".join(readers)), ", ".join(readers), note, "High", rule="mv_read",
                       cause=T("mv_read", "finished_cause"), measures=[y] + list(readers))
        else:
            note = T("mv_read", "note_parts", measure=y, parts=", ".join(n for n, _ in parts))
        dax = one_line((self.idx.measures.get(self.idx.measure(y) or y) or {}).get("dax") or "", 200)
        mv = {"name": name, "pbi_table": "", "kind": T("mv_read", "kind"), "grain": " × ".join(grain) or
              T("mv_read", "grain_none"), "language": "Spark SQL",
              "sql": T("mv_read", "sql", name=name, measure=y, grain=", ".join(grain) or "-",
                       columns=", ".join(grain + [n for n, _ in parts]), dax=dax),
              "reads": [], "columns": grain + [n for n, _ in parts], "key": "", "serves": [],
              "reason": T("mv_read", "mv_reason", measure=y, why=row.reason, readers=", ".join(readers)),
              "rule": T("mv_read", "rule"), "notes": [note], "reviews": [], "decision": "", "status": NEEDS_DESIGN,
              "measures": [y] + readers, "formulas": {y: formula},
              "parts": [{"column": n, "measure": y, "kind": k, "read": "sum" if k in ("num", "den", "sum", "cnt")
                         else k, "key": names.column(*key) if key else ""} for n, k in parts]}
        self.mvs.append(mv)
        return {"name": name, "formula": formula, "note": note, "kind": kind}

    def _mv_read_specs(self) -> dict:
        """The <Y>_MV of every mv measure another measure reads (model order), and the formula text each reader
        uses for Y (ToolFormula reads=)."""
        eng = self.home_engine
        reads = {m["name"]: [r["ref"] for r in eng.measure_home(m["name"]).reads if not r["column"]]
                 for m in self.measures}
        ys = [m["name"] for m in self.measures if any(m["name"] in rs for rs in reads.values())]
        out = {y: self._mv_read_mv(y, [n for n, rs in reads.items() if y in rs]) for y in ys}
        self._read_subst = {}
        for y, spec in out.items():
            tr = (self.mindex.get(y) or {}).get("translation")
            if tr is not None and tr.ir is not None:
                self._read_subst[repr(tr.ir)] = spec["formula"]
        return out

    def _measures(self) -> list[dict]:
        rows = []
        tab_homes = self._tab_homes()
        read_mvs = self._mv_read_specs()
        for m in self.measures:
            tr = m.get("translation")
            ir = tr.ir if tr is not None else None
            hard = (tr.source_reviews + incorta_gaps(ir, tr.functions)) if tr else []
            view = ident(m.get("display_folder") or m["table"])
            self.names.views[m["name"]] = view
            base_name, n = ident(m["name"]), 2
            mname = base_name
            while any(r["view"] == view and r["incorta_name"].lower() == mname.lower() for r in rows):
                mname, n = f"{base_name}_{n}", n + 1
            direct = list(m.get("used_directly_in") or [])
            via = list(m.get("used_via") or [])
            row = {"measure": m["name"], "pbi_table": m["table"], "view": view, "incorta_name": mname,
                   "dax": m.get("dax") or "", "pattern": m.get("pattern"), "used_by": direct, "used_via": via,
                   "format": m.get("format_string") or "", "notes": [], "status": PROPOSED, "formula": "",
                   "formula_expanded": "", "features": [], "decision": "", "joins_used": m.get("joins_used") or "-"}
            h = self.home_engine.measure_home(m["name"])
            row.update(home=h.home, incorta_function=h.incorta_function, rule=h.rule, checks=list(h.checks),
                       needs_check=h.needs_check, placement="",
                       prereqs=[{k: v for k, v in x.items() if k in ("type", "tables", "columns", "column", "reason")}
                                for x in h.prereqs])
            th = tab_homes.get(m["name"])
            if th and (th["home"], th["rule"]) != (h.home, h.rule):
                row.update(home=th["home"], rule=th["rule"])
                if th.get("function"):
                    row["incorta_function"] = th["function"]
            row["blocked_by"] = list(h.blocked_by)
            row["reads"] = [r["ref"] for r in h.reads]
            spec = read_mvs.get(m["name"])
            if spec:                                 # an mv measure: read from its own MV
                row.update(formula_expanded=spec["formula"], placement=T("mv_read", "placement", mv=spec["name"]))
                row["notes"].append(spec["note"])
                if hard or ir is None:
                    row["status"] = NEEDS_DESIGN
                    row["notes"] += hard
                rows.append(row)
                continue
            for r in h.reads:                        # the reviews of an mv measure it reads stay in that MV
                ytr = (self.mindex.get(r["ref"]) or {}).get("translation")
                if ytr is not None and ytr.ir is not None and ir is not None and repr(ytr.ir) in repr(ir):
                    hard = [x for x in hard if x not in (ytr.reviews or []) + incorta_gaps(ytr.ir, ytr.functions)]
                elif not r["column"]:
                    row["notes"].append(T("mv_read", "note_reader_context", ref=f"[{r['ref']}]", mv=r["mv"],
                                          parts=", ".join(p["column"] for mv in self.mvs if mv["name"] == r["mv"]
                                                          for p in mv.get("parts") or [])))
            for b in h.blocked_by:                   # what it waits for is that measure's design, not its own
                btr = (self.mindex.get(b) or {}).get("translation")
                hard = [x for x in hard if x not in (((btr.reviews or []) + incorta_gaps(btr.ir, btr.functions))
                                                     if btr is not None else [])]
            ignore_on = th["ignore_on"] if th else []
            if ignore_on:
                row["checks"] = list(dict.fromkeys(row["checks"] + th["checks"]))
                row["needs_check"] = bool(row["checks"])
                row["ignore_on"] = ignore_on
                row["ignored_filters"] = [f"{t}[{c}]" for t, c in th["removed"]]
            if hard or ir is None:
                row.update(placement=T("needs_design", "placement"), status=NEEDS_DESIGN)
                row["notes"] += hard or [T("needs_design", "no_translation")]
                rows.append(row)
                continue
            text, used = self.formula(ir, level_dims=[], rank_dims=[])
            if text is None:                         # blocked: its formula waits for the measure it uses
                row.update(placement=T("needs_design", "placement"),
                           status=PROPOSED if h.blocked_by else NEEDS_DESIGN)
                if not h.blocked_by:
                    row["notes"].append(T("needs_design", "no_formula"))
                rows.append(row)
                continue
            row["formula_expanded"], row["features"] = text, sorted(used)
            self._fiscal_checks(m["name"], ir, row)
            per_insight = bool({"groupBy", "rank", "inscope", "pv"} & used)   # a variable is read per insight
            conv = sorted(u.split(":", 1)[1] for u in used if u.startswith("pv_convert:"))
            pattern = "" if "pv" in used else m.get("pattern") or ""      # a variable: per insight, never an MV
            if pattern.startswith("Mixed grain"):
                row["placement"] = T("additive_parts", "placement")
                row["notes"].append(T("additive_parts", "measure_note"))
                rows.append(row)
                continue
            if pattern.startswith("Dimension-grain"):
                tables = sorted({a.table for a in aggs_in(ir)})
                row["placement"] = T("dimension_grain", "placement",
                                     objects=", ".join(self.names.object(t) for t in tables))
                row["base_tables"] = tables
                row["notes"].append(T("dimension_grain", "note", tables=", ".join(tables)))
                rows.append(row)
                continue
            row["per_insight"] = per_insight
            bv = T("ratio_logic", "placement_bv", business_schema=self.names.bs, view=view)
            if ignore_on:
                row["placement"] = T("ignore_filter", "placement", filters=", ".join(row["ignored_filters"]),
                                     insights=", ".join(ignore_on))
            elif "pv" in used:            # insight formula pills and filters only: never the business view
                pvs = ", ".join(sorted({lib().pv_ref(e["name"]) for e in self.home_engine.pvs.values()
                                        if lib().pv_ref(e["name"]) in text}))
                row["placement"] = (T("selector_filter_pv", "placement", insights=", ".join(direct), pvs=pvs) if direct
                                    else T("selector_filter_pv", "placement_readers", pvs=pvs))
                types = ", ".join(sorted({self.pv_type(t, c) for (t, c), e in self.home_engine.pvs.items()
                                          if lib().pv_ref(e["name"]) in text}))
                if conv:
                    row["notes"].append(T("selector_filter_pv", "convert_note", pvs=pvs, types=types,
                                          functions=", ".join(conv)))
                if "pv_convert_missing" in used:
                    row["notes"].append(T("selector_filter_pv", "convert_missing", manual=MANUAL, pvs=pvs, types=types))
            elif per_insight:
                row["placement"] = T("ratio_logic", "placement_per_insight")
            elif len(direct) >= 2 or via:
                row["placement"] = bv
            else:
                row["placement"] = T("ratio_logic", "placement_insight", insight=direct[0]) if direct else bv
            if "ago" in used or "toDate" in used:
                row["notes"].append(T("time_shift", "note"))
            if ignore_on:
                row["notes"].append(T("ignore_filter", "note", filters=", ".join(row["ignored_filters"]),
                                      insights=", ".join(ignore_on)))
            elif "groupBy" in used:
                if _removal_kinds(ir) == {"ALLSELECTED"}:
                    row["notes"].append(T("filter_removal", "note_allselected"))
                else:
                    row["notes"].append(T("filter_removal", "note_level_based"))
            if "rank" in used:
                row["notes"].append(T("rank", "note"))
            if any(isinstance(n, Agg) and n.distinct and n.pred is not None for n in walk(ir)):
                row["notes"].append(T("distinct_count", "distinct_null", manual=MANUAL))
            rows.append(row)
        for r in rows:
            if r["home"] == TODO_HOME and r["status"] != NEEDS_DESIGN:
                r["status"] = NEEDS_DESIGN
                r["notes"].append(T("needs_design", "home_todo", rule=r["rule"]))
            elif r.get("blocked_by") and r["status"] != NEEDS_DESIGN:
                refs = ", ".join(b if b.endswith("]") else f"[{b}]" for b in r["blocked_by"])
                r["status"] = T("blocked", "status", refs=refs)
                r["notes"].append(T("blocked", "note", home=r["home"], refs=refs))
        self._flag_formulas(rows)
        self._topn_rows(rows)
        self._bv_measures = sorted([r for r in rows if r.get("formula_expanded")
                                    and r.get("placement", "").startswith("Business view")],
                                   key=lambda r: -len(r["formula_expanded"]))
        for r in rows:
            r["formula"] = self.compose(r["formula_expanded"], r)
        return rows

    def _fiscal_checks(self, name: str, ir, row: dict) -> None:
        """A period to date over a fiscal year (toDate(..., "FISCAL YEAR")): one Manual Check per year-end that
        Incorta's Fiscal Year start (CMC) is the day after the DAX year-end (library period_to_date fiscal)."""
        for ye in dict.fromkeys(n.year_end for n in walk(ir) if ptd_ready(n) and n.year_end):
            start = fiscal_start(ye)
            issue = T("period_to_date", "fiscal", measures=f"[{name}]", year_end=ye, start=start)
            self.check(f"[{name}]", issue, T("period_to_date", "fiscal_impact"),
                       T("period_to_date", "fiscal_action", start=start), rule="period_to_date",
                       cause=T("period_to_date", "fiscal_cause"), measures=[name])
            row["checks"] = list(dict.fromkeys(row["checks"] + [issue]))
            row["needs_check"] = True

    def _insight_mvs(self):
        """Insights that show a mixed-grain measure get an MV at their grain (one per grain). The MV stores additive
        parts of the measures (each aggregate at its own grain, the two-step query of the reference SQL) and the
        insight formula combines them (_mv_build), so the MV can carry dashboard filter columns."""
        self._mv_src: dict[str, dict] = {}
        mixed = {m["measure"] for m in self.measure_rows if m.get("placement") == T("additive_parts", "placement")}
        if not mixed:
            return
        from ..analyze.planner import Planner
        from ..analyze.querygen import Naming

        names = self.names

        pm_source = self.pm_source

        class IncortaNaming(Naming):
            def view(self, table):
                return pm_source.get(table) or names.object(table)

        pl = Planner(self.report, self.model, dialect="spark")
        pl.naming = IncortaNaming()
        pl.qb.naming = pl.naming
        spark_plans = {p["id"]: p for p in pl.plan_report()}
        self._mv_pl = pl
        self._mv_rev = {IncortaNaming().view(t).lower(): t for t in self.tables}
        by_grain: dict[tuple, dict] = {}
        for p in self.plans:
            ms = [x["name"] if isinstance(x, dict) else x for x in p.get("measures") or []]
            hit = [m for m in ms if m in mixed or set(self.mindex.get(m, {}).get("depends_on") or []) & mixed]
            sp = spark_plans.get(p["id"])
            if not hit or not sp or not sp.get("sql"):
                continue
            grain = tuple((d["table"], d["column"]) for d in p.get("dims") or [])
            mv = by_grain.get(grain)
            if mv is None:
                dims = [d["column"] for d in p.get("dims") or []] or ["total"]
                name = T("additive_parts", "name", parts="_".join([ident(hit[0])] + [ident(x) for x in dims[:2]]))
                name = name.upper()[:60]
                mv = {"name": name, "pbi_table": "", "kind": T("additive_parts", "kind"),
                      "grain": " × ".join(d["column"] for d in p.get("dims") or [])
                      or T("additive_parts", "grain_total"),
                      "language": "Spark SQL", "sql": "", "reads": [], "columns": [], "key": "", "serves": [],
                      "reason": "", "rule": T("additive_parts", "rule"), "notes": [], "reviews": [], "decision": "",
                      "status": PROPOSED, "measures": [], "parts": [], "formulas": {}}
                self.mvs.append(mv)
                by_grain[grain] = mv
                self._mv_src[name] = {"plan": p, "measures": [], "spark_sql": sp["sql"], "extra": []}
            src = self._mv_src[mv["name"]]
            src["measures"] += [m for m in ms if m not in src["measures"]]
            mv["measures"] += [m for m in hit if m not in mv["measures"]]
            mv["serves"].append(p["id"])
            p["_mv"] = mv["name"]
        for mv in by_grain.values():
            mv["reason"] = T("additive_parts", "reason_one" if len(mv["measures"]) == 1 else "reason_many",
                             measures=", ".join(mv["measures"]))
            self._mv_build(mv)
        if by_grain:
            self.decision(T("additive_parts", "decision_topic"),
                          T("additive_parts", "decision", n=len(by_grain), measures=", ".join(sorted(mixed))),
                          T("additive_parts", "decision_options"), T("additive_parts", "decision_recommendation"),
                          T("additive_parts", "decision_reason"), rule="additive_parts")

    def _mv_reference_sql(self, ref_sql: str, rename: dict | None = None) -> tuple[str, set, dict]:
        """The insight's reference SQL (Spark, Incorta object names) with the Incorta column names: (sql, physical
        formula columns it reads, alias -> Power BI table). `rename` maps the output names of the grain columns (the
        Power BI names) to the Incorta names, for the CTE columns and aliases that carry them."""
        import sqlglot
        from sqlglot import exp as sx
        names, rev = self.names, self._mv_rev
        alias: dict = {}
        formula_cols: set = set()
        try:
            tree = sqlglot.parse_one(ref_sql, read="spark")
            for t in tree.find_all(sx.Table):
                full = (f"{t.db}.{t.name}" if t.db else t.name).lower()
                if full in rev:
                    alias[t.alias_or_name] = rev[full]
            for c in tree.find_all(sx.Column):
                if c.table in alias:
                    t = alias[c.table]
                    if self.is_calc(t, c.name) and t not in names.mv_only:
                        formula_cols.add(f"{names.object(t)}.{names.column(t, c.name)}")
                    c.set("this", sx.to_identifier(names.column(t, c.name)))
                elif rename and c.name in rename:
                    c.set("this", sx.to_identifier(rename[c.name]))
            for a in tree.find_all(sx.Alias) if rename else ():
                if a.alias in rename:
                    a.set("alias", sx.to_identifier(rename[a.alias]))
            sql = tree.sql(dialect="spark", pretty=True)
        except Exception as ex:  # noqa: BLE001
            sql = f"-- [MANUAL CHECK REQUIRED] could not convert the reference SQL ({ex})\n" + ref_sql
        return sql, formula_cols, alias

    # ---- step 5a: insights whose measures aggregate several facts ------------------------------------------
    def _stitch(self):
        """Multi-fact insights (no fact reaches the others): Incorta sets the base per measure pill (Base Field), so
        each measure's Base Field is the fact it aggregates, provided every grouping column of the insight and every
        slicer of its tab reaches every one of those facts (a column of one fact only becomes the shared
        <table>_<column>_Filter_MV both facts join to). Otherwise (no shared dimension, a measure over several facts,
        a measure whose facts are not known yet, a column a fact cannot share) the tab is tab-mv and the base is the
        tab MV."""
        mmap: dict[str, list] = {}
        tabs = {}
        for t in self.tab_closure.get("tabs", []):
            tabs[t["name"]] = t
            for m in t.get("measures") or []:
                mmap.setdefault(m["name"], list(m.get("agg_tables") or []))
        stitched, stacked = [], []
        for i in self.insight_rows:
            p = next((p for p in self.plans if p["id"] == i["id"]), None)
            if not p or not p.get("_multi_facts"):
                continue
            tab = tabs.get(i["tab"]) or {}
            _plan_rule(i, "multi_fact")
            why = self._stitch_one(i, p, mmap, tab)
            if why == _STACK:
                stacked.append((i, p, tab))
            elif why:
                self._to_tab_mv(i, p, tab, why)
            elif i.get("base_fields"):
                stitched.append(i["id"])
        if stacked:
            self._stack_route(stacked, mmap)
        if stitched:
            self.check(", ".join(stitched), T("multi_fact", "issue"), T("multi_fact", "impact"),
                       T("multi_fact", "action"), rule="multi_fact", insights=stitched)

    def _stitch_one(self, i: dict, p: dict, mmap: dict, tab: dict) -> str:
        """Give the insight a Base Field per measure; '' when done, else why it needs the tab MV."""
        for w in tab.get("why_mv") or []:
            if w.get("rule") == "no_shared_dimension" and str(w.get("reason", "")).startswith(f"{i['id']} "):
                return w["reason"]
        status = {r["measure"]: r.get("status") for r in self.measure_rows}
        for mn in self._mnames(p):                 # one measure over several facts: the stacked fact MV
            own = [t for t in mmap.get(mn, []) if t in self.tables and self._is_fact(t)]
            if len({self.names.object(t) for t in own}) > 1:
                return _STACK
        fields, facts = [], {}
        for x in p.get("measures") or []:
            mn = x["name"] if isinstance(x, dict) else x
            tables = [t for t in mmap.get(mn, []) if t in self.tables]
            own = [t for t in tables if self._is_fact(t)] or tables
            objs = list(dict.fromkeys(self.names.object(t) for t in own))
            if len(objs) > 1:
                return T("multi_fact", "one_measure_facts", measure=mn, facts=", ".join(own))
            if not objs:
                if is_open(status.get(mn)):
                    return T("multi_fact", "waits", measure=mn)
                fields.append({"measure": mn, "fact": "", "table": ""})
                continue
            fields.append({"measure": mn, "fact": objs[0], "table": own[0]})
            facts[objs[0]] = own[0]
        if len(facts) < 2:                        # one fact after all: a plain base table
            i["base_table"] = next(iter(facts), "") or i["base_table"]
            return ""
        cols = [(d["table"], d["column"], "group", self.names.object(d["table"])) for d in p.get("dims") or []]
        cols += [(f["table"], f["column"], "slicer", f.get("object") or self.names.object(f["table"]))
                 for f in self.filters if f["tab"] == i["tab"]]
        fixes, unfiltered = [], []
        for t, c, kind, target in cols:
            for fobj, ft in facts.items():
                if target in self._reach(fobj):
                    continue
                if not self._pbi_filters(t, ft):
                    # Power BI does not filter ft by t[c] either: a join would change its numbers
                    ms = [b["measure"] for b in fields if b["table"] == ft]
                    if kind == "group":
                        return T("multi_fact", "group_not_filtered", table=t, column=c, fact=ft,
                                 measures=", ".join(ms))
                    unfiltered.append(T("multi_fact", "slicer_not_filtered", table=t, column=c, fact=ft,
                                        measures=", ".join(ms)))
                    continue
                cf = next((x for (tt, x) in self.cols if tt == ft and ident(x).lower() == ident(c).lower()), None)
                if cf is None:
                    return T("multi_fact", "no_column", table=t, column=c, fact=ft,
                             kind=T("multi_fact", "kind_group" if kind == "group" else "kind_slicer"))
                fixes.append((t, c, kind, fobj, ft, cf))
        for t, c, kind, fobj, ft, cf in fixes:
            obj, col = self._shared_filter_column(t, c)
            self._add_join(fobj, ft, obj, obj.split(".")[-1], [self.names.column(ft, cf)],
                           T("multi_fact", "join_why", fact=ft, fact_column=cf, object=obj.split(".")[-1], table=t,
                             column=c, insight=i["id"]),
                           parent_cols=[col], source=T("multi_fact", "join_source"))
            if kind == "group":
                i["dimensions"] = i["dimensions"].replace(self._bv_col(t, c), f"{obj}.{col}")
                note = T("multi_fact", "group_note", table=t, column=c, object=obj, shared=col,
                         facts=", ".join(facts.values()))
            else:
                for f in self.filters:
                    if f["tab"] == i["tab"] and (f["table"], f["column"]) == (t, c) and f.get("object") != obj:
                        f["object"] = obj
                        if obj != self.names.object(t):
                            f["field"] = f"{obj}.{col}"
                            f.setdefault("notes", []).append(T("multi_fact", "filter_note", object=obj, shared=col,
                                                               insight=i["id"]))
                note = T("multi_fact", "slicer_note", table=t, column=c, fact=ft, object=obj)
            note += T("multi_fact", "join_check", fact=ft, column=cf)
            if note not in i["notes"]:
                i["notes"].append(note)
        i["notes"] += [n for n in unfiltered if n not in i["notes"]]
        i["base_table"] = ""
        i["base_fields"] = fields
        i["base_text"] = T("multi_fact", "base_text", fields="; ".join(
            T("multi_fact", "base_field", measure=b["measure"], fact=b["fact"] or T("multi_fact", "base_field_none"))
            for b in fields))
        i["notes"].append(T("multi_fact", "insight_note"))
        return ""

    # ---- step 5b: stacked fact MV for measures that combine facts -------------------------------------------
    @staticmethod
    def _mnames(p: dict) -> list[str]:
        return [x["name"] if isinstance(x, dict) else x for x in p.get("measures") or []]

    def _mir(self, mn: str):
        """The measure's IR as the insight formulas read it (counts of a prior-period fact keep the current rows)."""
        m = self.mindex.get(mn) or {}
        tr = m.get("translation")
        return current_rows(tr.ir, getattr(self, "pm", None)) if tr is not None and tr.ir is not None else None

    def _same_col(self, t: str, c: str) -> str | None:
        return next((x for (tt, x) in self.cols if tt == t and ident(x).lower() == ident(c).lower()), None)

    def _stack_route(self, stacked: list, mmap: dict):
        """Insights with a measure over several facts: one stacked fact MV per set of facts (the facts every measure
        of the insight aggregates), reused across tabs; the insight is based on it and each measure's formula reads
        its parts. Facts that share no dimension used on the tab, or a grouping column the stack cannot apply to a
        fact: the tab MV."""
        graph = self.translator.graph or RelGraph(self.model.get("relationships", []))
        specs, todo = {}, []
        for i, p, tab in stacked:
            facts = sorted({t for mn in self._mnames(p) for t in mmap.get(mn, [])
                            if t in self.tables and self._is_fact(t)})
            need = self._stack_need(i, p, tab, facts, graph)
            if isinstance(need, str):
                self._to_tab_mv(i, p, tab, need)
                continue
            s = specs.setdefault(tuple(facts), {"facts": facts, "keys": {}, "fcols": {}, "kept": set(),
                                               "parts": set(), "insights": [], "measures": []})
            for k, m in need["keys"].items():
                s["keys"].setdefault(k, {}).update(m)
            for k, m in need["fcols"].items():
                s["fcols"].setdefault(k, {"table": m["table"], "column": m["column"], "from": {}})["from"].update(
                    m["from"])
            s["kept"] |= need["kept"]
            s["parts"] |= need["parts"]
            s["insights"].append(i["id"])
            s["measures"] += [mn for mn in need["cross"] if mn not in s["measures"]]
            todo.append((i, p, tab, tuple(facts), need))
        mvs = {k: self._stack_mv(s) for k, s in specs.items()}
        for i, p, tab, k, need in todo:
            self._on_stack(i, p, tab, mvs[k], need)

    def _stack_need(self, i: dict, p: dict, tab: dict, facts: list, graph):
        """What the insight needs from the stack (keys, columns, parts), or why it needs the tab MV."""
        common = set.intersection(*[graph.expanded(f) - {f} for f in facts]) if facts else set()
        cols = [(d["table"], d["column"], "group") for d in p.get("dims") or []]
        cols += [(f["table"], f["column"], "slicer") for f in self.filters if f["tab"] == i["tab"]]
        used = ({t for t, _, _ in cols} | {g["table"] for g in tab.get("grain") or []}) - set(facts)
        if not (common & used if used else common):
            return T("stack", "no_shared_dimension", insight=i["id"], facts=", ".join(facts))
        need = {"keys": {}, "fcols": {}, "kept": set(), "parts": set(), "issues": [], "cross": []}
        parents = [{x[0]: x for x in graph.parents.get(f, []) if x[0] in self.tables} for f in facts]
        for par in sorted(set.intersection(*[set(x) for x in parents])):     # dimensions every fact joins
            for f, xs in zip(facts, parents):
                if xs[par][2] == parents[0][par][2]:
                    need["keys"].setdefault((par, xs[par][2]), {})[f] = xs[par][1]
        for t, c, kind in cols:
            if t in facts:
                have = {F: (c if F == t else self._same_col(F, c)) for F in facts}
                have = {F: x for F, x in have.items() if x}
                need["fcols"].setdefault(col_key(t, c), {"table": t, "column": c, "from": {}})["from"].update(have)
                probs = [(F, "own" if F in have else "drop") for F in facts
                         if F != t and (F not in have or not self._pbi_filters(t, F))]
            else:
                via = {F: [x for x in graph.parents.get(F, []) if x[0] in self.tables and t in graph.expanded(x[0])]
                       for F in facts}
                via = {F: xs for F, xs in via.items() if xs}
                if not via:            # no fact reaches t: Incorta and Power BI both ignore it (filter reach checks)
                    continue
                n = Counter(x[0] for xs in via.values() for x in {x[0]: x for x in xs}.values())
                parent = sorted(n, key=lambda x: (-n[x], x))[0]       # the dimension most facts join (one path)
                for F, xs in via.items():
                    x = next((x for x in xs if x[0] == parent), None)
                    if x:
                        need["keys"].setdefault((parent, x[2]), {})[F] = x[1]
                probs = [(F, "drop") for F in facts if not any(x[0] == parent for x in via.get(F, []))]
            for F, what in probs:
                pbi = self._pbi_filters(t, F)
                if kind == "group":
                    why = ((T("stack", "why_no_column", column=c) if t in facts else T("stack", "why_no_key"))
                           if what == "drop" else T("stack", "why_split", column=c))
                    return T("stack", "group_fail", table=t, column=c, fact=F, why=why,
                             pbi=T("stack", "pbi_filters") if pbi else T("stack", "pbi_repeats", fact=F))
                if what == "own":
                    text = T("stack", "issue_own", fact=F, table=t, column=c)
                else:
                    text = T("stack", "issue_drop", fact=F, table=t, column=c,
                             pbi=T("stack", "pbi_filters" if pbi else "pbi_keeps"))
                need["issues"].append(text)
        for mn in self._mnames(p):
            ir = self._mir(mn)
            if ir is None:
                continue
            tables = set()
            for a in walk(ir):
                if not isinstance(a, Agg) or a.table not in facts:
                    continue
                tables.add(a.table)
                if a.func == "SUM" and not a.distinct and isinstance(a.arg, Col) and a.arg.table == a.table:
                    need["parts"].add((a.table, a.arg.column))
                else:
                    need["kept"] |= {(x.table, x.column) for x in walk(a.arg) if isinstance(x, Col) and x.table in facts}
                if a.pred is not None:
                    need["kept"] |= {(x.table, x.column) for x in walk(a.pred)
                                     if isinstance(x, Col) and x.table in facts and x.column != "Row_Type"}
            if len(tables) > 1:
                need["cross"].append(mn)
        return need

    def _stack_mv(self, s: dict) -> dict:
        """The stacked fact MV of one set of facts: its columns, Spark SQL, joins to the shared dimensions."""
        facts, schema = s["facts"], self.names.schema
        name = T("stack", "name", facts="_".join(ident(f) for f in facts))
        obj = f"{schema}.{name}"
        pm = getattr(self, "pm", None) or {}
        src = {f: (f"{schema}.{pm[f]['name']}" if f in pm else self.names.object(f)) for f in facts}
        taken, columns, colmap, parts, incorta = {"source_fact"}, [], {}, {}, {}

        def take(n: str, alt: str) -> str:
            for cand in [n, alt] + [f"{alt}_{k}" for k in range(2, 99)]:
                if cand.lower() not in taken:
                    taken.add(cand.lower())
                    return cand
            raise ValueError(n)

        def typ(t, c):
            return SPARK_TYPE.get(self.ctype(t, c), "STRING")

        row_type = any(f in pm for f in facts)
        if row_type:
            taken.add("row_type")
            columns.append({"name": "Row_Type", "type": "STRING", "kind": "row_type",
                            "from": {f: "Row_Type" for f in facts if f in pm}})
        for (par, pk), m in sorted(s["keys"].items()):
            frm = {f: self.names.column(f, fk) for f, fk in m.items()}
            same = next((c for c in columns if c["kind"] == "key" and c["from"] == frm), None)
            if same:                                   # the same foreign keys: one column, one more join
                same["parents"].append((par, pk))
                continue
            n = take(self.names.column(par, pk), f"{ident(par)}_{self.names.column(par, pk)}")
            columns.append({"name": n, "type": typ(par, pk), "kind": "key", "group": True, "parents": [(par, pk)],
                            "from": frm})
            for f, fk in m.items():
                colmap.setdefault(col_key(f, fk), n)
                incorta[col_key(f, fk)] = self.names.column(f, fk)
        for k, m in sorted(s["fcols"].items()):
            t, c = m["table"], m["column"]
            n = take(self.names.column(t, c), f"{ident(t)}_{self.names.column(t, c)}")
            columns.append({"name": n, "type": typ(t, c), "kind": "col", "group": True, "source": k,
                            "from": {f: self.names.column(f, x) for f, x in m["from"].items()}})
            for f, x in m["from"].items():
                colmap[col_key(f, x)] = n
                incorta[col_key(f, x)] = self.names.column(f, x)
        for f, c in sorted(s["kept"]):
            incorta[col_key(f, c)] = self.names.column(f, c)
            if col_key(f, c) in colmap:
                continue
            n0 = self.names.column(f, c)
            same = next((x for x in columns if x["kind"] == "col" and not x.get("group") and x["name"] == n0
                         and x["type"] == typ(f, c) and f not in x["from"]), None)
            if same:
                same["from"][f] = n0
                colmap[col_key(f, c)] = n0
                continue
            n = take(n0, f"{ident(f)}_{n0}")
            columns.append({"name": n, "type": typ(f, c), "kind": "col", "from": {f: n0}})
            colmap[col_key(f, c)] = n
        for f, c in sorted(s["parts"]):
            incorta[col_key(f, c)] = self.names.column(f, c)
            n = take(f"{ident(f)}_{self.names.column(f, c)}", f"{ident(f)}_{self.names.column(f, c)}_part")
            t = typ(f, c)
            columns.append({"name": n, "type": t if t in ("DOUBLE", "BIGINT") else "DOUBLE", "kind": "part",
                            "from": {f: self.names.column(f, c)}})
            parts[col_key(f, c)] = n
        spec = {"facts": [{"table": f, "value": ident(f), "source": src[f]} for f in facts], "columns": columns,
                "colmap": colmap, "parts": parts, "incorta": incorta, "row_type": row_type}
        fcols = {(x["table"], x["column"]) for x in self.formula_cols if x.get("home") == "Physical formula column"}
        used = sorted({(f, k.split("[", 1)[1][:-1]) for k in incorta for f in facts if k.startswith(f + "[")} & fcols)
        notes = [T("stack", "note_rows", facts=", ".join(facts)), T("stack", "note_parts")]
        if row_type:
            notes.append(T("stack", "note_row_type", facts=", ".join(f for f in facts if f in pm)))
        if used:
            notes.append(T("stack", "formula_columns", manual=MANUAL,
                           columns=", ".join(f"{t}[{c}]" for t, c in used)))
        mv = {"name": name, "pbi_table": "", "kind": T("stack", "kind"),
              "grain": T("stack", "grain", facts=", ".join(facts)),
              "language": "Spark SQL", "sql": stack_sql(spec), "reads": [src[f] for f in facts],
              "columns": ["Source_Fact"] + [c["name"] for c in columns], "key": "", "serves": list(s["insights"]),
              "reason": T("stack", "reason", measures=", ".join(s["measures"]) or T("stack", "reason_default"),
                          facts=", ".join(facts)),
              "rule": T("stack", "rule"), "notes": notes, "reviews": [], "decision": "",
              "status": PROPOSED, "measures": list(s["measures"]), "stack": spec}
        self.mvs.append(mv)
        for c in columns:
            for par, pk in c.get("parents") or []:
                self._add_join(obj, name, self.names.object(par), par, [c["name"]],
                               T("stack", "join_keys", mv=name, parent=par,
                                 keys=", ".join(f"{f}.{k}" for f, k in c["from"].items())),
                               parent_cols=[self.names.column(par, pk)], source=T("stack", "join_source"))
        return mv

    def _on_stack(self, i: dict, p: dict, tab: dict, mv: dict, need: dict):
        """Base the insight on the stacked fact MV: its formulas read the stack's parts, its fact columns read the
        stack's columns, slicers on a fact column point at the shared filter list the stack joins."""
        spec, name = mv["stack"], mv["name"]
        obj = f"{self.names.schema}.{name}"
        facts = [f["table"] for f in spec["facts"]]
        mnames = self._mnames(p)
        i.update({"base_table": obj, "base_fields": [], "base_text": "", "_stack": name})
        for k, m in need["fcols"].items():
            t, c = m["table"], m["column"]
            n = spec["colmap"][col_key(t, c)]
            if any((d["table"], d["column"]) == (t, c) for d in p.get("dims") or []):
                i["dimensions"] = i["dimensions"].replace(self._bv_col(t, c), f"{obj}.{n}")
            for f in self.filters:
                if f["tab"] == i["tab"] and (f["table"], f["column"]) == (t, c):
                    fo, fc = self._shared_filter_column(t, c)
                    if fo != obj:
                        self._add_join(obj, name, fo, fo.split(".")[-1], [n],
                                       T("stack", "join_filter", mv=name, column=n, object=fo.split(".")[-1], table=t,
                                         pbi_column=c),
                                       parent_cols=[fc], source=T("stack", "join_source"))
                    if f.get("object") != fo:
                        f["object"], f["field"] = fo, f"{fo}.{fc}"
                        f.setdefault("notes", []).append(T("stack", "filter_note", object=fo, column=fc, table=t,
                                                           mv=name))
        v = next((v for v in tab.get("visuals") or [] if v.get("id") == i["id"]), {})
        homes = v.get("measure_homes") or {}
        status = {r["measure"]: r for r in self.measure_rows}
        formulas, rs = [], []
        for mn in mnames:
            r = status.get(mn)
            ir = self._mir(mn)
            if r is None or is_open(r.get("status")) or ir is None:
                if homes.get(mn) == "result_set" or (r and is_open(r.get("status"))):
                    rs.append(mn)
                continue
            sf = StackFormula(obj, spec, self.names.full, key_of=self.key_of, typer=self.ctype,
                              level_dims=lambda n: self._dims_except(p, n.tables, n.columns, n.keep),
                              rank_dims=lambda n: self._dims_except(
                                  p, [x for x in n.over if isinstance(x, str)], [x for x in n.over if isinstance(x, Col)]))
            try:
                text = sf.r(ir)
            except _Unsupported:
                text = None
            if text is None:
                i["notes"].append(T("stack", "no_formula", manual=MANUAL, measure=mn, mv=name))
                i["status"] = NEEDS_DESIGN
                continue
            formulas.append({"measure": mn, "formula": text})
            if homes.get(mn) == "result_set" or any(isinstance(x, Rank) for x in walk(ir)):
                rs.append(mn)
            if mn in mv["measures"] and r is not None:
                note = T("stack", "measure_note", mv=name, formula=text)
                if note not in r["notes"]:
                    r["notes"].append(note)
        i["formulas"] = [f for f in i["formulas"] if f["measure"] not in mnames] + formulas
        i["measures"] = T("stack", "insight_measures", measures=", ".join(mnames), mv=name)
        fobjs = {self.names.object(f) for f in facts}
        i["objects"] = ", ".join(sorted({o for o in (i["objects"] or "").split(", ") if o and o not in fobjs} | {obj}))
        i["notes"].append(T("stack", "base_note", object=obj,
                            measures=", ".join(need["cross"]) or T("stack", "reason_default"),
                            facts=", ".join(facts)))
        if rs:
            i["notes"].append(T("stack", "result_set_note", mv=name, measures=", ".join(rs)))
        for text in dict.fromkeys(need["issues"]):
            i["notes"].append(T("stack", "issue_note", manual=MANUAL, issue=text))
            ck = self.__dict__.setdefault("_stack_checks", {})
            c = ck.get((name, text))
            if c is None:
                self.check(T("stack", "check_object", mv=name, insights=i["id"]), text,
                           T("stack", "check_impact"), T("stack", "check_action"), risk=T("stack", "check_risk"),
                           rule="stack", insights=[i["id"]])
                ck[(name, text)] = self.checks[-1]
            else:
                ids = c["object"].split(" (", 1)[1].rstrip(")").split(", ")
                if i["id"] not in ids:
                    c["object"] = T("stack", "check_object", mv=name, insights=", ".join(ids + [i["id"]]))
                    c["insights"].append(i["id"])

    def check_stacks(self, plan: dict, frames: dict | None = None) -> list[dict]:
        """Each stacked fact MV in DuckDB on the facts' rows saved in the .pbix: every measure over several facts
        on the stack = the per-fact results combined, by the key columns every fact fills."""
        import duckdb

        from ..analyze.profile import load_frames
        out = []
        for mv in [m for m in plan["mvs"] if m.get("stack")]:
            facts = [f["table"] for f in mv["stack"]["facts"]]
            fr = frames
            if fr is None:
                raw, _ = load_frames(self.model, set(facts))
                fr = {t: df.rename(columns={c: self.names.column(t, c) for c in df.columns})
                      for t, df in raw.items() if df is not None}
            measures = {mn: self._mir(mn) for mn in mv["measures"] if self._mir(mn) is not None}
            con = duckdb.connect()
            try:
                res = check_stack(con, mv, measures, fr, self.names.schema)
            except Exception as ex:  # noqa: BLE001 - reported, not raised
                res = {"mv": mv["name"], "status": "SQL error", "detail": str(ex).splitlines()[0][:300]}
            finally:
                con.close()
            out.append(res)
            mv["check"], mv["check_detail"] = res["status"], res["detail"]
            mv["notes"].append(f"check on the rows saved in the .pbix: {res['status']} ({res['detail']})")
        return out

    def _pbi_filters(self, t: str, ft: str) -> bool:
        """Does a filter on table t reach table ft in Power BI: from the one side to the many side of active
        relationships, and back over bidirectional, one-to-one and many-to-many ones."""
        if t == ft:
            return True
        graph = self.translator.graph or RelGraph(self.model.get("relationships", []))
        nxt: dict[str, set] = {}
        for many, ps in graph.parents.items():
            for one, _, _ in ps:
                nxt.setdefault(one, set()).add(many)
        for one, other, _ in graph._reverse:
            nxt.setdefault(other, set()).add(one)
        seen, q = {t}, [t]
        while q:
            for y in nxt.get(q.pop(), ()):
                if y not in seen:
                    seen.add(y)
                    q.append(y)
        return ft in seen

    def _to_tab_mv(self, i: dict, p: dict, tab: dict, why: str):
        """The multi-fact insight cannot be stitched: the tab is tab-mv and the insight's base is the tab MV, designed
        by hand (spec step 2: derived objects stay in the schema of the tables they read)."""
        name = T("tab_mv", "name", tab=ident(i["tab"])).upper()[:60]
        obj = f"{self.names.schema}.{name}"
        mv = next((m for m in self.mvs if m["name"] == name), None)
        if mv is None:
            grain = " × ".join(f"{g['table']}[{g['column']}]" for g in tab.get("grain") or []) \
                or T("tab_mv", "grain_default")
            sl = [f"{f['table']}[{f['column']}]" for f in self.filters if f["tab"] == i["tab"]]
            if sl:
                grain += T("tab_mv", "grain_filters", columns=", ".join(dict.fromkeys(sl)))
            mv = {"name": name, "pbi_table": "", "kind": T("tab_mv", "kind"), "grain": grain, "language": "Spark SQL",
                  "sql": "", "reads": [], "columns": [], "key": "", "serves": [], "reason": "",
                  "rule": T("tab_mv", "rule"), "notes": [], "reviews": [], "decision": "",
                  "status": NEEDS_DESIGN, "measures": [], "_refs": []}
            self.mvs.append(mv)
        ms = [x["name"] if isinstance(x, dict) else x for x in p.get("measures") or []]
        mv["serves"].append(i["id"])
        mv["measures"] += [m for m in ms if m not in mv["measures"]]
        mv["reads"] = sorted(set(mv["reads"]) | set(p.get("_multi_facts") or []))
        mv["notes"].append(T("tab_mv", "note", insight=i["id"], why=why))
        mv["reason"] = T("tab_mv", "reason", insights=", ".join(mv["serves"]))
        mv["_refs"].append((i["id"], p.get("sql") or ""))
        mv["sql"] = "\n".join(
            [lib().sql("tab_mv_header", name=name, grain=mv["grain"], measures=", ".join(mv["measures"]),
                       insights=", ".join(mv["serves"]))]
            + [T("tab_mv", "reference", insight=rid,
                 lines="\n".join(T("tab_mv", "reference_line", line=ln) for ln in sql.splitlines()))
               for rid, sql in mv["_refs"]])
        i["base_table"] = obj
        i["_tab_mv"] = name
        i["status"] = NEEDS_DESIGN
        i["notes"].append(T("tab_mv", "base_note", object=obj, why=why))
        if tab:
            if tab.get("class") != "tab-mv":
                counts = self.tab_closure.get("counts") or {}
                if tab.get("class") in counts:
                    counts[tab["class"]] -= 1
                    counts["tab-mv"] = counts.get("tab-mv", 0) + 1
                tab["class"] = "tab-mv"
            if not any(str(w.get("reason", "")).startswith(f"{i['id']}") for w in tab.setdefault("why_mv", [])):
                tab["why_mv"].append({"rule": T("tab_mv", "why_rule"), "measures": ms,
                                      "reason": T("tab_mv", "note", insight=i["id"], why=why)})

    def _mv_parts(self, measures: list[str], dims: list, filters: list, insight_dims: set):
        """The additive parts of the measures at the grain `dims` (+ the keys of their distinct counts): (query plan,
        parts by repr(aggregate), key dims), or None when a measure has no additive form (a total, rank, time shift,
        lookup or value of the visual inside it; MEDIAN; a part that the extra grain columns split only partly)."""
        from dataclasses import replace
        from ..analyze.querygen import Dim, MeasureSpec
        parts: dict[str, dict] = {}
        keys: list = []
        used: set = set()

        def uniq(n):
            n2, k = n, 2
            while n2.lower() in used:
                n2, k = f"{n}_{k}", k + 1
            used.add(n2.lower())
            return n2
        for mn in measures:
            m = self.mindex.get(mn) or {}
            ir = m["translation"].ir if m.get("translation") is not None else None
            if ir is None or any(isinstance(n, (Total, Scalar, TimeShift, Rank, Lookup, CorrAgg, Review))
                                 for n in walk(ir)):
                return None
            roles = {}
            if isinstance(ir, SafeDiv):
                roles = {repr(x): r for x, r in ((ir.num, "num"), (ir.den, "den")) if isinstance(x, Agg)}
            for a in top_aggs(ir):
                if repr(a) in parts:
                    continue
                if context_values(a) or (a.pred is not None and aggs_in(a.pred)):
                    return None
                base = ident(mn)
                if a.distinct:
                    if a.func != "COUNT" or not isinstance(a.arg, Col):
                        return None
                    if not any((d.table, d.column) == (a.arg.table, a.arg.column) for d in list(dims) + keys):
                        keys.append(Dim(table=a.arg.table, column=a.arg.column, display=a.arg.column))
                    parts[repr(a)] = {"kind": "distinct", "aggs": [(uniq(f"{base}_has"), a)], "table": a.table,
                                      "key": (a.arg.table, a.arg.column), "measure": mn}
                elif a.func == "AVG":
                    parts[repr(a)] = {"kind": "avg", "aggs": [(uniq(f"{base}_sum"), replace(a, func="SUM")),
                                                              (uniq(f"{base}_cnt"), replace(a, func="COUNT"))],
                                      "table": a.table, "measure": mn}
                elif a.func in ("MIN", "MAX"):
                    parts[repr(a)] = {"kind": a.func.lower(), "aggs": [(uniq(f"{base}_{a.func.lower()}"), a)],
                                      "table": a.table, "measure": mn}
                elif a.func in ("SUM", "COUNT"):
                    role = roles.get(repr(a)) or ("sum" if a.func == "SUM" else "cnt")
                    parts[repr(a)] = {"kind": "add", "aggs": [(uniq(f"{base}_{role}"), a)], "table": a.table,
                                      "measure": mn}
                else:
                    return None
        extra = [d for d in list(dims) + keys if (d.table, d.column) not in insight_dims]
        grain = list(dims) + keys
        split_aggs: set = set()
        for k, part in parts.items():
            reach = self._mv_pl.qb._reach(part["table"])
            split = [d.table in reach for d in extra]
            if extra and any(split) and not all(split):
                return None                   # split by some extra columns, repeated over others: no sum / max
            if extra and all(split):
                # the MV rows are those of the CTE with the most grain columns: a split part keeps all its rows only
                # when its table reaches every grain column (else months with no sales would drop out, say)
                if not all(d.table in reach for d in grain):
                    return None
                split_aggs.add(k)
            if part["kind"] in ("add", "avg"):
                part["read"] = "sum" if all(split) else "max"
        if extra:
            # rows with no split part are not in the MV: each measure must be blank there, as Power BI hides it
            for mn in measures:
                ir = self.mindex[mn]["translation"].ir
                if not _blank_when(ir, split_aggs):
                    return None
        specs = [MeasureSpec(name=n, out=n, ir=ag) for part in parts.values() for n, ag in part["aggs"]]
        if not specs:
            return None
        plan = self._mv_pl.qb.build(list(dims) + keys, specs, list(filters), [])
        if plan.reviews or not plan.sql:
            return None
        return plan, parts, keys

    @staticmethod
    def _dim_rename(names, dims) -> dict:
        out = {}
        for d in dims:
            out[d.out or d.column] = names.column(d.table, d.column)
            if d.sort_by:
                out[d.sort_out or d.sort_by] = names.column(d.table, d.sort_by)
        return out

    def _mv_build(self, mv: dict, extra=()) -> bool:
        """(Re)build an insight MV at the insight's grain + `extra` (dashboard filter columns it carries, kept across
        rebuilds) + the keys of its distinct counts, without the slicers' saved selections (the dashboard filters
        apply them). True: it stores additive parts and the insight formulas combine them; False: a measure has no
        additive form and it stores the finished values of the reference SQL."""
        src = self._mv_src[mv["name"]]
        p, names = src["plan"], self.names
        obj = f"{names.schema}.{mv['name']}"
        src["extra"] = list(dict.fromkeys(list(src.get("extra") or []) + list(extra)))
        insight_dims = {(d["table"], d["column"]) for d in p.get("dims") or []}
        add = [tc for tc in src["extra"] if tc not in insight_dims]
        src["added"] = add
        v = next((v for v in self.report.get("visuals", []) if v.get("id") == p["id"]), None)
        page = next((pg for pg in self.report.get("pages", []) if pg.get("name") == p.get("page")), {})
        try:
            fields = list((v or {}).get("fields") or []) + [
                {"role": "Dashboard filter", "kind": "Column", "table": t, "field": c, "agg": None, "active": True,
                 "display_name": c} for t, c in add]
            sp = self._mv_pl.plan_visual(dict(v, fields=fields), page.get("filters", []),
                                         self.report.get("report_filters", []), [])
            built = self._mv_parts(src["measures"], list(sp["dims"]), sp["filters"], insight_dims)
        except Exception:  # noqa: BLE001 - one MV must not stop the plan
            log.exception("insight MV %s", mv["name"])
            sp, built = {"sql": src["spark_sql"], "dims": [], "tables": []}, None
        dims_txt = [d["column"] for d in p.get("dims") or []]
        if built:
            plan, parts, keys = built
            all_dims = list(sp["dims"]) + keys
            sql, fcols, alias = self._mv_reference_sql(plan.sql, self._dim_rename(names, all_dims))
            fparts = {k: {"kind": x["kind"], "read": x.get("read"),
                          "columns": [n for n, _ in x["aggs"]] + ([names.column(*x["key"])] if x.get("key") else [])}
                      for k, x in parts.items()}
            formulas = {}
            for mn in src["measures"]:
                try:
                    formulas[mn] = MVPartFormula(obj, fparts).r(self.mindex[mn]["translation"].ir)
                except _Unsupported:
                    built = None
                    break
        if built:
            mv["sql"], mv["formulas"] = sql, formulas
            mv["columns"] = [names.column(d.table, d.column) for d in all_dims] + [
                n for x in parts.values() for n, _ in x["aggs"]]
            mv["parts"] = [{"column": n, "measure": x["measure"], "kind": x["kind"],
                            "read": x.get("read") or x["kind"], "key": names.column(*x["key"]) if x.get("key") else ""}
                           for x in parts.values() for n, _ in x["aggs"]]
            mv["grain"] = " × ".join(dims_txt + [T("additive_parts", "grain_filter", column=c) for _, c in add]
                                     + [T("additive_parts", "grain_key", column=d.column) for d in keys]) \
                or T("additive_parts", "grain_total")
            tables = plan.tables
            note = T("additive_parts", "note_parts")
        else:
            sql, fcols, alias = self._mv_reference_sql(sp.get("sql") or src["spark_sql"],
                                                       self._dim_rename(names, sp.get("dims") or []))
            mv["sql"], mv["formulas"], mv["parts"] = sql, {}, []
            mv["columns"] = [names.column(d.table, d.column) for d in sp.get("dims") or []] + src["measures"]
            mv["grain"] = " × ".join(dims_txt + [T("additive_parts", "grain_filter", column=c) for _, c in add]) \
                or T("additive_parts", "grain_total")
            tables = sp.get("tables") or []
            note = T("additive_parts", "note_finished", measures=", ".join(src["measures"]))
        mv["reads"] = sorted({names.object(t) for t in tables if t in self.tables}
                             or {names.object(a) for a in alias.values()})
        own_notes = (T("additive_parts", "note_parts"),
                     lib().template("additive_parts", "note_finished").split("{")[0])
        mv["notes"] = [n for n in mv["notes"] if not n.startswith(own_notes)]
        mv["notes"].insert(0, note)
        marker = T("additive_parts", "formula_columns_marker")
        mv["reviews"] = [r for r in mv["reviews"] if not r.startswith(marker)]
        if fcols:
            mv["reviews"].append(T("additive_parts", "formula_columns", columns=", ".join(sorted(fcols))))
        for i in getattr(self, "insight_rows", None) or []:
            if i["id"] in mv["serves"]:
                i["formulas"] = [f for f in i["formulas"] if f["measure"] not in mv["formulas"]] + [
                    {"measure": mn, "formula": mv["formulas"][mn]} for mn in src["measures"] if mn in mv["formulas"]]
        return bool(built)

    def _single_select(self, mv: dict, cols: list, tabs: list):
        """An MV that stores finished values and carries dashboard filter columns: the filters of its tabs become
        single-select (High Manual Check)."""
        for f in self.filters:
            if (f["table"], f["column"]) in cols and f["tab"] in tabs:
                f["type"] = T("additive_parts", "filter_single_select")
                note = T("additive_parts", "filter_note", mv=mv["name"])
                if note not in f.setdefault("notes", []):
                    f["notes"].append(note)
        text = ", ".join(f"{t}[{c}]" for t, c in cols)
        self.check(mv["name"], T("additive_parts", "single_select_issue", mv=mv["name"],
                                 measures=", ".join(mv["measures"]), columns=text),
                   T("additive_parts", "single_select_impact"),
                   T("additive_parts", "single_select_action", columns=text),
                   risk=T("additive_parts", "single_select_risk"), rule="additive_parts",
                   cause=T("additive_parts", "single_select_cause"), measures=mv["measures"])

    # ---- step 5b: every dashboard filter reaches every insight of its tab -----------------------------------
    def _reach(self, start: str) -> set[str]:
        """The Incorta objects an insight based on `start` can filter on: itself and every parent through the joins
        (child -> parent, recursively)."""
        up: dict[str, set] = {}
        for j in self.joins:
            if j["status"] != NOT_NEEDED and j.get("child"):
                up.setdefault(j["child"], set()).add(j["parent"])
        seen, todo = {start}, [start]
        while todo:
            for p in up.get(todo.pop(), ()):
                if p not in seen:
                    seen.add(p)
                    todo.append(p)
        return seen

    def _filter_reach(self) -> list[dict]:
        """(dashboard filter, insight) pairs of a tab where the filter's object is neither the insight's base object
        nor reachable from it through the joins (child -> parent): Incorta would ignore that slicer for the insight.
        An insight with no base table is checked from the objects its measures read."""
        out = []
        for f in self.filters:
            obj = f.get("object") or self.names.object(f["table"])
            for i in self.insight_rows:
                if i["tab"] != f["tab"] or i["pbi_visual"] == "slicer" or i.get("_tab_mv"):
                    continue                    # a tab MV carries the tab's slicer columns (its design says so)
                fields = [b["fact"] for b in i.get("base_fields") or []
                          if b["fact"] and self._pbi_filters(f["table"], b["table"])]
                if i.get("base_fields"):
                    if all(obj in self._reach(s) for s in fields):
                        continue
                    starts = fields
                else:
                    starts = [i["base_table"]] if i["base_table"] else [o for o in (i["objects"] or "").split(", ")
                                                                         if o]
                    if not starts or any(obj in self._reach(s) for s in starts):
                        continue
                mv = i["base_table"].split(".")[-1] if i["base_table"] else ""
                if not any(m["name"] == mv and m["kind"] == T("additive_parts", "kind") for m in self.mvs):
                    mv = ""
                out.append({"tab": f["tab"], "filter": f["pbi_field"], "table": f["table"], "column": f["column"],
                            "filter_object": obj, "insight": i["id"], "base": i["base_table"] or ", ".join(starts),
                            "mv": mv})
        return out

    def _add_join(self, child: str, child_table: str, parent: str, parent_table: str, cols: list[str], why: str,
                  parent_cols: list[str] | None = None, source: str | None = None):
        pcols = parent_cols or cols
        if any(j.get("child") == child and j.get("parent") == parent and j.get("child_columns") == cols
               for j in self.joins):
            return
        n = len([j for j in self.joins if j["status"] != NOT_NEEDED])
        source = source or T("filter_reach", "join_source_default")
        self.joins.append({"pbi_relationship": T("filter_reach", "join_relationship", source=source),
                           "child_table": child_table,
                           "parent_table": parent_table, "child_pbi": cols, "parent_pbi": pcols,
                           "type": T("filter_reach", "join_type"), "alias": "", "notes": [why], "status": PROPOSED,
                           "child": child, "parent": parent, "child_columns": cols, "parent_columns": pcols,
                           "key_unique": T("filter_reach", "join_key", parent=parent, columns=", ".join(pcols)),
                           "types_match": T("filter_reach", "join_types_same" if pcols == cols else "join_types_check"),
                           "id": f"J{n + 1}"})

    def _shared_filter_column(self, t: str, c: str) -> tuple[str, str]:
        """The (object, column) a dashboard filter on t[c] points at so that MVs carrying c can join to it: t itself
        when c is t's key, otherwise <t>_<c>_Filter_MV, the list of c's values that t (and the MVs) join to."""
        col = self.names.column(t, c)
        if (self.table_rows.get(t) or {}).get("key_cols") == [c]:
            return self.names.object(t), col
        name = T("filter_reach", "filter_mv", table=ident(t), column=ident(c))
        obj = f"{self.names.schema}.{name}"
        if any(m["name"] == name for m in self.mvs):
            return obj, col
        src = self.names.object(t)
        pm = t in (getattr(self, "pm", None) or {})
        where = T("filter_reach", "filter_mv_where", column=col) + (
            T("filter_reach", "filter_mv_where_current") if pm else "")
        self.mvs.append({
            "name": name, "pbi_table": "", "kind": T("filter_reach", "filter_mv_kind"),
            "grain": T("filter_reach", "filter_mv_grain", table=t, column=c),
            "language": "Spark SQL", "sql": lib().sql("filter_values_mv", column=col, source=src, where=where),
            "reads": [src], "columns": [c], "key": col, "serves": [],
            "reason": T("filter_reach", "filter_mv_reason", table=t, column=c, source=src, incorta_column=col),
            "rule": T("filter_reach", "filter_mv_rule"),
            "notes": [T("filter_reach", "filter_mv_note_blank")]
            + ([T("filter_reach", "filter_mv_note_current", source=src)] if pm else []),
            "reviews": [], "decision": "", "status": PROPOSED, "measures": []})
        self._add_join(src, t, obj, name, [col], T("filter_reach", "filter_mv_join", source=src, mv=name, table=t,
                                                   column=c))
        return obj, col

    def _fix_filter_reach(self, fails: list[dict]):
        """An insight on a mixed-grain MV the filter does not reach: the MV carries the filter column (its reference
        SQL is planned again with the column in the grain, without the slicer's saved selection), and the filter
        points at a column the MV shares: the filter table's key, or <table>_<column>_Filter_MV."""
        self._rebase(fails)
        by_mv: dict[str, list] = {}
        for x in fails:
            if x["mv"]:
                by_mv.setdefault(x["mv"], []).append(x)
        for name, xs in by_mv.items():
            mv = next(m for m in self.mvs if m["name"] == name)
            if name not in self._mv_src:
                continue
            cols = list(dict.fromkeys((x["table"], x["column"]) for x in xs))
            stored = self._mv_build(mv, cols)
            extra = self._mv_src[name]["added"]
            if not mv["sql"] or mv["sql"].startswith("-- [MANUAL CHECK"):
                continue
            tabs = sorted({x["tab"] for x in xs})
            mv["notes"].append(T("filter_reach", "mv_carries", columns=", ".join(f"{t}[{c}]" for t, c in cols),
                                 tabs=", ".join(tabs)))
            if extra and not stored:
                self._single_select(mv, extra, tabs)
            for t, c in cols:
                obj, col = self._shared_filter_column(t, c)
                self._add_join(f"{self.names.schema}.{name}", name, obj, obj.split(".")[-1], [self.names.column(t, c)],
                               T("filter_reach", "mv_join", mv=name, table=t, column=c))
                for f in self.filters:
                    if (f["table"], f["column"]) == (t, c) and f.get("object") != obj:
                        f["object"] = obj
                        if obj != self.names.object(t):
                            f["field"] = f"{obj}.{col}"
                            f["notes"] = [T("filter_reach", "filter_points", object=obj, column=col,
                                            table_object=self.names.object(t))]
            for i in self.insight_rows:
                if i["id"] in mv["serves"] and extra:
                    note = T("filter_reach", "insight_carries", mv=name, columns=", ".join(c for _, c in extra),
                             how=T("filter_reach", "insight_carries_parts" if stored else "insight_carries_single"))
                    if note not in i["notes"]:
                        i["notes"].append(note)

    def _rebase(self, fails: list[dict]):
        """An insight not on an MV whose base the filter does not reach: when one of the tables the visual aggregates
        (tab analysis, also for measures still waiting for a decision) reaches the filter, the insight's columns and
        every filter that reached the old base, it becomes the base table (Incorta's base is the table the measures
        aggregate; a dimension or the first fact in name order is not)."""
        by_ins: dict[str, list] = {}
        for x in fails:
            if not x["mv"] and self._pbi_reaches(x["insight"], x["table"]):
                by_ins.setdefault(x["insight"], []).append(x)
        for iid, xs in by_ins.items():
            i = next(r for r in self.insight_rows if r["id"] == iid)
            if i.get("base_fields") or i.get("_stack"):   # Base Field per measure / stacked fact MV: kept
                continue
            p = next((p for p in self.plans if p["id"] == iid), {})
            old = i["base_table"]
            tab_objs = {f.get("object") or self.names.object(f["table"]) for f in self.filters if f["tab"] == i["tab"]}
            kept = {o for o in tab_objs if old and o in self._reach(old)}
            need = kept | {self.names.object(d["table"]) for d in p.get("dims") or []}
            best = None
            for t in self._visual_agg(iid):
                if t not in self.tables:
                    continue
                cand = self.names.object(t)
                r = self._reach(cand)
                if cand == old or not need <= r:
                    continue
                hit = len([x for x in xs if x["filter_object"] in r])
                if hit and (best is None or hit > best[0]):
                    best = (hit, cand)
            if best is None:
                continue
            i["base_table"] = best[1]
            i["objects"] = ", ".join(sorted({o for o in (i["objects"] or "").split(", ") if o} | {best[1]}))
            i["notes"].append(T("filter_reach", "rebase_note", base=best[1],
                                old=old or T("filter_reach", "rebase_not_set")))

    def _visual_agg(self, insight_id: str) -> list[str]:
        """The tables a visual aggregates (tab analysis: measures, dependencies and implicit aggregates)."""
        for t in self.tab_closure.get("tabs", []):
            for v in t.get("visuals") or []:
                if v.get("id") == insight_id:
                    return list(v.get("agg_tables") or [])
        return []

    def _pbi_reaches(self, insight_id: str, table: str) -> bool:
        """Does Power BI apply a filter on `table` to the visual: the table is one the visual aggregates (or groups
        by, with no measure) or in its expanded table (many -> one)."""
        graph = self.translator.graph or RelGraph(self.model.get("relationships", []))
        p = next((p for p in self.plans if p["id"] == insight_id), None)
        if p is None:
            return False
        tables = set(self._visual_agg(insight_id))
        for x in p.get("measures") or []:
            mn = x["name"] if isinstance(x, dict) else x
            m = self.mindex.get(mn)
            if m and m.get("translation") is not None and m["translation"].ir is not None:
                tables |= {a.table for a in aggs_in(m["translation"].ir, into_scalar=True)}
        for ln in p.get("lineage") or []:
            if ln.get("kind") == "Implicit measure" and ln.get("column"):
                tables.add(ln["column"][0])
        if not tables:
            tables = {d["table"] for d in p.get("dims") or []}
        return any(table == t or table in graph.expanded(t) for t in tables)

    def _reach_checks(self, fails: list[dict]):
        """Pairs the joins and the MV fix do not cover: one Manual Check per filter (and Power BI behaviour)."""
        groups: dict[tuple, list] = {}
        for x in fails:
            groups.setdefault((x["tab"], x["filter"], self._pbi_reaches(x["insight"], x["table"])), []).append(x)
        for (tab, flt, pbi), xs in groups.items():
            ids = [x["insight"] for x in xs]
            bases = sorted({x["base"] for x in xs})
            obj = xs[0]["filter_object"]
            many = "many" if len(ids) > 1 else "one"
            impact = (T("filter_reach", f"impact_pbi_{many}", bases=", ".join(bases), object=obj) if pbi else
                      T("filter_reach", f"impact_ignored_{many}", table=flt.split("[")[0]))
            cid = self.check(T("filter_reach", "object", tab=tab, insights=", ".join(ids)),
                             T("filter_reach", "issue", filter=flt, insights=", ".join(ids)),
                             impact, T("filter_reach", "action", bases=", ".join(bases), object=obj),
                             risk=T("filter_reach", "risk_pbi" if pbi else "risk_ignored"), rule="filter_reach",
                             cause=T("filter_reach", "cause_pbi" if pbi else "cause_ignored", filter=flt), insights=ids)
            for f in self.filters:
                if f["tab"] == tab and f["pbi_field"] == flt:
                    f.setdefault("notes", []).append(T("filter_reach", "filter_note", insights=", ".join(ids),
                                                       check=cid))
            for i in self.insight_rows:
                if i["id"] in ids:
                    i["notes"].append(T("filter_reach", "insight_note", manual=MANUAL, filter=flt, check=cid))
                    _plan_rule(i, "filter_reach")

    def compose(self, text: str, own=None) -> str:
        """Replace the expanded text of business-view measures by a reference to them (readable formulas).
        Formulas with rank() or groupBy() stay expanded: those functions take the aggregation itself."""
        if not text or "rank(" in text.lower() or "groupBy(" in text:
            return text
        for other in getattr(self, "_bv_measures", []):
            if other is own or len(other["formula_expanded"]) < 24 or other["formula_expanded"] == text:
                continue
            if other["formula_expanded"] in text:
                text = text.replace(other["formula_expanded"], f"{self.names.bs}.{other['view']}.{other['incorta_name']}")
        return text

    # ---- step 5: insights ---------------------------------------------------------------------------------
    def _insights(self):
        rows, filters = [], []
        self._kpi_ts = []
        self.prompts: list[dict] = []
        for p in self.static:
            rows.append({"id": p["id"], "dashboard": self.report_name, "tab": p.get("page"), "title": p.get("title") or "",
                         "pbi_visual": p.get("visual_type"), "visualization": VISUAL_MAP.get(p.get("visual_type"),
                         "Recreate by hand"), "base_table": "", "dimensions": "", "measures": "", "filters": "",
                         "sort": "", "drill": "", "objects": "", "formulas": [], "notes": [], "status": PROPOSED,
                         "expected_rows": "", "reconciled": "-"})
        runs = ((self.data.get("checks") or {}).get("test_run") or {})
        hier = {}
        for h in self.model.get("hierarchies") or []:
            hier.setdefault((h.get("table"), h.get("level")), h.get("hierarchy"))
        for p in self.plans:
            vt = p.get("visual_type")
            mnames = [x["name"] if isinstance(x, dict) else x for x in p.get("measures") or []]
            dims, order_note = self._rank_order(p, mnames)
            dim_refs = [self._bv_col(d["table"], d["column"]) for d in dims]
            viz = VISUAL_MAP.get(vt, p.get("generic_type") or vt)
            if vt in ("tableEx", "table") and not mnames:
                viz = "Listing table"
            if vt == "slicer":
                for d in dims:
                    if self._parameter_slicer(p.get("page"), d["table"]):
                        self.prompts.append({"tab": p.get("page"), "visual": p["id"], "table": d["table"],
                                             "column": d["column"]})       # parameter_prompt: filters no data
                        continue
                    filters.append({"tab": p.get("page"), "field": self._bv_col(d["table"], d["column"]),
                                    "grain": self._column_grain(d["table"], d["column"]),
                                    "pbi_field": f"{d['table']}[{d['column']}]", "visual": p["id"],
                                    "table": d["table"], "column": d["column"], "object": self.names.object(d["table"]),
                                    "notes": [], "single": p.get("slicer_single"), "mode": p.get("slicer_mode"),
                                    "type": T("filter_reach", "filter_type"),
                                    "applies_to": T("filter_reach", "filter_applies")})
            formulas, notes, status, objects = [], [], PROPOSED, set()
            plan_rules: list[str] = []
            rs_spec = self._result_set(p, self._ignore_specs.get(p["id"])) or self._topn_set(p, mnames)
            for mn in mnames:
                mrow = next((r for r in self.measure_rows if r["measure"] == mn), None)
                if not mrow:
                    continue
                if is_open(mrow["status"]):
                    status = NEEDS_DESIGN
                    notes.append(T("needs_design", "waits", measure=mn,
                                   decision=mrow.get("decision") or T("needs_design", "waits_default")))
                    continue
                flagged = (mrow.get("flag_by_tab") or {}).get(p.get("page"))
                if rs_spec and mn in rs_spec["formulas"]:
                    formulas.append({"measure": mn, "formula": rs_spec["formulas"][mn]})
                elif mn in self.pm_formulas.get(p["id"], {}):
                    formulas.append({"measure": mn, "formula": self.pm_formulas[p["id"]][mn]})
                elif flagged:
                    formulas.append({"measure": mn, "formula": flagged})
                elif mrow.get("per_insight"):
                    text = self.insight_formula(self.mindex[mn]["translation"].ir, p)
                    formulas.append({"measure": mn, "formula": text})
            mvd = next((m for m in self.mvs if m["name"] == p.get("_mv")), None) if p.get("_mv") else None
            if mvd and mvd.get("formulas"):
                formulas = [f for f in formulas if f["measure"] not in mvd["formulas"]] + [
                    {"measure": mn, "formula": mvd["formulas"][mn]} for mn in mnames if mn in mvd["formulas"]]
            ts = [mn for mn in mnames if {"ago", "toDate"} & set(
                (next((r for r in self.measure_rows if r["measure"] == mn), {}) or {}).get("features", []))]
            date_tables = {n.date.table for mn in ts for n in walk(self.mindex[mn]["translation"].ir)
                           if isinstance(n, TimeShift)}
            pm_done = self.pm_formulas.get(p["id"], {})
            if pm_done:
                pmv = self.pm_insights[p["id"]]
                notes.append(T("prior_period_mv", "insight_note", measures=", ".join(pm_done), mv=pmv))
                plan_rules.append("prior_period_mv")
                objects.add(f"{self.names.schema}.{pmv}")
                ts = [mn for mn in ts if mn not in pm_done]
            period_rs = self._period_route(p, mnames, dims, pm_done, notes)
            self._calendar_route(p, mnames, notes, objects)
            if period_rs:
                ts = []
            if ts and not any(d["table"] in date_tables for d in dims):
                notes.append(T("time_shift", "no_date_grouping", manual=MANUAL, measures=", ".join(ts)))
                self._kpi_ts.append(p["id"])
            for d in dims:
                objects.add(self.names.object(d["table"]))
            for mn in mnames:
                m = self.mindex.get(mn)
                if m and m.get("translation") is not None and m["translation"].ir is not None:
                    for a in aggs_in(m["translation"].ir, into_scalar=True):
                        objects.add(self.names.object(a.table))
            fact_tables = [o for o in objects if any(self.names.object(t) == o and self._is_fact(t) for t in self.tables)]
            base = ""
            dim_grain = [t for mn in mnames for r in self.measure_rows if r["measure"] == mn
                         for t in r.get("base_tables", [])]
            if p["id"] in self.pm_insights and self.pm_formulas.get(p["id"]):
                base = f"{self.names.schema}.{self.pm_insights[p['id']]}"
            elif p.get("_mv"):
                base = f"{self.names.schema}.{p['_mv']}"
                objects.add(base)
                notes.append(T("additive_parts", "insight_note", mv=p["_mv"]))
                plan_rules.append("additive_parts")
            elif mnames and dim_grain and not fact_tables:
                base = self.names.object(dim_grain[0])
                notes.append(T("dimension_grain", "insight_note", base=base, table=dim_grain[0]))
                plan_rules.append("dimension_grain")
            elif mnames and fact_tables:
                base = self._choose_base(p, fact_tables, objects)
            elif dims and not mnames and vt != "slicer":
                base = self.names.object(dims[0]["table"])
                notes.append(T("date_table", "dimension_only"))
            if not base and not p.get("_multi_facts") and vt != "slicer" and (mnames or dims):
                # never no base: the tables the visual aggregates (tab analysis), else its first grouping column
                agg = [t for t in self._visual_agg(p["id"]) if t in self.tables]
                objs = list(dict.fromkeys(self.names.object(t) for t in ([t for t in agg if self._is_fact(t)] or agg)))
                if objs:
                    base = self._choose_base(p, objs, objects | set(objs))
                    if base:
                        notes.append(T("date_table", "base_aggregated", base=base))
                elif dims:
                    base = self.names.object(dims[0]["table"])
                    notes.append(T("date_table", "base_first_grouping", base=base))
            levels = [hier.get((d["table"], d["column"])) for d in dims]
            drill = ""
            if len([x for x in levels if x]) >= 2 and len(set(x for x in levels if x)) == 1:
                drill = f"drill down {' → '.join(d['column'] for d in dims)} (hierarchy {levels[0]})"
            run = runs.get(p["id"]) or {}
            rows.append({"id": p["id"], "dashboard": self.report_name, "tab": p.get("page"),
                         "title": p.get("title") or _auto_title(mnames, dims), "pbi_visual": vt, "visualization": viz,
                         "base_table": base, "dimensions": ", ".join(dim_refs),
                         "measures": ", ".join(self._measure_ref(mn) for mn in mnames),
                         "filters": "; ".join([_filter_text(f) for f in p.get("filters") or []]
                                              + ([visual_topn_text(p["topn"])] if p.get("topn") else [])),
                         "topn": p.get("topn"),
                         "sort": _sort_text(p.get("sort_text")), "drill": drill, "objects": ", ".join(sorted(objects)),
                         "formulas": formulas, "notes": ([order_note] if order_note else []) + notes
                         + list(p.get("notes") or [])[:3], "status": status,
                         "expected_rows": run.get("rows", "") if run.get("status") == "Runs" else "",
                         "reconciled": "-" if vt == "slicer" else "Not yet", "result_set_spec": rs_spec,
                         "period_result_set": period_rs,
                         "base_fields": [], "base_text": "", "plan_rules": plan_rules})
        return rows, filters

    def _leaf_aggs(self) -> list[tuple]:
        """(aggregate IR, measure) of every measure that is one aggregate (Total Sales = SUM(...) with a filter): the
        base measures a result set holds as columns."""
        out = []
        for m in self.measures:
            tr = m.get("translation")
            if tr is not None and isinstance(tr.ir, Agg):
                out.append((tr.ir, m["name"]))
        return out

    def _parameter_slicer(self, tab: str, table: str) -> bool:
        """A slicer on `table` filters no data (parameter_prompt): the table has no active relationship and no data
        visual of the tab aggregates it or groups by it (a model without relationships still filters its own table)."""
        if self.home_engine is None or not self.home_engine.disconnected(table):
            return False
        read_as_value = {t for t, _c in self.home_engine.pvs}       # SELECTEDVALUE reads: not an aggregation
        for t in self.tab_closure.get("tabs", []):
            if t.get("name") != tab:
                continue
            for v in t.get("visuals") or []:
                if str(v.get("visual_type") or "").lower().endswith("slicer"):
                    continue
                grouped = any(g and g[0] == table for g in v.get("grouping") or [])
                if grouped or (table in (v.get("agg_tables") or []) and table not in read_as_value):
                    return False
        return True

    def _column_grain(self, t: str, c: str, level: str | None = None) -> str | None:
        """The date grain of a column: an automatic date level, a date column (Day), or a period word of its name
        (library prior_period_mv grain_words); None for any other column."""
        if level:
            return {"year": "Year", "quarter": "Quarter", "month": "Month", "day": "Day"}.get(str(level).lower())
        if self.ctype(t, c) in ("date", "timestamp"):
            return "Day"
        words = set(re.findall(r"[a-z]+", re.sub(r"([a-z])([A-Z])", r"\1 \2", str(c)).lower()))
        for grain in GRAIN_ORDER:
            if words & set(lib().param("prior_period_mv", "grain_words")[grain]):
                return grain
        return None

    def _date_grain(self, p: dict, tables: set) -> str | None:
        """The finest date grain an insight groups by on the date tables of its time-series measures."""
        levels = {(x[0], x[1]): x[2] for x in self._visual(p["id"]).get("levels") or []}
        gs = [g for d in p.get("dims") or [] if d["table"] in tables
              for g in [self._column_grain(d["table"], d["column"], levels.get((d["table"], d["column"])))] if g]
        return min(gs, key=GRAIN_ORDER.index) if gs else None

    def _period_route(self, p: dict, mnames: list, dims: list, pm_done: dict, notes: list) -> str:
        """Per insight, where its period-to-date and whole-period measures are exact (manual_period_to_date,
        date_filter_shift): the period MV checks (skipped in pv_filters() where a single-select presentation variable
        on a column of that grain guarantees one period), the date grain checks of toDate() / ago(), and the result set
        of a period MV over PERIOD_MV_MAX_ROWS (its Result set text, returned)."""
        tops = {mn: top_shifts(self.mindex[mn]["translation"].ir) for mn in mnames
                if mn in self.mindex and self.mindex[mn].get("translation") is not None}
        tops = {mn: ns for mn, ns in tops.items() if ns}
        if not tops:
            return ""
        iid, tab = p["id"], p.get("page")
        periodic = [mn for mn, ns in tops.items() if any(period_spec(n) for n in ns)]
        if iid in self.period_too_big:
            info = self.period_too_big[iid]
            self.check(iid, T("manual_period_to_date", "too_big_issue", fact=info["fact"], rows=f"{info['rows']:,}",
                              max=f"{self.home_engine.settings.period_mv_max_rows:,}" if self.home_engine else ""),
                       T("manual_period_to_date", "too_big_impact", insights=iid),
                       T("manual_period_to_date", "too_big_action", date=f"{info['fact']}[{info['date']}]"),
                       rule="manual_period_to_date", cause=T("manual_period_to_date", "too_big_cause"),
                       insights=[iid], measures=periodic)
            return T("manual_period_to_date", "result_set", date=f"{info['fact']}[{info['date']}]",
                     measures=", ".join(f"[{m}]" for m in periodic))
        if pm_done:
            mv = self.pm_insights[iid]
            on_mv = [mn for mn in periodic if mn in pm_done]
            if on_mv:
                self.check(iid, T("manual_period_to_date", "one_month", measures=", ".join(on_mv), mv=mv),
                           T("manual_period_to_date", "one_month_impact"),
                           T("manual_period_to_date", "one_month_action"), rule="manual_period_to_date",
                           cause=T("manual_period_to_date", "one_month_cause"), insights=[iid], measures=on_mv)
                self.checks[-1]["period_one"] = {"tab": tab, "grain": "Month"}
            whole = {}
            for mn in pm_done:
                for n in tops.get(mn, []):
                    if n.kind == "ago" and n.whole and period_spec(n) is None:
                        whole.setdefault(n.part, []).append(mn)
            for part, ms in sorted(whole.items()):
                ms = list(dict.fromkeys(ms))
                self.check(iid, T("date_filter_shift", "one_period", measures=", ".join(ms), mv=mv, part=part.lower()),
                           T("date_filter_shift", "one_period_impact", part=part.lower()),
                           T("date_filter_shift", "one_period_action", part=part.lower()), rule="date_filter_shift",
                           cause=T("date_filter_shift", "one_period_cause", part=part.lower()), insights=[iid],
                           measures=ms)
                self.checks[-1]["period_one"] = {"tab": tab, "grain": part}
            return ""
        dtables = {n.date.table for ns in tops.values() for n in ns}
        if not any(d["table"] in dtables for d in dims):
            return ""
        grain = self._date_grain(p, dtables)
        if grain is None:
            return ""
        coarse, fine, lag, shift = [], [], [], {}
        for mn, ns in tops.items():
            for n in ns:
                spec = period_spec(n)
                if spec is not None:
                    td = n if n.kind == "todate" else n.expr
                    if GRAIN_ORDER.index(grain) > GRAIN_ORDER.index("Month"):
                        coarse.append(mn)
                    elif grain in ("Day", "Week") and (td.whole or td.n):
                        fine.append(mn)
                    if td.n:
                        lag.append(mn)
                elif n.kind == "ago" and n.whole and n.part != grain:
                    shift.setdefault((n.part, n.n), []).append(mn)
        g = grain.lower()
        if coarse:
            ms = list(dict.fromkeys(coarse))
            self.check(iid, T("manual_period_to_date", "coarse", measures=", ".join(ms), grain=g),
                       T("manual_period_to_date", "coarse_impact", grain=g),
                       T("manual_period_to_date", "coarse_action", grain=g), rule="manual_period_to_date",
                       cause=T("manual_period_to_date", "coarse_cause", grain=g), insights=[iid], measures=ms)
        if fine:
            ms = list(dict.fromkeys(fine))
            issue = T("manual_period_to_date", "fine", manual=MANUAL, measures=", ".join(ms), grain=g)
            notes.append(issue)
            self.check(iid, issue.replace(MANUAL, "").strip(), T("manual_period_to_date", "fine_impact", grain=g),
                       T("manual_period_to_date", "fine_action"), "High", rule="manual_period_to_date",
                       cause=T("manual_period_to_date", "fine_cause", grain=g), insights=[iid], measures=ms)
        if lag:
            notes.append(T("manual_period_to_date", "lag_note"))
        for (part, n), ms in sorted(shift.items()):
            ms = list(dict.fromkeys(ms))
            issue = T("date_filter_shift", "grain", manual=MANUAL, measures=", ".join(ms), part=part.lower(), n=n,
                      grain=g)
            notes.append(issue)
            self.check(iid, issue.replace(MANUAL, "").strip(), T("date_filter_shift", "grain_impact", part=part.lower()),
                       T("date_filter_shift", "grain_action", part=part.lower()), "High", rule="date_filter_shift",
                       cause=T("date_filter_shift", "grain_cause", part=part.lower(), grain=g), insights=[iid],
                       measures=ms)
        return ""

    def _pm_mvs(self):
        """ago() and toDate() need a date grouping in the insight. An insight with time-series measures and no date
        grouping reads <fact>_PM_MV instead: the fact's rows UNION ALL a copy moved forward by each ago() offset
        (<col>_PM ...) UNION ALL, for each period to date (YTD / QTD / MTD, through the previous month-end, the previous
        year's), the rows copied into the later months of their period (<col>_YTD ...); the measure is sum(<col>_PM) /
        sum(<col>_YTD). The MV then is the fact's Incorta object: every insight, join and business view on the fact
        reads it (one fact, so a slicer on the fact's own columns reaches every insight); <fact>_MV is its source.
        Period copies that would pass PERIOD_MV_MAX_ROWS are not built: those insights are result sets (a check)."""
        self.pm_insights: dict[str, str] = {}
        self.pm_formulas: dict[str, dict] = {}
        self.pm: dict[str, dict] = {}
        self.pm_source: dict[str, str] = {}
        self.period_too_big: dict[str, dict] = {}            # insight id -> {fact, rows, measures}
        rels = self.model.get("relationships", [])
        want: dict[str, dict] = {}
        for p in self.plans:
            dims = p.get("dims") or []
            mnames = [x["name"] if isinstance(x, dict) else x for x in p.get("measures") or []]
            tops = [n for mn in mnames if mn in self.mindex and self.mindex[mn].get("translation") is not None
                    for n in top_shifts(self.mindex[mn]["translation"].ir)]
            ago = [n for n in tops if n.kind == "ago" and n.n > 0 and n.part in PM_MONTHS and period_spec(n) is None
                   and not any(isinstance(x, TimeShift) for x in walk(n.expr))]       # the copies move back only
            periods = [period_spec(n) for n in tops if period_spec(n) is not None]
            if not (ago or periods) or any(d["table"] in {n.date.table for n in tops} for d in dims):
                continue
            exprs = [n.expr for n in ago] + [x[3] for x in periods]
            facts = {a.table for e in exprs for a in aggs_in(e)}
            if len(facts) != 1:
                continue
            fact = facts.pop()
            date_tables = {n.date for n in tops}
            rel = [r for r in rels if r.get("from_table") == fact and r.get("active", True)
                   and any(r.get("to_table") == d.table and r.get("to_column") == d.column for d in date_tables)]
            if len(rel) != 1 or len(date_tables) != 1:
                continue
            w = want.setdefault(fact, {"date": rel[0]["from_column"], "shifts": [], "periods": [], "summed": set(),
                                       "plans": []})
            w["shifts"] += [x for x in dict.fromkeys((n.n, n.part) for n in ago) if x not in w["shifts"]]
            w["periods"] += [x for x in dict.fromkeys(x[:3] for x in periods) if x not in w["periods"]]
            for e in exprs:
                for a in aggs_in(e):
                    if a.func == "SUM" and not isinstance(a.arg, Star):
                        w["summed"] |= {c.column for c in walk(a.arg) if isinstance(c, Col) and c.table == fact}
            w["plans"].append((p, mnames, bool(periods)))
        for p in self.plans:                     # sums a visual takes of a fact column (implicit measures)
            for ln in p.get("lineage") or []:
                if ln.get("kind") == "Implicit measure" and str(ln.get("field", "")).lower().startswith("sum(") \
                        and ln.get("column") and ln["column"][0] in want:
                    want[ln["column"][0]]["summed"].add(ln["column"][1])
        max_rows = self.home_engine.settings.period_mv_max_rows if self.home_engine else \
            int(lib().param("prior_period_mv", "max_rows_default"))
        for fact, w in want.items():
            fact_rows = (self.table_rows.get(fact) or {}).get("rows")
            factor = 1 + len(w["shifts"]) + sum(period_copies(*x) for x in w["periods"])
            if w["periods"] and fact_rows and fact_rows * factor > max_rows:
                for p, mnames, needs in w["plans"]:   # too big: those insights become result sets
                    if needs:
                        self.period_too_big[p["id"]] = {"fact": fact, "rows": int(fact_rows * factor),
                                                        "date": w["date"]}
                w["periods"] = []
                w["plans"] = [x for x in w["plans"] if not x[2]]
                factor = 1 + len(w["shifts"])
            w["factor"], w["fact_rows"] = factor, fact_rows
        for fact, w in want.items():
            if not w["plans"]:
                continue
            # the copies must add nothing to a current sum: zero every column a SUM of the fact reads
            for m in self.measures:
                tr = m.get("translation")
                if tr is None or tr.ir is None:
                    continue
                for a in aggs_in(tr.ir, into_scalar=True):
                    if a.table == fact and a.func == "SUM" and not isinstance(a.arg, Star):
                        w["summed"] |= {c.column for c in walk(a.arg) if isinstance(c, Col) and c.table == fact}
            src_name = self.names.objects.get(fact)
            mv_src = next((m for m in self.mvs if m["pbi_table"] == fact and m["name"] == src_name), None)
            pbi_cols = list(mv_src["columns"]) if mv_src and mv_src.get("columns") else \
                [c for (t, c) in self.cols if t == fact and ((t, c) in self.used or self.is_calc(t, c))]
            at = {c: i for i, (t, c) in enumerate(self.cols) if t == fact}       # model order, never set order
            pbi_cols += [c for c in sorted(w["summed"] | {w["date"]}, key=lambda c: (at.get(c, len(at)), c))
                         if c not in pbi_cols]
            pbi_cols += [c for (t, c) in self.names.colmap if t == fact and c in self.names.mv_only.get(fact, set())
                         and c not in pbi_cols]
            col = lambda c, f=fact: self.names.column(f, c)  # noqa: E731
            name = T("prior_period_mv", "name", fact=ident(fact))
            source = self.names.object(fact)
            shifts = sorted(w["shifts"], key=lambda x: x[0] * PM_MONTHS[x[1]])
            periods = sorted(w["periods"], key=lambda x: (-PM_MONTHS[x[0]], x[1], x[2]))
            summed = [col(c) for c in pbi_cols if c in w["summed"]]
            sql = pm_sql(source, [col(c) for c in pbi_cols], col(w["date"]), summed, shifts,
                         date_type=self.ctype(fact, w["date"]), periods=periods)
            sfx = ", ".join([pm_suffix(*x) for x in shifts] + [period_suffix(*x) for x in periods])
            notes = [T("prior_period_mv", "note_rows", fact=fact, suffix=pm_suffix(*shifts[0]), date=w["date"])] \
                if shifts else []
            notes += [T("prior_period_mv", "note_period", suffix=period_suffix(*x), fact=fact, part=x[0].lower(),
                        lag=T("prior_period_mv", "note_period_lag") if x[1] else "",
                        move=T("prior_period_mv", "note_period_move", months=x[2]) if x[2] else "") for x in periods]
            notes += [T("prior_period_mv", "note_counts"), T("prior_period_mv", "note_end")]
            estimate = int(w["fact_rows"] * w["factor"]) if w["fact_rows"] else None
            if periods:
                notes.append(T("prior_period_mv", "note_estimate", rows=f"{estimate:,}", fact_rows=f"{w['fact_rows']:,}",
                               fact=fact, factor=f"{w['factor']:.2f}") if estimate is not None else
                             T("prior_period_mv", "note_estimate_unknown", fact=fact, factor=f"{w['factor']:.2f}"))
            mv = {"name": name, "pbi_table": fact,
                  "kind": T("prior_period_mv", "kind_period" if periods else "kind"),
                  "grain": T("prior_period_mv", "grain_period", fact=fact, periods=", ".join(
                      period_suffix(*x) for x in periods)) if periods else T("prior_period_mv", "grain", fact=fact),
                  "language": "Spark SQL", "sql": sql, "reads": [source], "columns": pbi_cols + ["Row_Type"],
                  "key": "", "serves": [], "rule": T("prior_period_mv", "rule_period" if periods else "rule"),
                  "reason": T("prior_period_mv", "reason_period" if periods else "reason", suffixes=sfx, fact=fact,
                              date=w["date"]),
                  "notes": notes, "reviews": [], "decision": "", "status": PROPOSED,
                  "pm": {"fact": fact, "shifts": shifts, "periods": periods, "summed": summed, "date": col(w["date"]),
                         "columns": [col(c) for c in pbi_cols]}}
            if periods:
                mv["estimated_rows"] = estimate
            # the PM MV is the fact's Incorta object from here on: insights, joins, business views read it
            self.names.raw.setdefault(fact, src_name or ident(fact))
            self.names.objects[fact] = name
            self.names.colmap[(fact, "Row_Type")] = "Row_Type"
            self.names.mv_only.setdefault(fact, set()).add("Row_Type")
            self.pm[fact] = mv
            self.pm_source[fact] = source
            for p, mnames, _needs in w["plans"]:
                out = {}
                for mn in mnames:
                    tr = (self.mindex.get(mn) or {}).get("translation")
                    if tr is None or tr.ir is None:
                        continue
                    f = PriorPeriodFormula(fact, shifts, w["summed"], periods=periods, namer=self.names.full,
                                           key_of=self.key_of, typer=self.ctype)
                    try:
                        out[mn] = f.r(current_rows(tr.ir, self.pm))
                    except _Unsupported:
                        continue
                done = {mn: x for mn, x in out.items() if mn in self.mindex and any(
                    isinstance(n, TimeShift) for n in walk(self.mindex[mn]["translation"].ir))}
                if done:
                    self.pm_insights[p["id"]] = name
                    self.pm_formulas[p["id"]] = out
            if not self.pm_formulas or not any(v == name for v in self.pm_insights.values()):
                self.names.objects[fact] = src_name or ident(fact)       # nothing needs it: undo
                del self.pm[fact], self.pm_source[fact]
                continue
            mv["serves"] = list(mv_src["serves"]) if mv_src else self._insights_using(fact)
            if mv_src:
                mv_src["serves"] = []
                mv_src["notes"].append(T("prior_period_mv", "source_note", mv=name))
            self.mvs.append(mv)
            row = self.table_rows.get(fact)
            if row is not None:
                row["mv"] = name
                row["notes"].append(T("prior_period_mv", "table_note", mv=name, fact=fact,
                                      source=T("prior_period_mv", "table_note_source", source=src_name)
                                      if mv_src else ""))
            for j in self.joins:
                if j["child_table"] == fact and j["status"] != NOT_NEEDED:
                    j["notes"].append(T("prior_period_mv", "join_note", mv=name))

    def check_pm(self, plan: dict) -> list[dict]:
        """Run each prior-period MV in DuckDB on the fact's rows saved in the .pbix: sum(<col>_PM) per month must be
        the previous month's sum(<col>), and the current rows must keep the fact's totals."""
        import duckdb

        from ..analyze.profile import load_frames
        out = []
        for mv in [m for m in plan["mvs"] if m.get("pm")]:
            pm = mv["pm"]
            fact = pm["fact"]
            frames, _ = load_frames(self.model, {fact})
            df = frames.get(fact)
            if df is None:
                out.append({"mv": mv["name"], "status": "No data", "detail": f"no rows saved for {fact}"})
                continue
            df = df.rename(columns={c: self.names.column(fact, c) for c in df.columns})
            missing = [c for c in pm["columns"] if c not in df.columns]
            con = duckdb.connect()
            try:
                for c in missing:                      # MV-only columns the saved rows lack: not summed, any value
                    df[c] = None
                con.register("_f", df)
                sql = pm_sql("_f", pm["columns"], pm["date"], pm["summed"], pm["shifts"], dialect="duckdb",
                             periods=[tuple(x) for x in pm.get("periods") or []])
                con.execute(f"CREATE TABLE _pm AS {sql}")
                bad, detail = 0, []
                for n, part in pm["shifts"]:
                    s, months = pm_suffix(n, part), n * PM_MONTHS[part]
                    for c in pm["summed"]:
                        q = (f"SELECT count(*) FROM (SELECT date_trunc('month', {pm['date']}) m, sum({c}_{s}) v FROM "
                             f"_pm GROUP BY 1 HAVING sum({c}_{s}) <> 0) a FULL JOIN (SELECT date_trunc('month', "
                             f"{pm['date']}) + INTERVAL ({months}) MONTH m, sum({c}) v FROM _f GROUP BY 1 HAVING "
                             f"sum({c}) <> 0) b ON a.m = b.m WHERE a.m IS NULL OR b.m IS NULL OR abs(a.v - b.v) > "
                             f"1e-6 * greatest(1, abs(b.v))")
                        k = con.execute(q).fetchone()[0]
                        bad += k
                        if k:
                            detail.append(f"{c}_{s}: {k} month(s) differ")
                for part, lag, move in [tuple(x) for x in pm.get("periods") or []]:
                    s_ = period_suffix(part, lag, move)
                    d_ = f"CAST(date_trunc('month', CAST({pm['date']} AS DATE)) AS DATE)"
                    for c in pm["summed"]:
                        k = con.execute(period_check_sql(c, s_, d_, part, lag, move)).fetchone()[0]
                        bad += k
                        if k:
                            detail.append(f"{c}_{s_}: {k} month(s) differ from the running sum")
                for c in pm["summed"]:
                    a, b = con.execute(f"SELECT (SELECT sum({c}) FROM _pm WHERE Row_Type = 'current'), "
                                       f"(SELECT coalesce(sum({c}), 0) FROM _pm WHERE Row_Type = 'prior_copy')"
                                       ).fetchone()
                    t = con.execute(f"SELECT sum({c}) FROM _f").fetchone()[0]
                    if abs((a or 0) - (t or 0)) > 1e-6 * max(1.0, abs(t or 0)) or b:
                        bad += 1
                        detail.append(f"{c}: the current rows do not keep the total")
                rows = con.execute("SELECT count(*) FROM _pm").fetchone()[0]
                out.append({"mv": mv["name"], "status": "Match" if not bad else "Differs", "rows": rows,
                            "detail": "; ".join(detail) or f"sum(<col>_{pm_suffix(*pm['shifts'][0])}) per month = the "
                            f"previous month's sum(<col>) for {', '.join(pm['summed'])}"})
            except Exception as ex:  # noqa: BLE001
                out.append({"mv": mv["name"], "status": "SQL error", "detail": str(ex).splitlines()[0][:300]})
            finally:
                con.close()
            mv["check"] = out[-1]["status"]
            mv["check_detail"] = out[-1]["detail"]
            mv["notes"].append(f"check on the rows saved in the .pbix: {out[-1]['status']} ({out[-1]['detail']})")
        return out

    def _topn_rows(self, rows: list[dict]):
        """A TOPN measure of a known shape (a Top N sum or share, HomeEngine.topn_shape) is built as an insight over a
        result set grouped by the TOPN column with a rank: Proposed, the result set is written per insight."""
        for r in rows:
            if r["home"] != "result_set" or r["rule"] != "topn":
                continue
            shape = self.home_engine.topn_shape(r["measure"])
            if not shape:
                continue
            other = [n for n in r["notes"] if "TOPN" not in n and n != T("needs_design", "no_translation")]
            if is_open(r["status"]) and other:
                continue                          # something else needs a decision too
            t, c = shape["column"]
            r["topn"] = shape
            r["status"] = PROPOSED
            r["placement"] = T("topn", "placement")
            r["formula"] = r["formula_expanded"] = T("topn", "formula")
            r["notes"] = other + [T("topn", "note", n=shape["n"], table=t, column=c, order_by=shape["order_by"],
                                    share=T("topn", "note_share", share_of=shape["share_of"])
                                    if shape["share_of"] else "")]

    def _visual(self, vid: str) -> dict:
        return next((v for t in self.tab_closure.get("tabs", []) for v in t.get("visuals", []) if v["id"] == vid), {})

    def _topn_set(self, p: dict, mnames: list[str]) -> dict | None:
        """The result set of an insight that shows a Top N measure: grouped by the columns the total keeps, the TOPN
        column and the filtered columns the total ignores; the measure, its total <m>_All = sum(<m>, groupBy(...))
        and Rank = rank(groupBy(<kept>), orderBy(<order measure>)); the insight sums the rows with Rank <= N."""
        rows = [r for r in self.measure_rows if r["measure"] in mnames and r.get("topn")]
        if not rows:
            return None
        r = rows[0]
        shape, mn = r["topn"], r["measure"]
        rs = T("ignore_filter", "result_set_name", insight=ident(p["id"]))
        v = self._visual(p["id"])
        ign = (v.get("ignore") or {}).get(mn) or {}
        removed = [tuple(x) for x in ign.get("removed", [])]
        dims = [(d["table"], d["column"]) for d in p.get("dims") or []]
        kept = dims
        if shape["removal"]:
            graph = self.translator.graph or RelGraph(self.model.get("relationships", []))
            rm = shape["removal"]
            removes = graph.removal(rm["tables"], [Col(*c) for c in rm["columns"]], [Col(*c) for c in rm["keep"]])
            kept = [d for d in dims if not removes(*d)]
        kept_full = [self.names.full(a, b) for a, b in kept]

        def mformula(name):
            row = next((x for x in self.measure_rows if x["measure"] == name), None) or {}
            return row.get("formula") or f"[{name}]"
        columns = [{"column": ident(shape["measure"]), "formula": mformula(shape["measure"]),
                    "measure": shape["measure"]}]
        if shape["share_of"]:
            tr = (self.mindex.get(shape["share_of"]) or {}).get("translation")
            text = self.formula(Total(expr=tr.ir), level_dims=kept_full)[0] if tr is not None and tr.ir is not None                 else None
            columns.append({"column": T("topn", "total_column", measure=ident(shape["share_of"])),
                            "formula": text or T("filter_removal", "write_it"),
                            "measure": shape["share_of"], "group_by": kept_full})
        order = self.formula((self.mindex.get(shape["order_by"]) or {}).get("translation").ir)[0]             if (self.mindex.get(shape["order_by"]) or {}).get("translation") is not None else None
        columns.append({"column": T("topn", "rank_column"), "measure": shape["order_by"],
                        "formula": T("topn", "rank_formula", group=", ".join(kept_full),
                                     order=order or "[" + shape["order_by"] + "]",
                                     ascending="false" if shape["desc"] else "true")})
        top = T("topn", "top_formula", rs=rs, n=shape["n"], measure=ident(shape["measure"]))
        formula = (T("topn", "share_formula", rs=rs, share=ident(shape["share_of"]), top=top)
                   if shape["share_of"] else top)
        col = shape["column"]
        cols = ", ".join(f"{a}[{b}]" for a, b in removed)
        checks = []
        if removed:
            column = f"{col[0]}[{col[1]}]"
            checks.append(T("topn", "rank_before_filter", columns=cols, column=column, n=shape["n"]))
            checks.append(T("topn", "one_row", column=column, columns=cols))
            checks.append(T("topn", "total_unchanged", columns=cols))
        return {"kind": "topn", "rs": rs, "measures": [mn], "origins": [mn], "removed": removed,
                "result_set_group": list(dict.fromkeys(kept + [tuple(col)] + removed)), "insight_group": dims,
                "columns": columns, "formulas": {mn: formula}, "n": shape["n"], "column": col,
                "filters_nowhere": False, "checks": checks}

    def _rank_lead(self, p: dict, mnames: list[str]) -> list[tuple]:
        """The insight's columns a rank partitions by (rank(groupBy(<cols>)): the columns its ALL does not remove)."""
        dims = [(d["table"], d["column"]) for d in p.get("dims") or []]
        graph = self.translator.graph or RelGraph(self.model.get("relationships", []))
        lead = []
        for mn in mnames:
            tr = (self.mindex.get(mn) or {}).get("translation")
            if tr is None or tr.ir is None:
                continue
            for n in walk(tr.ir):
                if isinstance(n, Rank):
                    removes = graph.removal([x for x in n.over if isinstance(x, str)],
                                            [x for x in n.over if isinstance(x, Col)])
                    lead += [d for d in dims if not removes(*d) and d not in lead]
        return lead

    def _rank_order(self, p: dict, mnames: list[str]) -> tuple[list[dict], str]:
        """groupBy() in rank needs leading columns: the columns a rank partitions by come first in the insight."""
        dims = list(p.get("dims") or [])
        lead = self._rank_lead(p, mnames)
        if not lead:
            return dims, ""
        new = [d for d in dims if (d["table"], d["column"]) in lead] + \
            [d for d in dims if (d["table"], d["column"]) not in lead]
        if [(d["table"], d["column"]) for d in new] == [(d["table"], d["column"]) for d in dims]:
            return dims, ""
        return new, T("rank", "order_note", columns=", ".join(f"{t}[{c}]" for t, c in lead))

    @property
    def _ignore_specs(self) -> dict:
        return {v["id"]: v["ignore_filter"] for t in self.tab_closure.get("tabs", []) for v in t.get("visuals", [])
                if v.get("ignore_filter")}

    def _result_set(self, p: dict, spec: dict | None) -> dict | None:
        """The result set of an insight whose measures ignore a dashboard filter (tabs ignore_filter spec): its
        columns (the base measures and their level-based totals <leaf>_All = sum(<leaf>, groupBy(<kept>))) and the
        formula of each moved measure in the insight on it."""
        if not spec:
            return None
        rs = T("ignore_filter", "result_set_name", insight=ident(p["id"]))
        leaves = self._leaf_aggs()
        shown = list(dict.fromkeys([x["name"] if isinstance(x, dict) else x for x in p.get("measures") or []]
                                   + spec["measures"]))
        dims = p.get("dims") or []
        graph = self.translator.graph or RelGraph(self.model.get("relationships", []))

        def rank_dims(n):                    # the insight's other grouping columns, as result set columns
            removes = graph.removal([x for x in n.over if isinstance(x, str)], [x for x in n.over if isinstance(x, Col)])
            return [f"{rs}.{ident(d['column'])}" for d in dims if not removes(d["table"], d["column"])]
        out, read = {}, []
        for mn in shown:
            tr = (self.mindex.get(mn) or {}).get("translation")
            own = next((f"{ident(t['leaf'])}_All" for t in spec["totals"] if t["own"] and t["leaf"] == mn), "")
            f = ResultSetFormula(rs, leaves, own, rank_dims=rank_dims)
            try:
                text = f.r(tr.ir) if tr is not None and tr.ir is not None else None
            except _Unsupported:
                text = None
            read += [x for x in f.read if x not in read]
            out[mn] = text or T("ignore_filter", "write_over", rs=rs)
        columns = []
        for name in read + [b.split(" (")[0] for b in spec["base_measures"] if b.split(" (")[0] not in read]:
            row = next((r for r in self.measure_rows if r["measure"] == name), None)
            columns.append({"column": ident(name), "formula": (row or {}).get("formula") or "", "measure": name})
        for t in spec["totals"]:
            tr = (self.mindex.get(t["leaf"]) or {}).get("translation")
            kept = [self.names.full(a, b) for a, b in t["group_by"]]
            text = None
            if tr is not None and tr.ir is not None:
                ir = tr.ir
                if t["own"]:                      # CALCULATE(SUM(...), ALL(...)) itself: its Total's inner expression
                    ir = next((n.expr for n in walk(tr.ir) if isinstance(n, Total)), tr.ir)
                text, _ = self.formula(Total(expr=ir), level_dims=kept)
            columns.append({"column": T("topn", "total_column", measure=ident(t["leaf"])),
                            "formula": text or T("filter_removal", "write_it"),
                            "measure": t["leaf"], "group_by": kept})
        lead = self._rank_lead(p, shown)
        group = [tuple(g) for g in spec["insight_group"]]
        group = [g for g in group if g in lead] + [g for g in group if g not in lead]
        return dict(spec, rs=rs, columns=columns, formulas=out, insight_group=group)

    def _is_fact(self, table: str) -> bool:
        """On the many side of a relationship (auto-date ones aside), and not a date table."""
        if self._is_date_table(table):
            return False
        return any(r.get("from_table") == table and r.get("from_cardinality") == "many" and not r.get("auto_date")
                   for r in self.model.get("relationships", []))

    def _is_date_table(self, table: str) -> bool:
        """A date table is a dimension, even when a measure counts its rows: marked as date table (a key on a date
        column), or a calendar: one row per date (CALENDAR / CALENDARAUTO, or a date column on the one side of a
        relationship) whose own many -> one relationships only lead to lookup tables (DateTable -> Axis_Template)."""
        cache = self.__dict__.setdefault("_date_tables", {})
        if table in cache:
            return cache[table]
        L = lib()
        dcols = [c for (t, c) in self.cols if t == table and self.ctype(t, c) in L.param("date_table", "date_types")]
        rels = [r for r in self.model.get("relationships", []) if not r.get("auto_date") and r.get("active", True)]
        tb = next((x for x in self.model.get("tables", []) if x.get("name") == table), None) or {}
        dax = str(tb.get("calc_dax") or "")
        marked = any((self.cols.get((table, c)) or {}).get("is_key") for c in dcols)
        cal = "|".join(map(re.escape, L.param("date_table", "calendar_functions")))
        not_cal = "|".join(map(re.escape, L.param("date_table", "not_calendar_functions")))
        calendar = bool(re.search(rf"\b({cal})\s*\(", dax, re.I)) and not re.search(rf"\b({not_cal})\s*\(", dax, re.I)
        one_date = any((r.get("to_table") == table and r.get("to_cardinality") == "one" and r.get("to_column") in dcols)
                       or (r.get("from_table") == table and r.get("from_cardinality") == "one"
                           and r.get("from_column") in dcols) for r in rels)
        ups = {r.get("to_table") for r in rels if r.get("from_table") == table and r.get("from_cardinality") == "many"}
        lookups_only = all(not any(r.get("from_table") == u and r.get("from_cardinality") == "many" for r in rels)
                           for u in ups)
        cache[table] = bool(dcols) and (marked or ((calendar or one_date) and lookups_only))
        return cache[table]

    def _choose_base(self, p: dict, fact_objs: list, objects) -> str:
        """The insight's base among its fact objects: the ones that reach every other object of the insight through
        the joins, then the ones its measures aggregate. Still a tie: a multi-fact insight ('' here, p['_multi_facts']
        set; _stitch gives it a Base Field per measure or the tab MV), never name order."""
        cands = list(dict.fromkeys(fact_objs))
        if len(cands) > 1:
            cands = [o for o in cands if set(objects) <= self._reach(o)] or cands
        if len(cands) > 1:
            agg = {self.names.object(t) for t in self._visual_agg(p["id"]) if t in self.tables}
            cands = [o for o in cands if o in agg] or cands
        if len(cands) == 1:
            return cands[0]
        p["_multi_facts"] = sorted(cands)
        return ""

    def insight_formula(self, ir, plan) -> str | None:
        """A measure's Incorta formula in one insight: level-based totals (groupBy) and ranks (rank(groupBy(...)))
        keep the insight's grouping columns that the removal does not clear."""
        text, _ = self.formula(
            ir, level_dims=lambda n: self._dims_except(plan, n.tables, n.columns, n.keep),
            rank_dims=lambda n: self._dims_except(plan, [x for x in n.over if isinstance(x, str)],
                                                  [x for x in n.over if isinstance(x, Col)]), plan=plan)
        return text

    def _dims_except(self, plan, tables, columns, keep=()) -> list[str]:
        """The insight's grouping columns a removal keeps: a table argument clears its DAX expanded table (the table
        and every table it looks up), the same rule the SQL window uses (RelGraph.removal); RANKX(ALL(...)) too."""
        graph = self.translator.graph or RelGraph(self.model.get("relationships", []))
        removes = graph.removal(tables, columns, keep)
        out = []
        for d in plan.get("dims") or []:
            if removes(d["table"], d["column"]):
                continue
            out.append(self.names.full(d["table"], d["column"]))
        return out

    def _bv_col(self, table: str, col: str) -> str:
        return f"{self.names.bs}.{ident(table)}.{ident(col)}"

    def _measure_ref(self, mn: str) -> str:
        r = next((x for x in self.measure_rows if x["measure"] == mn), None)
        if r and r.get("placement", "").startswith("Business view"):
            return f"{self.names.bs}.{r['view']}.{r['incorta_name']}"
        if r and r.get("placement") == T("additive_parts", "placement"):
            return T("additive_parts", "measure_ref", measure=mn)
        if r and (r.get("ignore_on") or r.get("topn")) and not is_open(r["status"]):
            return T("ignore_filter", "measure_ref", measure=mn)
        return f"{mn} (insight formula)" if r and not is_open(r["status"]) else f"{mn} (decision needed)"

    # ---- step 2: business schema ---------------------------------------------------------------------------
    def _business_schema(self) -> list[dict]:
        rows = []
        for name, t in self.table_rows.items():
            if not t["include"]:
                continue
            view = ident(name)
            direct = {c for (tt, c), why in self.used.items() if tt == name and any(
                not (w.startswith(("join", "sort of")) or "[" in w) for w in why)}
            if not direct:
                continue
            for (tt, c), col in self.cols.items():
                if tt != name or (tt, c) not in self.used:
                    continue
                is_key = c in t["key_cols"] or any(c in j["child_pbi"] for j in self.joins if j["child_table"] == name)
                if c not in direct and not is_key:
                    continue
                hidden = bool(col.get("hidden")) or (is_key and c not in direct)
                rows.append({"business_schema": self.names.bs, "view": view, "column": ident(c), "label": c,
                             "kind": "Column", "source": self.names.full(name, c), "formula": "",
                             "hidden": "Yes" if hidden else "No", "sort_by": ident(col["sort_by"]) if col.get("sort_by") else "",
                             "status": PROPOSED})
        for m in self.measure_rows:
            if is_open(m["status"]) or not m.get("placement", "").startswith("Business view"):
                continue
            rows.append({"business_schema": self.names.bs, "view": m["view"], "column": m["incorta_name"],
                         "label": m["measure"], "kind": "Formula (measure)", "source": f"DAX measure {m['measure']}",
                         "formula": m["formula"], "hidden": "No", "sort_by": "", "status": m["status"]})
        return rows

    # ---- decisions and manual checks --------------------------------------------------------------------------
    def _model_decisions(self):
        from ..targets.incorta.adapter import incorta_advice     # the plan is built before data["incorta"] exists
        advice = incorta_advice(self.data)["decisions"]
        for d in self.data.get("decisions") or []:
            did, text, options, rec = (list(d) + ["", "", "", ""])[:4]
            if str(text).startswith(("First target tool", "Where the logic lives")):
                continue                    # answered by the spec: Incorta, logic placed layer by layer
            self.decision("Workbook finding", text, advice.get(text, options), rec, f"from the migration workbook ({did})",
                          source="Workbook", rule="workbook_finding", about=[did])
        composite = [j for j in self.joins if j.get("composite_from")]
        if composite:
            self.decision("Concatenated keys",
                          "Join on the underlying columns instead of building the concatenated key columns",
                          "(a) composite joins on the source columns; (b) build the key columns (formula column on the "
                          "child, dataset SQL / MV on the parent) and join on them",
                          "(a)", "; ".join(f"{j['child_table']}[{j['composite_from'][0]}] → {j['parent_table']}"
                                           f"[{j['composite_from'][1]}]" for j in composite)
                          + ": same result without new key columns. Rows with a blank part do not match in Incorta "
                            "(Power BI matched blank to blank).", rule="concatenated_keys")
        for name, row in self.table_rows.items():
            if row.get("reason", "").startswith("measure table"):
                continue
            if not row["include"] and self.tables[name].get("calculated"):
                self.decision(f"{name} (calculated table)", f"Do not build {name}",
                              "(a) leave it out; (b) build it as an MV or a presentation variable",
                              "(a)", row.get("reason", ""), rule="calc_table_mv", about=[name])
        inactive = [j for j in self.joins if j["status"] == NOT_NEEDED and "inactive" in " ".join(j["notes"])]
        if inactive:
            names = ", ".join(f"{j['child_table']}[{j['child_pbi'][0]}]" for j in inactive)
            self.decision("Inactive relationships", f"No aliases for the {len(inactive)} inactive relationship(s): "
                          f"{names}", "(a) leave them out; (b) an alias of the parent per relationship, with its own join",
                          "(a)", "no measure activates them with USERELATIONSHIP", rule="inactive_relationships")
        for m in self.measure_rows:
            if is_open(m["status"]):
                m["decision"] = self.decision(
                    T("needs_design", "decision_topic", measure=m["measure"]),
                    T("needs_design", "decision", measure=m["measure"]),
                    _design_options(m), "(a)" if "TOPN" in m["dax"].upper() else "",
                    "; ".join(m["notes"]) or T("needs_design", "decision_reason"), source="Rule",
                    rule="needs_design", about=[m["measure"]])
        ign = [m for m in self.measure_rows if m.get("ignore_on")]
        if ign:                       # a removal that clears a slicer / filter of its tab (level_based otherwise)
            cols = list(dict.fromkeys(c for m in ign for c in m["ignored_filters"]))
            ids = list(dict.fromkeys(v for m in ign for v in m["ignore_on"]))
            own = [m["measure"] for m in ign if m["rule"] == "ignore_filter"]
            users = [m["measure"] for m in ign if m["rule"] != "ignore_filter"]
            col_text = ", ".join(cols)
            self.check(
                T("ignore_filter", "manual_object", measures=", ".join(m["measure"] for m in ign),
                  insights=", ".join(ids)),
                T("ignore_filter", "manual_issue", columns=col_text),
                T("ignore_filter", "manual_impact"),
                T("ignore_filter", "manual_action", columns=col_text,
                  own=", ".join(own) or T("ignore_filter", "manual_own_default"),
                  users=T("ignore_filter", "manual_users", users=", ".join(users)) if users else ""),
                T("ignore_filter", "manual_risk"), rule="ignore_filter", insights=ids,
                measures=[m["measure"] for m in ign])
        if self._kpi_ts:
            pm = ", ".join(m["name"] for m in self.pm.values())
            self.check(T("time_shift", "kpi_object", insights=", ".join(self._kpi_ts)), T("time_shift", "kpi_issue"),
                       T("time_shift", "kpi_impact"),
                       T("time_shift", "kpi_action", covered=T("time_shift", "kpi_covered", mvs=pm) if pm else ""),
                       T("time_shift", "kpi_risk"), rule="time_shift", insights=self._kpi_ts)
        for f in self.formula_cols:
            for n in f["notes"]:
                if n.startswith(MANUAL):
                    self.check(f"{f['table']}[{f['column']}]", n.replace(MANUAL, "").strip(), "formula may not "
                               "validate", "check it in the Formula Builder", rule="formula_column")
        for mv in self.mvs:
            for r in mv.get("reviews") or []:
                self.check(f"MV {mv['name']}", r, "SQL may not match Power BI", "review the marked lines",
                           rule="mv_review")
        files = [n for n, t in self.table_rows.items() if t["include"] and t.get("file")]
        if files:
            typed = [n for n in files if any(x.startswith("Changed Type types:") for x in self.table_rows[n]["notes"])]
            self.check("Data files", "column names: the plan uses Incorta-safe names (spaces become _). Incorta may "
                       "keep the CSV header names" + (
                           "; column types: Incorta reads the files' columns as it infers them, Power BI sets them in "
                           f"Changed Type steps ({', '.join(typed)})" if typed else ""),
                       "formulas and MV SQL fail if the names differ" + (
                           "; sums, comparisons and joins differ if a number or date stays text" if typed else ""),
                       "after uploading the files, compare the column names with the Source Map and adjust" + (
                           "; after uploading the files, set the column types on the Incorta table as listed in the "
                           "Source Map notes (Decimal number -> Double, Whole number -> Long, Date -> Date)"
                           if typed else ""), "Medium" if typed else "Low", rule="data_files")
        for name, row in self.table_rows.items():
            if row["include"] and row["load_filter"]:
                self.check(f"{name} load filter", "Power Query keeps rows where the filter is true; Incorta's load "
                           "filter must do the same", "row counts differ", f"check the {name} row count after load "
                           f"({row.get('rows') or '?'} rows in Power BI)", "Low", rule="load_filter")
            if any("duplicate" in n for n in row["notes"]):
                self.check(f"{name} key", "Power Query keeps the first duplicate row; an Incorta key keeps one row per "
                           "key (check which)", "attribute values of duplicate keys may differ",
                           "compare row counts and a few duplicate keys after load", "Low", rule="duplicate_key")
        dc = [m["measure"] for m in self.measure_rows if any(MANUAL in n and "distinct" in n for n in m["notes"])]
        if dc:
            self.check(T("distinct_count", "distinct_null_object", measures=", ".join(dc)),
                       T("distinct_count", "distinct_null_check"), T("distinct_count", "distinct_null_impact"),
                       T("distinct_count", "distinct_null_action"), T("distinct_count", "distinct_null_risk"),
                       rule="distinct_count", measures=dc)

    # ---- result ------------------------------------------------------------------------------------------------
    def _lineage(self) -> list[dict]:
        """One row per Power Query query in the build: its physical table, MV, inputs and readers."""
        out = []
        used = {t for t, _ in self.used}
        for q in self.pq.order():
            row = self.table_rows.get(q)
            if not row or not row["include"]:
                continue
            r = self.pq.results[q]
            if not row.get("pq"):                  # a plain table (light query) that a Power Query MV reads
                if not any(q in self.pq.refs.get(x, []) for x in self.pq.results):
                    continue
                out.append({
                    "query": q, "role": "report table" if q in used else "upstream", "depth": 0,
                    "physical": self.names.objects.get(q, self.pq.raw[q]), "mv": "",
                    "object": self.names.objects.get(q, self.pq.raw[q]),
                    "source": row["source_type"] + (f": {row['file']}" if row["file"] else ""), "reads": [],
                    "reads_queries": [], "feeds": [d for d in self.pq.downstream(q)
                                                   if (self.table_rows.get(d) or {}).get("include")],
                    "steps": r.steps, "translation": "Plain table (types, names and filters only)", "untranslated": [],
                    "notes": [], "file_steps": list(r.file_steps), "rows": row.get("rows"), "check": "",
                    "check_detail": ""})
                continue
            out.append({
                "query": q, "role": "report table" if q in used else "upstream", "depth": self.pq.depth(q),
                "physical": row.get("physical", ""), "mv": row.get("pq_mv", ""),
                "object": self.pq.object_name(q), "source": row["source_type"] + (f": {row['file']}" if row["file"] else ""),
                "reads": [self.pq.object_name(x) for x in r.refs], "reads_queries": list(r.refs),
                "feeds": [d for d in self.pq.downstream(q) if (self.table_rows.get(d) or {}).get("include")],
                "steps": r.steps, "translation": "Not translated" if r.unsupported else (
                    "No MV (loads as-is)" if r.passthrough else "Translated"),
                "untranslated": [f"{a}: {b}" for a, b in r.unsupported], "notes": list(r.notes),
                "file_steps": list(r.file_steps), "rows": row.get("rows"), "check": "", "check_detail": ""})
        return out

    def check_power_query(self, plan: dict) -> list[dict]:
        """Run every Power Query MV on the rows Power BI saved (DuckDB) and record Match / Differs per layer."""
        try:
            import duckdb  # noqa: F401
        except ImportError:
            plan["pq_checks_note"] = "not run: pip install duckdb to check every MV against the rows saved in the .pbix"
            return []
        from ..analyze.profile import load_frames
        from .verify import check_graph

        wanted = {x["query"] for x in plan.get("pq_lineage") or [] if x["mv"]}
        inputs = wanted | {r for q in wanted for r in self.pq.refs.get(q, [])}
        raw, _ = load_frames(self.model, inputs & set(self.tables))
        frames = {}
        for q, df in raw.items():
            if df is None:
                continue
            ren = {mc: sc for sc, mc, _ in self.pq.outputs.get(q, [])}
            frames[q] = df.rename(columns=ren)
        rows = check_graph(self.pq, frames, only=wanted)
        by = {r["query"]: r for r in rows}
        for x in plan["pq_lineage"]:
            c = by.get(x["query"])
            if c:
                x["check"] = c["status"]
                x["check_detail"] = c.get("detail", "")
                x["check_rows"] = f"{c['rows']:,} / {c['pbi_rows']:,}" if c.get("rows") is not None else ""
        for m in plan["mvs"]:
            c = by.get(m.get("m_query") or "")
            if c and m["kind"] == "Power Query MV":
                m["check"] = c["status"]
                m["check_detail"] = c.get("detail", "")
        plan["pq_checks"] = rows
        try:
            plan["pm_checks"] = self.check_pm(plan)
        except Exception as ex:  # noqa: BLE001 - a bonus check
            log.exception("prior-period checks failed")
            plan["pm_checks_note"] = f"not run: {type(ex).__name__}: {ex}"
        try:
            plan["flag_checks"] = self.check_flags(plan)
        except Exception as ex:  # noqa: BLE001 - a bonus check
            log.exception("flag checks failed")
            plan["flag_checks_note"] = f"not run: {type(ex).__name__}: {ex}"
        try:
            plan["calendar_checks"] = self.check_calendar(plan)
        except Exception as ex:  # noqa: BLE001 - a bonus check
            log.exception("calendar checks failed")
            plan["calendar_checks_note"] = f"not run: {type(ex).__name__}: {ex}"
        try:
            plan["stack_checks"] = self.check_stacks(plan)
        except Exception as ex:  # noqa: BLE001 - a bonus check
            log.exception("stack checks failed")
            plan["stack_checks_note"] = f"not run: {type(ex).__name__}: {ex}"
        return rows

    def check_calendar(self, plan: dict) -> list[dict]:
        """Run the calendar columns of each MV in DuckDB over the date table's rows saved in the .pbix and compare each
        with the DAX count per period: the date rows of the same year / quarter / month (through the row's date for a
        to-date count) where the attributes hold, counted (or summed) by GROUP BY / a subquery."""
        import duckdb

        from ..analyze.profile import load_frames
        out = []
        for m in [m for m in plan["mvs"] if m.get("calendar_cases")]:
            table = m["pbi_table"]
            cs = [c for c in self.calendar_cols if c["mv"] == m["name"]]
            frames, _ = load_frames(self.model, {table})
            row = {"mv": m["name"], "columns": ", ".join(m["calendar"])}
            if frames.get(table) is None:
                out.append(dict(row, status="No data", detail="no rows saved in the .pbix for the date table"))
                continue
            con = duckdb.connect()
            try:
                df = frames[table].rename(columns={c: self.names.column(table, c) for c in frames[table].columns})
                con.register("_df", df)
                con.execute("CREATE TABLE _y AS SELECT * FROM _df")
                con.unregister("_df")
                wrapped = flag_sql("SELECT * FROM _y", m["calendar_cases"])
                con.execute(f"CREATE TABLE _w AS {wrapped}")
                n = con.execute("SELECT count(*) FROM _w").fetchone()[0]
                bad = 0
                for c in cs:
                    bad += calendar_check(con, c)
                ok = n == len(frames[table]) and not bad
                out.append(dict(row, status="Runs" if ok else "Differs", rows=n, differs=bad,
                                detail=T("calendar_period_count", "check_ok" if ok else "check_bad", bad=bad,
                                         columns=row["columns"])))
            except Exception as ex:  # noqa: BLE001
                out.append(dict(row, status="SQL error", detail=str(ex).splitlines()[0][:300]))
            finally:
                con.close()
            m["notes"].append(out[-1]["detail"])
        return out

    def check_flags(self, plan: dict) -> list[dict]:
        """Run the flag columns of every flagged MV in DuckDB over the rows saved in the .pbix (Y's rows as the MV's
        rows, X's rows under X's Incorta object): the SQL runs, keeps Y's row count and gives 0 / 1."""
        import duckdb

        from ..analyze.profile import load_frames
        out = []
        for m in [m for m in plan["mvs"] if m.get("flag_cases")]:
            y = m["pbi_table"]
            fl = [f for f in self.flags if f["mv"] == m["name"]]
            frames, _ = load_frames(self.model, {y} | {f["x"] for f in fl})
            row = {"mv": m["name"], "flags": ", ".join(m["flags"])}
            if any(frames.get(t) is None for t in {y} | {f["x"] for f in fl}):
                out.append(dict(row, status="No data", detail="no rows saved in the .pbix for Y or X"))
                continue
            con = duckdb.connect()
            try:
                def load(t, name):
                    df = frames[t].rename(columns={c: self.names.column(t, c) for c in frames[t].columns})
                    con.register("_df", df)
                    con.execute(f"CREATE TABLE {name} AS SELECT * FROM _df")
                    con.unregister("_df")
                for f in fl:
                    sch, obj = f["reads"].rsplit(".", 1)
                    con.execute(f'CREATE SCHEMA IF NOT EXISTS "{sch}"')
                    if not con.execute("SELECT 1 FROM information_schema.tables WHERE table_schema = ? AND "
                                       "table_name = ?", [sch, obj]).fetchone():
                        load(f["x"], f'"{sch}"."{obj}"')
                load(y, "_y")
                sql = flag_sql("SELECT * FROM _y", m["flag_cases"])
                res = con.execute(f"SELECT count(*), " + ", ".join(
                    f"sum({c}), count(*) FILTER (WHERE {c} NOT IN (0, 1))" for c in m["flags"]) + f" FROM ({sql})"
                ).fetchone()
                n, rest = res[0], res[1:]
                bad = sum(rest[1::2])
                counts = ", ".join(f"{c}: {rest[2 * i]:,} of {n:,} rows" for i, c in enumerate(m["flags"]))
                ok = n == len(frames[y]) and not bad
                out.append(dict(row, status="Runs" if ok else "Differs", rows=n, detail=counts))
            except Exception as ex:  # noqa: BLE001
                out.append(dict(row, status="SQL error", detail=str(ex).splitlines()[0][:300]))
            finally:
                con.close()
            m["notes"].append(f"flag check on the rows saved in the .pbix: {out[-1]['status']} "
                              f"({out[-1].get('detail', '')})")
        return out

    def _result(self) -> dict:
        included = [t for t in self.table_rows.values() if t["include"]]
        source_map = []
        for name, t in self.table_rows.items():
            loaded = [c for (tt, c) in self.cols if tt == name and (tt, c) in self.used and not self.is_calc(tt, c)]
            skipped = [c for (tt, c) in self.cols if tt == name and (tt, c) not in self.used and not self.is_calc(tt, c)]
            if t.get("pq") and t["include"]:
                raw_types = {}
                for rc in t.get("raw_columns") or []:
                    mc = next((c for (tt, c), col in self.cols.items() if tt == name and
                               str(col.get("source_column") or c) == rc and not col.get("dax")), None)
                    raw_types[self.pq.raw_column(name, rc)] = self.ctype(name, mc) if mc else "string"
                source_map.append({
                    "pbi_table": name, "schema": self.names.schema, "incorta_table": t["physical"],
                    "reads_as": self.names.objects.get(name, ""), "kind": t["kind"], "data_source": t["source_type"],
                    "source": t["file"] or t["source_detail"], "dataset_sql": t["dataset_sql"], "load_filter": "",
                    "power_query_filters": "", "key": t["key"] if not t.get("pq_mv") else "",
                    "columns_to_load": ", ".join(raw_types), "columns_not_loaded": "",
                    "load_type": t["load_type"], "rows": t.get("rows"), "status": t["status"],
                    "notes": t["notes"] + ([t["reason"]] if t.get("reason") else []), "types": raw_types,
                    "pq_mv": t.get("pq_mv", ""), "refs": t.get("refs", []), "file_steps": t.get("file_steps", []),
                    "feeds": [d for d in self.pq.downstream(name) if (self.table_rows.get(d) or {}).get("include")]})
                continue
            source_map.append({
                "pbi_table": name, "schema": self.names.schema if t["include"] else "",
                "incorta_table": (self.names.raw.get(name) or self.names.objects.get(name, "")) if t["include"] else "",
                "reads_as": self.names.objects.get(name, "") if t["include"] else "", "kind": t["kind"],
                "data_source": t["source_type"], "source": t["file"] or t["source_detail"],
                "dataset_sql": t["dataset_sql"], "load_filter": t["load_filter"],
                "power_query_filters": "; ".join(t["load_filter_m"]), "key": t["key"],
                "columns_to_load": ", ".join(self.names.column(name, c) for c in loaded),
                "columns_not_loaded": ", ".join(skipped), "load_type": t["load_type"] if t["include"] else "",
                "rows": t.get("rows"), "status": t["status"], "notes": t["notes"] + ([t["reason"]] if t.get("reason") else []),
                "types": {self.names.column(name, c): self.ctype(name, c) for c in loaded}})
        needs = [m for m in self.measure_rows if m["status"] == NEEDS_DESIGN]
        pvs = self.presentation_variables()          # before the summary: its Manual Check counts
        self._m2m_checks()
        summary = {
            "report": self.report_name, "schema": self.names.schema, "business_schema": self.names.bs,
            "dashboard": self.report_name, "tabs": [p.get("name") for p in self.report.get("pages", [])],
            "tables_loaded": len([t for t in included if not t["calc_table"] and (t.get("physical") or not t.get("pq"))]),
            "power_query_mvs": len([m for m in self.mvs if m["kind"] == "Power Query MV"]),
            "mvs": len(self.mvs), "joins": len([j for j in self.joins if j["status"] != NOT_NEEDED]),
            "formula_columns": len([f for f in self.formula_cols if f["home"] == "Physical formula column"]),
            "business_view_formulas": len([b for b in self.bs_rows if b["kind"].startswith("Formula")]),
            "insight_formulas": len([m for m in self.measure_rows
                                     if m.get("placement", "").startswith("Insight formula")]),
            "measures_by_home": dict(Counter(m["home"] for m in self.measure_rows)),
            "measure_status": measure_status(self.measure_rows),
            "flag_columns": len(self.flags),
            "measures": len(self.measure_rows), "measures_needing_design": len(needs),
            "insights": len(self.plans), "dashboard_filters": len(self.filters), "decisions": len(self.decisions),
            "filter_reach_fails_before": len(self.reach_before), "filter_reach_fails": len(self.reach_after),
            "manual_checks": len(self.checks), "manual_check_groups": len(group_checks(self.checks)),
            "pv_prompts": sum(1 for v in pvs if v.get("prompt_only")),
            "period_mvs": sum(1 for m in self.mvs if (m.get("pm") or {}).get("periods")),
            "period_mv_rows": sum(m.get("estimated_rows") or 0 for m in self.mvs if (m.get("pm") or {}).get("periods")),
            "period_result_sets": len(getattr(self, "period_too_big", {})),
            "excluded_tables": [f"{t['pbi_table']} ({t.get('reason', '')})" for t in self.table_rows.values() if not t["include"]],
            "fact_rows": max([t.get("rows") or 0 for t in included] or [0]),
        }
        summary["complexity"] = ("High" if needs or any(m["kind"].startswith("Table MV") for m in self.mvs)
                                 else "Medium" if self.mvs else "Low")
        return {"version": 1, "spec": "Power BI to Incorta build spec, rev 17 (pbi_insights/incorta/spec.md)",
                "generated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M"), "summary": summary,
                "source_map": source_map, "joins": self.joins, "formula_columns": self.formula_cols, "mvs": self.mvs,
                "business_schema": self.bs_rows, "measures": self.measure_rows, "insights": self.insight_rows,
                "dashboard_filters": self.filters, "decisions": self.decisions, "manual_checks": self.checks,
                "manual_check_groups": group_checks(self.checks),
                "filter_reach": {"before": self.reach_before, "after": self.reach_after},
                "pq_lineage": self._lineage(), "tab_closure": self.tab_closure, "flags": self.flags,
                "calendar_columns": list(getattr(self, "calendar_cols", [])),
                "date_tables": [t for t in self.tables if self._is_date_table(t)],
                "rule_errors": list(getattr(self, "rule_errors", [])),
                "presentation_variables": pvs, "parameter_prompts": list(getattr(self, "prompts", [])),
                "names": {"schema": self.names.schema, "business_schema": self.names.bs,
                          "objects": self.names.objects, "raw": self.names.raw,
                          "columns": {f"{t}[{c}]": self.names.column(t, c) for (t, c) in self.cols}}}


# ---------------------------------------------------------------------------------------------- utilities
def _param_value(code: str):
    """Value of a Power BI parameter query ("abc" meta [IsParameterQuery=true, ...]), else None."""
    m = re.match(r'\s*("(?:[^"]|"")*"|-?\d+(?:\.\d+)?|true|false)\s+meta\s*\[[^\]]*IsParameterQuery\s*=\s*true',
                 code or "", re.I | re.S)
    if not m:
        return None
    v = m.group(1)
    if v.startswith('"'):
        return v[1:-1].replace('""', '"')
    if v.lower() in ("true", "false"):
        return v.lower() == "true"
    return float(v) if "." in v else int(v)


def _step_functions(code: str) -> list[str]:
    seen = []
    for fn in re.findall(r"\b(Table\.[A-Za-z]+|List\.Accumulate|Odbc\.Query|Sql\.Database|Excel\.Workbook|"
                         r"Csv\.Document|Folder\.Files)\s*\(", code or ""):
        if fn not in seen:
            seen.append(fn)
    return seen


def _untranslated_sql(name: str, r, code: str) -> str:
    lines = [f"-- [MANUAL CHECK REQUIRED] Power Query '{name}' could not be fully translated:"]
    lines += [f"--   step '{a}': {b}" for a, b in r.unsupported]
    lines += ["-- Write the MV SQL from the Power Query code below.", "-- Power Query (M):"]
    lines += ["--   " + ln for ln in (code or "").splitlines()]
    lines.append("SELECT 1 AS placeholder")
    return "\n".join(lines)


def _plain(o):
    """Dataclasses (Dim, ...) → dicts, so in-memory and JSON results read the same way."""
    import dataclasses
    if dataclasses.is_dataclass(o) and not isinstance(o, type):
        if type(o).__module__.endswith(".ir"):
            return o
        return {k: _plain(v) for k, v in dataclasses.asdict(o).items() if k != "ir"}
    if isinstance(o, dict):
        return {k: _plain(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_plain(x) for x in o]
    return o


def _balanced(s: str) -> bool:
    depth, q = 0, False
    for ch in s:
        if ch == '"':
            q = not q
        elif not q:
            depth += ch == "("
            depth -= ch == ")"
            if depth < 0:
                return False
    return depth == 0


def _split_words(s: str, word: str) -> list[str]:
    parts, depth, q, start, i, low = [], 0, False, 0, 0, s.lower()
    while i < len(s):
        ch = s[i]
        if ch == '"':
            q = not q
        elif not q:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            elif depth == 0 and low.startswith(word, i):
                parts.append(s[start:i])
                i += len(word)
                start = i
                continue
        i += 1
    parts.append(s[start:])
    return [p for p in parts if p.strip()]


def _tables_in_dax(dax: str, tables: dict) -> list[str]:
    found = set()
    for m in re.finditer(r"'([^']+)'\s*\[|\b([A-Za-z_][\w ]*?)\s*\[", dax or ""):
        name = (m.group(1) or m.group(2) or "").strip()
        if name in tables:
            found.add(name)
    return sorted(found)


def _grain_of_calc(name: str, planner: IncortaPlanner) -> str:
    dax = (planner.tables[name].get("calc_dax") or "").upper()
    if "CALENDAR" in dax:
        return "one row per day"
    if "GENERATESERIES" in dax:
        return "one row per series value"
    return "as the DAX table"


def _purpose(ir, tr) -> str:
    """Plain-English purpose of a formula column (lookups described as mappings)."""
    lks = [n for n in walk(ir) if isinstance(n, Lookup)]
    if not lks:
        return tr.explanation
    lk = lks[0]
    keys = ", ".join(f"{k.column} = {v.column if isinstance(v, Col) else 'a computed value'}" for k, v in lk.keys)
    text = f"maps to {lk.result.table}[{lk.result.column}] where {keys}"
    from ..analyze.ir import Case
    if isinstance(ir, Case) and len(ir.whens) == 1 and isinstance(ir.whens[0][1], Lit):
        text += f"; \"{ir.whens[0][1].value}\" when there is no match"
    return text


def _corr_text(ir) -> str:
    n = next(x for x in walk(ir) if isinstance(x, CorrAgg))
    keys = ", ".join(sorted({c.column for i, _ in n.keys for c in walk(i) if isinstance(c, Col)}))
    word = {"MEDIAN": "median", "SUM": "sum", "AVG": "average", "MIN": "minimum", "MAX": "maximum", "COUNT": "count"}
    return f"{word.get(n.func, n.func.lower())} over the rows of {n.table}" + (f" with the same {keys}" if keys else "")


def _auto_title(mnames, dims) -> str:
    if mnames and not dims:
        return ", ".join(mnames)
    if mnames:
        return f"{', '.join(mnames)} by {', '.join(d['column'] for d in dims)}"
    return ", ".join(d["column"] for d in dims)


def visual_topn_text(t: dict) -> str:
    """A visual-level Top N filter as the Incorta insight carries it."""
    word = T("topn", "word_top" if t.get("desc", True) else "word_bottom")
    return T("topn", "visual_filter", word=word, n=t["n"], measure=t["measure"], table=t["table"], column=t["column"])


def _filter_text(f) -> str:
    if isinstance(f, dict):
        return one_line(f.get("text") or f.get("condition") or f"{f.get('table')}[{f.get('field')}]", 160)
    return one_line(f, 160)


def _sort_text(s) -> str:
    if not s or s in ("Default", "-"):
        return s or ""
    out = []
    for part in str(s).split(","):
        part = part.strip()
        m = re.match(r"^(.*?)\s+(ASC|DESC)$", part, re.I)
        ref = parse_ref(m.group(1) if m else part)
        name = ref[1] if ref else (m.group(1) if m else part)
        out.append(f"{name} ({'descending' if m and m.group(2).upper() == 'DESC' else 'ascending'})")
    return ", ".join(out)


def _design_options(m: dict) -> str:
    dax = m["dax"].upper()
    if "TOPN" in dax:
        return T("needs_design", "options_topn")
    if "ALLSELECTED" in dax or "ALLEXCEPT" in dax:
        return T("needs_design", "options_allselected")
    if "USERELATIONSHIP" in dax:
        return T("needs_design", "options_userelationship")
    return T("needs_design", "options_default")


def flag_sql(inner: str, cases: list[str]) -> str:
    """An MV's SQL with flag columns added: SELECT b.*, <cases> FROM (<the MV's SQL>) b."""
    body = "\n".join("    " + ln for ln in inner.rstrip().rstrip(";").splitlines())
    return lib().sql("flag_wrap", cases=",\n       ".join(cases), body=body)


def calendar_check(con, c: dict) -> int:
    """Date rows of _w (the MV over _y) whose calendar column differs from the DAX count per period computed on _y:
    GROUP BY the period for a whole-period count, a subquery through the row's date for a to-date count."""
    d = c["date"]
    parts = {"Year": ["year"], "Quarter": ["year", "quarter"], "Month": ["year", "month"]}[c["part"]]
    same = " AND ".join(f"{f}(r.{d}) = {f}(w.{d})" for f in parts)
    upto = f" AND r.{d} <= w.{d}" if c["todate"] else ""
    sub = (f"(SELECT SUM(CASE WHEN {c['condition']} THEN {c['value']} END) FROM _y r WHERE {same}{upto})")
    return con.execute(f"SELECT count(*) FROM _w w WHERE w.{d} IS NOT NULL AND w.{c['column']} IS DISTINCT FROM "
                       f"{sub}").fetchone()[0]


def run_order(mvs: list[dict]) -> list[dict]:
    """MVs in build order: each MV with `after` (the MVs its flag columns read) moves just after the last of them."""
    out = list(mvs)
    for m in [m for m in mvs if m.get("after")]:
        i = out.index(m)
        deps = [k for k, x in enumerate(out) if x["name"] in m["after"]]
        if deps and max(deps) > i:
            out.pop(i)
            j = max(k for k, x in enumerate(out) if x["name"] in m["after"])
            out.insert(j + 1, m)
    return out


_VISUAL_CHECK = re.compile(r"^\S+-\d+: ")


def _cols_text(cols) -> str:
    return ", ".join(f"{a}[{b}]" for a, b in cols) or "(none)"


def ignore_filter_text(spec: dict) -> str:
    """The Result set cell of an insight whose measures ignore a slicer / filter (tabs ignore_filter spec, with the
    result set's columns and formulas from IncortaPlanner._result_set)."""
    removed = _cols_text(spec["removed"])
    rs = spec.get("rs", T("ignore_filter", "result_set_default"))
    users = [n for n in spec["measures"] if n not in spec["origins"]]
    cols = "; ".join(f"{c['column']} = {c['formula'] or '[' + c['measure'] + ']'}" for c in spec.get("columns", []))
    where = T("ignore_filter", "spec_where_nowhere" if spec.get("filters_nowhere") else "spec_where_rows",
              removed=removed)
    return T("ignore_filter", "spec", rs=rs, group=_cols_text(spec["result_set_group"]),
             columns=cols or T("ignore_filter", "spec_no_columns"), removed=removed,
             insight_group=_cols_text(spec["insight_group"]), where=where,
             users=T("ignore_filter", "spec_users", users=", ".join(f"[{n}]" for n in users)) if users else "",
             check=spec["check"])


def topn_text(spec: dict) -> str:
    """The Result set cell of an insight that shows a Top N measure (IncortaPlanner._topn_set)."""
    rs, removed = spec["rs"], _cols_text(spec["removed"])
    cols = "; ".join(f"{c['column']} = {c['formula']}" for c in spec["columns"])
    filt = (T("topn", "spec_filters_removed", removed=removed) if spec["removed"] else T("topn", "spec_filters"))
    where = T("topn", "spec_where", removed=removed) if spec["removed"] else ""
    return T("topn", "spec", rs=rs, n=spec["n"], group=_cols_text(spec["result_set_group"]), columns=cols,
             filters=filt, insight_group=_cols_text(spec["insight_group"]), where=where,
             checks="".join(T("topn", "spec_check", check=c) for c in spec["checks"]))



def pv_filters(plan: dict) -> None:
    """Write each dashboard filter a formula reads (a presentation variable's column) from the Decision Log entry
    "Slicers read by SELECTEDVALUE": option (a) `column = $<name>`, single-select (one selection drives both); option
    (b) a normal multi-select filter plus the variable as its own prompt. A recorded choice (decisions/<report>.json:
    "choice" for every filter, "columns" {"T[c]": "a"} per column) overrides the default per column ((a) for date /
    period columns, (b) for the others). Idempotent: run after the plan is built and again after recorded decisions."""
    topic = T("selector_filter_pv", "decision_topic")
    d = next((x for x in plan.get("decisions") or [] if x.get("topic") == topic), None)
    if d is None:
        _period_checks(plan)
        return
    decided = d.get("status") == "Decided"
    choice = str(d.get("choice") or "").strip("() ").lower() if decided else ""
    per_col = {str(k).strip().lower(): str(v).strip("() ").lower() for k, v in (d.get("columns") or {}).items()}
    marks = (T("selector_filter_pv", "filter_note", field="", ref="").split(":")[0],
             T("selector_filter_pv", "filter_note_b", ref="").split(":")[0])
    pvs = {v["name"]: v for v in plan.get("presentation_variables") or []}
    for v in pvs.values():
        if not v.get("prompt_only"):                 # a prompt only keeps its text (no dashboard filter)
            v["filters"], v["notes"] = [], []
    chosen = {}
    for f in plan.get("dashboard_filters") or []:
        if not f.get("pv"):
            continue
        ref, col = lib().pv_ref(f["pv"]), f.get("pbi_field") or ""
        opt = per_col.get(col.lower()) or (choice if choice in ("a", "b") else "") or f.get("pv_default") or "a"
        base = f.setdefault("notes_base", list(f.get("notes") or []))
        via = [T("selector_filter_pv", "decided_note", option=(T("selector_filter_pv", "option_a") if opt == "a" else T("selector_filter_pv", "option_b")),
                 decision=d["id"])] if decided and (col.lower() in per_col or choice in ("a", "b")) else []
        if opt == "a":
            f.update(pv_option="a", condition=T("selector_filter_pv", "filter_condition", field=f["field"], ref=ref),
                     type=T("selector_filter_pv", "filter_type", field=f["field"], ref=ref))
            f["notes"] = base + [T("selector_filter_pv", "filter_note", field=f["field"], ref=ref)] + \
                ([f["pv_single"]] if f.get("pv_single") else []) + via
        else:
            f.update(pv_option="b", condition="", type=T("selector_filter_pv", "filter_type_b", ref=ref))
            f["notes"] = base + [T("selector_filter_pv", "filter_note_b", ref=ref)] + via
        chosen[(f["tab"], f["pv"])] = f
        v = pvs.get(f["pv"])
        if v is not None:
            v["filters"].append(f"{f['tab']}: " + (f["condition"] or f"{f['field']} ({T('selector_filter_pv', 'option_b')})"))
            if opt == "a" and f.get("pv_single") and f["pv_single"] not in v["notes"]:
                v["notes"].append(f["pv_single"])
    for i in plan.get("insights") or []:
        i["notes"] = [n for n in i.get("notes") or [] if not n.startswith(marks)]
        for (tab, name), f in sorted(chosen.items()):
            ref = lib().pv_ref(name)
            if tab == i["tab"] and any(ref in x["formula"] for x in i.get("formulas") or []):
                i["notes"].append(T("selector_filter_pv", "filter_note", field=f["field"], ref=ref) if f["pv_option"] == "a"
                                  else T("selector_filter_pv", "filter_note_b", ref=ref))
    s = plan.get("summary")
    if s is not None:
        s["pv_filters"] = {o: sum(1 for f in plan.get("dashboard_filters") or [] if f.get("pv_option") == o)
                           for o in ("a", "b")}
    _period_checks(plan)


def _period_checks(plan: dict) -> None:
    """The period-copy checks ("exact when the dashboard selects one month / <part>") and the calendar count checks:
    skipped on a tab whose date filter is a single-select presentation variable (option a) on a column of that grain
    (a calendar count: that grain or finer, `grains`), which guarantees one period; kept otherwise (a day-level date column, a multi-select filter). Rewritten with the Manual Check groups
    and counts each time the filters change."""
    checks = plan.get("manual_checks") or []
    if "period_checks" not in plan:
        plan["period_checks"] = [c for c in checks if c.get("period_one")]
    if not plan["period_checks"]:
        return
    one = {(f.get("tab"), f.get("grain")) for f in plan.get("dashboard_filters") or [] if f.get("pv_option") == "a"}
    back = [c for c in plan["period_checks"]
            if not any((c["period_one"]["tab"], g) in one for g in c["period_one"].get("grains") or
                       [c["period_one"]["grain"]])]
    plan["manual_checks"] = sorted([c for c in checks if not c.get("period_one")] + back,
                                   key=lambda c: int(str(c["id"])[2:]) if str(c["id"])[2:].isdigit() else 0)
    plan["manual_check_groups"] = group_checks(plan["manual_checks"])
    s = plan.get("summary")
    if s is not None:
        s["manual_checks"] = len(plan["manual_checks"])
        s["manual_check_groups"] = len(plan["manual_check_groups"])
        s["period_checks_skipped"] = len(plan["period_checks"]) - len(back)

RISK_ORDER = {"High": 0, "Medium": 1, "Low": 2}


def _first_and_more(texts: list[str]) -> str:
    """The one text the checks of a group share, else the first and how many others the detail sheet has."""
    t = list(dict.fromkeys(x for x in texts if x))
    return t[0] if len(t) <= 1 else f"{t[0]} (+{len(t) - 1} more: Manual Check Detail)"


def group_checks(checks: list[dict]) -> list[dict]:
    """One row per (rule, cause): the insights and measures (or, when a check names neither, its objects) the checks
    affect, their count, the highest risk; sorted High -> Low, then by count. Each check keeps its row in
    "Manual Check Detail" (checks = their ids)."""
    groups: dict[tuple, list[dict]] = {}
    for c in checks:
        groups.setdefault((c.get("rule") or "other", c.get("cause") or c["issue"]), []).append(c)
    rows = []
    for (rule, cause), cs in groups.items():
        ins = list(dict.fromkeys(x for c in cs for x in c.get("insights") or []))
        ms = list(dict.fromkeys(x for c in cs for x in c.get("measures") or []))
        objs = list(dict.fromkeys(c["object"] for c in cs if not c.get("insights") and not c.get("measures")))
        affected = ([f"Insights: {', '.join(ins)}"] if ins else []) + ([f"Measures: {', '.join(ms)}"] if ms else []) + \
            ([f"Objects: {', '.join(objs)}"] if objs else [])
        rows.append({"rule": rule, "cause": cause, "risk": min((c["risk"] for c in cs), key=lambda r: RISK_ORDER.get(r, 1)),
                     "count": len(ins) + len(ms) + len(objs), "affected": "\n".join(affected), "insights": ins,
                     "measures": ms, "objects": objs, "impact": _first_and_more([c["impact"] for c in cs]),
                     "action": _first_and_more([c["action"] for c in cs]), "checks": [c["id"] for c in cs]})
    rows.sort(key=lambda r: (RISK_ORDER.get(r["risk"], 1), -r["count"], r["rule"], r["cause"]))
    for k, r in enumerate(rows, 1):
        r["id"] = f"MG{k}"
    return rows


def measure_status(rows: list[dict]) -> dict:
    """Own todo, blocked, own mv, reads from an MV: counted separately (a measure can be in several)."""
    return {"own_todo": sum(r.get("home") == TODO_HOME for r in rows),
            "blocked": sum(bool(r.get("blocked_by")) for r in rows),
            "own_mv": sum(r.get("home") == "mv" for r in rows),
            "reads_mv": sum(bool(r.get("reads")) for r in rows)}


def classify_tabs(plan: dict) -> dict:
    """The tab step of the build: Incorta Tabs and Schema Prereqs rows, the tab class / result set / checks of
    each insight, and the counts by tab class and by measure home."""
    from ..targets.incorta.tabs import CLASSES
    closure = plan.get("tab_closure") or {"tabs": [], "counts": {}}
    tabs = closure.get("tabs", [])
    plan["tabs"] = [{"tab": t["name"], "class": t["class"], "facts": t.get("facts", []), "dims": t.get("dims", []),
                     "grain": [f"{g['table']}[{g['column']}]" for g in t.get("grain", [])],
                     "why_mv": [f"{w['reason']} [{w['rule']}]" for w in t.get("why_mv", [])],
                     "checks": t.get("checks", []), "todos": t.get("todos", [])} for t in tabs]
    flags = {(f["y"], f["column"]): f for f in plan.get("flags") or []}
    mvs = {m["name"]: m for m in plan.get("mvs") or []}
    pre: dict[tuple, dict] = {}
    for t in tabs:
        for p in t.get("schema_prereqs", []):
            key = (p["type"], tuple(p["tables"]), tuple(tuple(c) for c in p["columns"]))
            e = pre.setdefault(key, {"type": p["type"], "tables": list(p["tables"]), "columns": list(p["columns"]),
                                     "column": p.get("column", ""), "reason": p["reason"], "measures": [],
                                     "tabs": [], "run_order": list(p.get("run_order") or [])})
            e["measures"] += [m for m in p.get("measures", []) if m not in e["measures"]]
            e["tabs"] += [t["name"]] if t["name"] not in e["tabs"] else []
            col = e["column"].split("[", 1)[-1].rstrip("]") if e["column"] else ""
            f = flags.get((p.get("y"), col))
            if f and f["mv"]:
                after = (mvs.get(f["mv"]) or {}).get("after") or []
                e["run_order"] = list(dict.fromkeys(after + [f["mv"]]))
                e["column"] = f"{f['mv']}.{f['column']}"
    plan["schema_prereqs"] = list(pre.values())
    by_tab = {t["name"]: t for t in tabs}
    vis = {v["id"]: (t, v) for t in tabs for v in t.get("visuals", [])}
    for i in plan.get("insights") or []:
        t = by_tab.get(i.get("tab"))
        i["tab_class"] = t["class"] if t else ""
        i["result_set"] = ""
        tv = vis.get(i["id"])
        if not tv:
            continue
        t, v = tv
        homes = v.get("measure_homes") or {}
        spec = i.get("result_set_spec") or v.get("ignore_filter") or {}
        rs = [n for n, h in homes.items() if h == "result_set" and n not in spec.get("measures", [])]
        parts = []
        if spec:
            parts.append(topn_text(spec) if spec.get("kind") == "topn" else ignore_filter_text(spec))
        if rs:
            parts.append(T("per_entity", "result_set_cell", group=_cols_text(v["grouping"]),
                           measures=", ".join(f"[{n}]" for n in rs)))
        if i.get("period_result_set"):
            parts.append(i["period_result_set"])
        i["result_set"] = "\n".join(parts)
        checks = [c for m in t.get("measures", []) if m["name"] in homes for c in m.get("checks", [])
                  if not _VISUAL_CHECK.match(c) or c.startswith(f"{v['id']}:")]       # this visual's checks only
        checks += [c for c in t.get("checks", []) if v["id"] in c]
        i["notes"] = list(i.get("notes") or []) + [f"Check: {c}" for c in dict.fromkeys(checks)]
    _candidate_rules(plan)
    s = plan.setdefault("summary", {})
    s["tab_classes"] = {c: sum(t["class"] == c for t in tabs) for c in CLASSES}
    s["measures_by_home"] = dict(Counter(m["home"] for m in plan.get("measures") or []))
    s["measure_status"] = measure_status(plan.get("measures") or [])
    s["schema_prereqs"] = dict(Counter(p["type"] for p in plan["schema_prereqs"]))
    return plan


def _plan_rule(i: dict, pid: str) -> None:
    """Record a library rule the planner applied to the insight (its own base / MV / formula), for the evidence."""
    rs = i.setdefault("plan_rules", [])
    if pid not in rs:
        rs.append(pid)


def _evidence_text(L, ids: list[str]) -> str:
    parts = []
    for key, seen in (("no_report", 0), ("one_report", 1)):
        rs = [p for p in ids if (L.evidence(p) or {}).get("reports_hit") == seen]
        if rs:
            parts.append(L.evidence_text(key, rules=", ".join(rs)))
    return "; ".join(parts)


def _candidate_rules(plan: dict) -> None:
    """Insights built on a candidate rule (library evidence: seen in fewer than 2 corpus reports and never reconciled
    as a match) that decides a measure home of the insight or the insight's own base / MV / formula: "rule_evidence"
    says which, for the Incorta Insights sheet, and a note. A candidate schema prerequisite is marked on its Schema
    Prereqs row instead."""
    from ..library.hits import insight_rules
    L = lib()
    by_visual = insight_rules(plan)
    n = 0
    for i in plan.get("insights") or []:
        r = by_visual.get(i["id"]) or {"measures": {}, "insight": set()}
        every = set(r["insight"]).union(*r["measures"].values())
        ids = sorted(p for p in every if p in L.patterns and L.mark_scope(p) in ("home", "insight") and L.candidate(p))
        i["candidate_rules"] = ids
        i["rule_evidence"] = _evidence_text(L, ids)
        if i["rule_evidence"]:
            n += 1
            i["notes"] = list(i.get("notes") or []) + [L.evidence_text("note", text=i["rule_evidence"])]
    for p in plan.get("schema_prereqs") or []:
        pid = p.get("type")
        p["rule_evidence"] = _evidence_text(L, [pid]) if pid in L.patterns and L.mark_scope(pid) == "prereq"             and L.candidate(pid) else ""
    s = plan.setdefault("summary", {})
    s["candidate_insights"] = n
    s["candidate_prereqs"] = sum(1 for p in plan.get("schema_prereqs") or [] if p.get("rule_evidence"))


def build_plan(data: dict, schema: str | None = None, business_schema: str | None = None,
               report_name: str | None = None, check_data: bool = False, classify: bool = True) -> dict:
    """The Incorta build plan. classify=False leaves classify_tabs() to the caller (the pipeline shows it as its
    own step)."""
    planner = IncortaPlanner(data, schema, business_schema, report_name)
    plan = planner.build()
    pv_filters(plan)                      # the default options; decisions.apply() writes them again when recorded
    if classify:
        classify_tabs(plan)
    if check_data:
        try:
            planner.check_power_query(plan)
        except Exception as ex:  # noqa: BLE001 - the checks are a bonus, never a blocker
            import logging
            logging.getLogger(__name__).exception("layer checks failed")
            plan["pq_checks_note"] = f"not run: {type(ex).__name__}: {ex}"
    return plan
