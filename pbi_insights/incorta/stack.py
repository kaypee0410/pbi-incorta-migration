"""Stacked fact MV: the rows of several facts in one table (UNION ALL), so a measure that combines facts (Total
Inventory = SUM(Inventory[Amount]) + SUM(GIT[Value])) has one base in Incorta.

Columns of <F1>_<F2>..._STACK_MV:
- Source_Fact: the fact the row comes from (its Incorta table name);
- keys to the shared dimensions (named after the dimension's key column, each fact's foreign key mapped to it) and the
  grouping / slicer columns of a fact (one column, filled by every fact that has a column of that name);
- <F>_<col> for each summed fact column: the value on F's rows, 0 on the other facts' rows;
- the other columns the measures read (conditions, counted columns): kept, NULL on the other facts' rows;
- Row_Type when a fact is read from its prior-period MV ('current' on the other facts' rows).

The measure's formula over the stack (StackFormula) reads sum(<F>_<col>) for a sum and adds Source_Fact = "<F>" to
counts, distinct counts, averages and min / max; the measure's own expression combines the parts. check_stack runs
the stack on saved rows (DuckDB) and compares each measure on the stack with the per-fact results combined.
"""
from __future__ import annotations

from ..analyze.formulas import _Unsupported
from ..targets.incorta.formula import IncortaFormula
from ..analyze.ir import Agg, Bin, BlankArith, Col, Lit, SafeDiv, Star, walk

STACK = "__stack__"          # the table name of the stack's own columns inside a formula


def col_key(table: str, column: str) -> str:
    return f"{table}[{column}]"


class StackFormula(IncortaFormula):
    """A measure's Incorta formula on a stacked fact MV: each aggregate of fact F reads the stack's columns, a plain
    sum its part column sum(<F>_<col>), anything else with Source_Fact = "<F>"."""

    def __init__(self, obj: str, spec: dict, outer, **kw):
        super().__init__("incorta", namer=self._name, **kw)
        self.obj, self.spec, self.outer = obj, spec, outer
        self.values = {f["table"]: f["value"] for f in spec["facts"]}

    def _name(self, table: str, column: str) -> str:
        if table == STACK:
            return f"{self.obj}.{column}"
        if table in self.values:
            if column == "Row_Type" and self.spec.get("row_type"):
                return f"{self.obj}.Row_Type"
            name = self.spec["colmap"].get(col_key(table, column))
            if name is None:
                raise _Unsupported()
            return f"{self.obj}.{name}"
        return self.outer(table, column)

    def agg(self, a: Agg) -> str:
        return super().agg(stack_agg(a, self.spec, self.values))


def stack_agg(a: Agg, spec: dict, values: dict) -> Agg:
    """The aggregate rewritten over the stack: a plain sum reads <F>_<col>; anything else keeps F's rows only."""
    if a.table not in values:
        raise _Unsupported()
    if a.func == "SUM" and not a.distinct and isinstance(a.arg, Col) and a.arg.table == a.table:
        part = spec["parts"].get(col_key(a.table, a.arg.column))
        if part is None:
            raise _Unsupported()
        return Agg(a.func, Col(STACK, part), a.table, a.distinct, a.pred, a.replaced)
    guard = Bin("=", Col(STACK, "Source_Fact"), Lit(values[a.table]))
    return Agg(a.func, a.arg, a.table, a.distinct, guard if a.pred is None else Bin("AND", guard, a.pred), a.replaced)


def stack_sql(spec: dict) -> str:
    """UNION ALL of each fact's rows with the stack's columns (Spark SQL)."""
    selects = []
    for f in spec["facts"]:
        items = [f"'{f['value']}' AS Source_Fact"]
        for c in spec["columns"]:
            e = c["from"].get(f["table"])
            if e is None:
                if c["kind"] == "part":
                    e = f"CAST(0 AS {c['type']})"
                elif c["kind"] == "row_type":
                    e = "'current'"
                else:
                    e = f"CAST(NULL AS {c['type']})"
            items.append(c["name"] if e == c["name"] else f"{e} AS {c['name']}")
        selects.append(f"-- {f['table']}\nSELECT\n  " + ",\n  ".join(items) + f"\nFROM {f['source']}")
    return "\nUNION ALL\n".join(selects)


# ---- check on saved rows ------------------------------------------------------------------------------------
class NotPlain(Exception):
    """The measure is not a plain expression of aggregates (a total, rank, review inside): not checked."""


def eval_ir(n, vals: dict):
    """A measure's value from its aggregates' values, with Power BI's BLANK rules (None = BLANK)."""
    if isinstance(n, Agg):
        return vals[repr(n)]
    if isinstance(n, Lit) and isinstance(n.value, (int, float)) and not isinstance(n.value, bool):
        return n.value
    if isinstance(n, (BlankArith, Bin)) and n.op in ("+", "-", "*", "/"):
        a, b = eval_ir(n.left, vals), eval_ir(n.right, vals)
        if n.op in ("+", "-"):
            if a is None and b is None:
                return None
            a, b = a or 0, b or 0
            return a + b if n.op == "+" else a - b
        if a is None or b is None:
            return None
        if n.op == "*":
            return a * b
        return None if b == 0 else a / b
    if isinstance(n, SafeDiv):
        num, den = eval_ir(n.num, vals), eval_ir(n.den, vals)
        if den is None or den == 0:
            return eval_ir(n.alt, vals) if n.alt is not None else None
        return None if num is None else num / den
    raise NotPlain(type(n).__name__)


def _key_order(key: tuple) -> list:
    """Sort key of a row of grouping values (None, numbers and text mixed): stable whatever the hash seed or the
    order DuckDB returns rows in."""
    return [(v is None, not isinstance(v, (int, float)), v if isinstance(v, (int, float)) else str(v)) for v in key]


def check_stack(con, mv: dict, measures: dict, frames: dict, schema: str) -> dict:
    """Run the stack's SQL in DuckDB on the facts' saved rows (`frames`: fact -> rows with Incorta column names) and
    compare, by the key columns every fact fills, each measure on the stack with the same measure computed fact by
    fact and combined. Blank and 0 compare equal (Incorta's sum of the zero rows is 0 where Power BI shows blank)."""
    import sqlglot

    from ..analyze.sqlrender import Renderer, column, to_sql
    spec = mv["stack"]
    values = {f["table"]: f["value"] for f in spec["facts"]}
    con.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
    needed: dict[str, set] = {}
    for c in spec["columns"]:
        for t, e in c["from"].items():
            needed.setdefault(t, set()).add(e)
    for f in spec["facts"]:
        df = frames.get(f["table"])
        if df is None:
            return {"mv": mv["name"], "status": "No data", "detail": f"no rows saved for {f['table']}"}
        df = df.copy()
        for c in needed.get(f["table"], set()) - set(df.columns):
            df[c] = "current" if c == "Row_Type" else None
        con.register("_x", df)
        con.execute(f'CREATE OR REPLACE TABLE {schema}."{f["source"].split(".")[-1]}" AS SELECT * FROM _x')
        con.unregister("_x")
    con.execute("CREATE OR REPLACE TABLE _stack AS " + sqlglot.transpile(stack_sql(spec), read="spark",
                                                                          write="duckdb")[0])
    keys = [c for c in spec["columns"] if c["kind"] in ("key", "col") and set(c["from"]) == set(values)]
    knames = [c["name"] for c in keys]
    sel = ", ".join(knames)
    group = f" GROUP BY {sel}" if knames else ""

    def sql(e):
        return to_sql(e, "duckdb", pretty=False)

    on_stack = Renderer("duckdb", col_fn=lambda c: column(c.column if c.table == STACK
                                                          else spec["colmap"].get(col_key(c.table, c.column), "?")))
    bad, n, partly, detail = 0, 0, [], []
    for mn, ir in measures.items():
        aggs = [a for a in walk(ir) if isinstance(a, Agg)]
        try:
            if not aggs or any(a.table not in values for a in aggs):
                raise NotPlain("an aggregate of another table")
            eval_ir(ir, {repr(a): 0 for a in aggs})                  # the shape only
            parts = [stack_agg(a, spec, values) for a in aggs]
        except (NotPlain, _Unsupported, KeyError):
            partly.append(mn)
            continue
        q = f"SELECT {sel + ', ' if sel else ''}" + ", ".join(
            f"{sql(on_stack.r(p))} AS p{k}" for k, p in enumerate(parts)) + f" FROM _stack{group}"
        got = {tuple(r[:len(knames)]): r[len(knames):] for r in con.execute(q).fetchall()}
        want: dict[tuple, list] = {}
        for k, a in enumerate(aggs):
            f = next(x for x in spec["facts"] if x["table"] == a.table)
            own = Renderer("duckdb", col_fn=lambda c: column(spec["incorta"].get(col_key(c.table, c.column),
                                                                                 c.column)))
            ks = ", ".join(f"{c['from'][a.table]} AS {c['name']}" for c in keys)
            q = (f"SELECT {ks + ', ' if ks else ''}{sql(own.r(a))} AS v FROM {f['source']}"
                 + (" GROUP BY " + ", ".join(c["from"][a.table] for c in keys) if keys else ""))
            for r in con.execute(q).fetchall():
                want.setdefault(tuple(r[:-1]), [None] * len(aggs))[k] = r[-1]
        for key in sorted(set(got) | set(want), key=_key_order):     # the first differences, always the same
            g = eval_ir(ir, {repr(a): (got.get(key) or [None] * len(aggs))[k] for k, a in enumerate(aggs)})
            w = eval_ir(ir, {repr(a): (want.get(key) or [None] * len(aggs))[k] for k, a in enumerate(aggs)})
            n += 1
            g, w = float(g or 0), float(w or 0)
            if abs(g - w) > 1e-6 * max(1.0, abs(w)):
                bad += 1
                if len(detail) < 5:
                    detail.append(f"{mn} at {dict(zip(knames, key))}: stack {g:.6g}, facts {w:.6g}")
    rows = con.execute("SELECT count(*) FROM _stack").fetchone()[0]
    checked = [m for m in measures if m not in partly]
    status = "Differs" if bad else ("Partly checked" if partly and checked else ("Not checked" if partly else "Match"))
    text = (f"{len(checked)} measure(s) by {', '.join(knames) or 'grand total'}: {n} value(s), {bad} differ"
            + (f"; not a plain expression of fact aggregates: {', '.join(partly)}" if partly else "")
            + (f"; {'; '.join(detail)}" if detail else ""))
    return {"mv": mv["name"], "status": status, "rows": rows, "values": n, "differ": bad, "detail": text}
