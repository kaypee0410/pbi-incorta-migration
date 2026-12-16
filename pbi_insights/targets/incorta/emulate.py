"""The candidate: the Incorta build emulated in DuckDB on the rows saved in the .pbix.

Each Power BI table's saved rows are its Incorta object (the output of its Power Query MV, already checked by the
layer checks), with Incorta column names. The MVs the build derives from those objects then run in run order (Spark
SQL -> DuckDB through sqlglot): flag columns, prior-period, insight-grain, stacked fact and filter-values MVs. An
insight's query reads its base object, LEFT JOINs the parents along the build's joins (child -> parent), applies the
visual / page filters and the dashboard filter of the variant when it reaches the base (Incorta ignores one that
does not), groups by the insight's columns and computes each measure's Incorta formula (formula.Compiler). A result
set is a CTE (dashboard filters except the removed ones), the insight an outer query on it; Base Field per measure is
one query per measure, combined on the grouping values.
"""
from __future__ import annotations

import logging

from ...analyze.ir import Agg, Bin, Col, Fn, InList, IsNull, Lit, Null, Un
from ...incorta.plan import NEEDS_DESIGN, flag_sql, ident, is_open, run_order
from ...validation.compare import _ISO
from .emulate_formula import AGG, AgoFound, Compiler, NotRun, parse, sql_str

log = logging.getLogger(__name__)

DERIVED = ("Prior-period", "Insight-grain", "Stacked", "Filter values")
CMP = {"=": "=", "==": "=", "!=": "<>", "<>": "<>", "<": "<", ">": ">", "<=": "<=", ">=": ">="}
LIKE = {"LIKE_CONTAINS": "'%' || {} || '%'", "LIKE_STARTS": "{} || '%'", "LIKE_ENDS": "'%' || {}"}
IMPLICIT = {"SUM": "sum", "AVG": "avg", "MIN": "min", "MAX": "max", "COUNT": "count"}


def qname(obj: str) -> str:
    sch, name = obj.split(".", 1)
    return f'"{sch}"."{name}"'


def literal(v) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, (int, float)):
        return repr(v)
    return sql_str(v)


def equals(col: str, v) -> str:
    """col = the variant's value; a date / datetime value (ISO text) compares as a timestamp."""
    if isinstance(v, str) and _ISO.match(v.strip()):
        return f"CAST({col} AS TIMESTAMP) = CAST({sql_str(v.strip().replace('T', ' '))} AS TIMESTAMP)"
    if v is None:
        return f"{col} IS NULL"
    return f"{col} = {literal(v)}"


class Emulator:
    def __init__(self, plan: dict, frames: dict):
        import duckdb
        self.plan = plan
        names = plan["names"]
        self.schema, self.bs = names["schema"], names["business_schema"]
        self.objects, self.raw, self.cols = names["objects"], names.get("raw") or {}, names.get("columns") or {}
        self.mvs = {m["name"]: m for m in plan["mvs"]}
        self.up: dict[str, list] = {}
        for j in plan["joins"]:
            if j.get("status") != "Not needed" and j.get("child") and j.get("parent"):
                self.up.setdefault(j["child"], []).append((j["parent"], j["child_columns"], j["parent_columns"]))
        self.bsrows = {}
        for r in plan.get("business_schema") or []:
            for lab in (r.get("column"), r.get("label")):
                if lab:
                    self.bsrows[(ident(r["view"]).lower(), ident(lab).lower())] = r
        self.measure_rows = {r["measure"]: r for r in plan.get("measures") or []}
        self.failed: dict[str, str] = {}
        self.con = duckdb.connect()
        self._build(frames)

    # ---- the build -----------------------------------------------------------------------------------------
    def col(self, t: str, c: str) -> str:
        return self.cols.get(f"{t}[{c}]") or ident(c)

    def obj(self, t: str) -> str:
        return f"{self.schema}.{self.objects.get(t, ident(t))}"

    def exists(self, obj: str) -> bool:
        sch, name = obj.split(".", 1)
        return bool(self.con.execute("SELECT 1 FROM information_schema.tables WHERE lower(table_schema) = lower(?) "
                                     "AND lower(table_name) = lower(?)", [sch, name]).fetchone())

    def _register(self, df, obj: str):
        self.con.register("_df", df)
        self.con.execute(f"CREATE OR REPLACE TABLE {qname(obj)} AS SELECT * FROM _df")
        self.con.unregister("_df")

    def _build(self, frames: dict):
        import sqlglot
        self.con.execute(f'CREATE SCHEMA IF NOT EXISTS "{self.schema}"')
        derived = {m["name"]: m for m in self.plan["mvs"] if m["kind"].startswith(DERIVED)}
        for t, df in frames.items():
            if df is None or t not in self.objects:
                continue
            df = df.rename(columns={c: self.col(t, c) for c in df.columns})
            m = derived.get(self.objects[t])
            target = m["reads"][0] if m and m.get("reads") else self.obj(t)
            self._register(df, target)
            raw = f"{self.schema}.{self.raw.get(t, '')}"
            if self.raw.get(t) and raw != target and self.raw[t] not in derived:
                self._register(df, raw)
        for m in run_order(self.plan["mvs"]):
            obj = f"{self.schema}.{m['name']}"
            try:
                if m.get("flag_cases") and self.exists(obj):
                    self.con.execute(f"CREATE OR REPLACE TABLE _flagged AS {flag_sql(f'SELECT * FROM {qname(obj)}', m['flag_cases'])}")
                    self.con.execute(f"CREATE OR REPLACE TABLE {qname(obj)} AS SELECT * FROM _flagged")
                if m["name"] in derived:
                    stmts = [s for s in sqlglot.transpile(m["sql"], read="spark", write="duckdb") if s.strip()]
                    if len(stmts) != 1:
                        raise ValueError(f"{len(stmts)} statements")
                    self.con.execute(f"CREATE OR REPLACE TABLE {qname(obj)} AS {stmts[0]}")
            except Exception as ex:  # noqa: BLE001 - the insights on it are Not run, with the reason
                self.failed[m["name"]] = str(ex).splitlines()[0][:200]
                log.info("emulation: MV %s not built (%s)", m["name"], type(ex).__name__)

    # ---- one insight -----------------------------------------------------------------------------------------
    def measure_formula(self, ins: dict, spec) -> str:
        """The Incorta formula of one measure of the insight: the insight formula, else the measure's business view
        formula, else (an implicit measure) the aggregate of the column."""
        f = next((x["formula"] for x in ins.get("formulas") or [] if x["measure"] == spec.name), None)
        if f:
            return f
        r = self.measure_rows.get(spec.name)
        if r is not None:
            if is_open(r.get("status")) or not r.get("formula"):
                raise NotRun(f"{spec.name} has no Incorta formula yet (Needs design)")
            return r["formula"]
        a = spec.ir
        if isinstance(a, Agg) and isinstance(a.arg, Col) and a.pred is None:
            fn = "distinct" if a.distinct else IMPLICIT.get(a.func)
            if fn:
                return f"{fn}({self.obj(a.arg.table)}.{self.col(a.arg.table, a.arg.column)})"
        raise NotRun(f"no Incorta formula for {spec.name}")

    def run(self, ins: dict, vp: dict, slicer: dict | None) -> tuple[list[str], list[tuple], list[str]]:
        """(header, rows, notes) of the insight in one variant; NotRun when it cannot be emulated."""
        base = ins.get("base_table") or ""
        name = base.split(".")[-1]
        if ins.get("_tab_mv") or (self.mvs.get(name) or {}).get("kind", "").startswith("Tab MV"):
            raise NotRun("based on a tab MV that is designed by hand (Needs design)")
        for m in self.plan["mvs"]:
            if m["name"] in self.failed and (m["name"] == name or f"{self.schema}.{m['name']}" in (ins.get("objects") or "")):
                raise NotRun(f"MV {m['name']} did not run in DuckDB: {self.failed[m['name']]}")
        dims = [(d.table, d.column) for d in vp["dims"]]
        specs = list(vp["measures"])
        filters = [f for f in vp["filters"] if not str(f.text).startswith("Slicer:")]
        header = [f"{t}[{c}]" for t, c in dims] + [s.name for s in specs]
        notes: list[str] = []
        rs = ins.get("result_set_spec") or {}
        topn = vp.get("topn")
        if topn:
            topn = dict(topn, formula=self.measure_formula(ins, _Spec(topn["measure"])))
        if rs.get("rs") and rs.get("columns"):
            rows = self._result_set(ins, rs, dims, specs, filters, slicer, notes, topn)
        elif ins.get("base_fields"):
            if topn:
                raise NotRun("a Top N filter on a Base Field per measure insight is not emulated")
            rows = self._per_measure(ins, dims, specs, filters, slicer, notes)
        else:
            if not base:
                raise NotRun("no base table")
            forms = [self.measure_formula(ins, s) for s in specs]
            rows = self._query(base, dims, forms, filters, slicer, notes, topn=topn)
        return header, rows, notes

    def _per_measure(self, ins, dims, specs, filters, slicer, notes):
        fields = {b["measure"]: b["fact"] for b in ins["base_fields"]}
        merged: dict[tuple, list] = {}
        for k, s in enumerate(specs):
            base = fields.get(s.name) or ins.get("base_table") or ""
            form = self.measure_formula(ins, s)
            if not base:
                rows = self._query(None, [], [form], [], None, notes)
                for v in merged.values():
                    v[k] = rows[0][0] if rows else None
                continue
            for r in self._query(base, dims, [form], filters, slicer, notes):
                merged.setdefault(tuple(r[:len(dims)]), [None] * len(specs))[k] = r[-1]
        return [key + tuple(v) for key, v in merged.items()]

    def _where(self, q, filters, slicer, notes, what) -> list[str]:
        where = [q.filter(f) for f in filters]
        if slicer:
            w = q.slicer(slicer)
            if w is None:
                note = (f"dashboard filter {slicer['table']}[{slicer['column']}] does not reach {what}: ignored, "
                        f"as in Incorta")
                if note not in notes:
                    notes.append(note)
            else:
                where.append(w)
        return where

    def _query(self, base, dims, forms, filters, slicer, notes, topn=None):
        q = _Query(self, base)
        groups = [q.dim(t, c) for t, c in dims]
        comp = Compiler(q.ref, groups)
        try:
            exprs = [comp(parse(f)) for f in forms]
        except AgoFound:
            if topn:
                raise NotRun("a Top N filter next to ago() is not emulated") from None
            return self._query_ago(base, dims, forms, filters, slicer, notes)
        where = self._where(q, filters, slicer, notes, base)
        if topn:
            where.append(self._topn(q, comp, topn, where))
        sql = q.sql(groups, exprs, where)
        return [tuple(r) for r in self.con.execute(sql).fetchall()]

    def _topn(self, q, comp, topn, where) -> str:
        """The rows of the Top N filter's column whose order measure ranks within N (ties kept, as TOPN keeps them;
        blank values never rank), under the same filters."""
        col = q.dim(topn["table"], topn["column"]) if q.rs is None else q.rs_col(self.col(topn["table"],
                                                                                        topn["column"]))
        order = comp(parse(topn["formula"]))
        sub = q.sql([col], [order], list(where))
        direction = "DESC" if topn.get("desc", True) else "ASC"
        return (f"{col} IN (SELECT k0 FROM (SELECT k0, RANK() OVER (ORDER BY m0 {direction}) AS __r FROM ({sub}) "
                f"AS __t WHERE m0 IS NOT NULL) AS __u WHERE __r <= {int(topn['n'])})")

    def _query_ago(self, base, dims, forms, filters, slicer, notes):
        """A formula with ago(): the aggregates of the current period are columns of one grouped query (c), each
        ago() aggregate a column of the same query with the base's dates moved forward by the offset before the
        join to the date object (a<k>: the previous period lands on the current period's grouping values); the
        rows are every grouping value of either, joined on the grouping values."""
        qc = _Query(self, base)
        gc = [qc.dim(t, c) for t, c in dims]
        parts: list[str] = []
        agos: list[tuple] = []

        def part(sql):
            parts.append(sql)
            return f'c."p{len(parts) - 1}"'

        def ago(name, inner, args):
            agos.append((name, inner, args))
            return f'a{len(agos) - 1}."v"'
        finals = [Compiler(qc.ref, gc, part_hook=part, ago_hook=ago)(parse(f)) for f in forms]
        keys = [f"k{i}" for i in range(len(dims))]
        cur = qc.sql(gc, parts, self._where(qc, filters, slicer, notes, base),
                     names=keys + [f"p{j}" for j in range(len(parts))]) if parts else None
        prevs = []
        for name, inner, args in agos:
            if len(args) < 2 or args[0][0] != "ref" or args[1][0] != "num":
                raise NotRun("ago() not emulated (date column, offset, date part expected)")
            ref = args[0][1]
            unit = (args[2][1] if len(args) > 2 and args[2][0] == "str" else "MONTH").upper()
            if unit not in ("DAY", "WEEK", "MONTH", "QUARTER", "YEAR"):
                raise NotRun(f"ago() date part {unit} is not emulated")
            qs = _Query(self, base, shift=(".".join(ref[:-1]), ref[-1], int(float(args[1][1])), unit))
            gs = [qs.dim(t, c) for t, c in dims]
            body = Compiler(qs.ref, gs)(inner)
            agg = f"COUNT(DISTINCT {body})" if name == "distinct" else f"{AGG[name]}({body})"
            where = self._where(qs, filters, slicer, notes, base)
            if not qs.shifted:
                raise NotRun("ago() without a grouping or filter on its date object is not emulated")
            prevs.append(qs.sql(gs, [agg], where, names=keys + ["v"]))
        srcs = ([("c", cur)] if cur else []) + [(f"a{k}", sql) for k, sql in enumerate(prevs)]
        if not keys:
            frm = " CROSS JOIN ".join(f"({sql}) AS {al}" for al, sql in srcs)
            return [tuple(r) for r in self.con.execute(f"SELECT {', '.join(finals)} FROM {frm}").fetchall()]
        kk = ", ".join(keys)
        union = " UNION ".join(f"SELECT {kk} FROM ({sql}) AS u{n}" for n, (_, sql) in enumerate(srcs))
        joins = " ".join(f"LEFT JOIN ({sql}) AS {al} ON " + " AND ".join(f"{al}.{k} IS NOT DISTINCT FROM kk.{k}"
                                                                          for k in keys) for al, sql in srcs)
        sel = ", ".join([f"kk.{k}" for k in keys] + finals)
        return [tuple(r) for r in self.con.execute(f"SELECT {sel} FROM ({union}) AS kk {joins}").fetchall()]

    def _result_set(self, ins, rs, dims, specs, filters, slicer, notes, topn=None):
        base = ins.get("base_table") or ""
        removed = {tuple(x) for x in rs.get("removed") or []}
        group = [tuple(x) for x in rs.get("result_set_group") or []]
        q = _Query(self, base)
        g = [q.dim(t, c) for t, c in group]
        comp = Compiler(q.ref, g)
        cols = [(c["column"], comp(parse(c["formula"]))) for c in rs["columns"]]
        where = [q.filter(f) for f in filters]
        inner_slicer = slicer and (slicer["table"], slicer["column"]) not in removed
        if inner_slicer:
            w = q.slicer(slicer)
            if w is None:
                notes.append(f"dashboard filter {slicer['table']}[{slicer['column']}] does not reach the result set: "
                             f"ignored, as in Incorta")
            else:
                where.append(w)
        gnames = [self.col(t, c) for t, c in group]
        cte = q.sql(g, [e for _, e in cols], where, names=gnames + [n for n, _ in cols])
        outer = _Query(self, None, rs=(rs["rs"], cte, gnames))
        og = [outer.rs_col(self.col(t, c)) for t, c in dims]
        oc = Compiler(outer.ref, og)
        exprs = [oc(parse(self.measure_formula(ins, s))) for s in specs]
        ow = []
        if slicer and not inner_slicer:
            if rs.get("filters_nowhere"):
                notes.append(f"dashboard filter {slicer['table']}[{slicer['column']}] applied nowhere (the card shows "
                             f"totals only), as the plan says")
            else:
                col = self.col(slicer["table"], slicer["column"])
                ow.append(equals(outer.rs_col(col), slicer["value"]))
        if topn:
            ow.append(self._topn(outer, oc, topn, ow))
        return [tuple(r) for r in self.con.execute(outer.sql(og, exprs, ow)).fetchall()]


class _Spec:
    """A measure known by name only (the order measure of a Top N filter)."""

    def __init__(self, name: str):
        self.name, self.ir = name, None


class _Query:
    """FROM <base> b LEFT JOIN the parents it reaches (child -> parent), or FROM a result set CTE."""

    def __init__(self, em: Emulator, base: str | None, rs=None, shift=None):
        """shift = (date object, date column, offset, part): the join to that object reads the child's date moved
        forward by the offset (ago())."""
        self.em, self.base, self.rs, self.shift = em, base, rs, shift
        self.joins: list[str] = []
        self.alias: dict[tuple, str] = {(): "b"}
        self.shifted = False

    # objects reachable from the base: BFS over the build's joins
    def path(self, obj: str):
        if self.base is None:
            return None
        if obj.lower() == self.base.lower():
            return ()
        seen, todo = {self.base.lower()}, [(self.base, ())]
        while todo:
            cur, p = todo.pop(0)
            for parent, cc, pc in self.em.up.get(cur, []):
                if parent.lower() in seen:
                    continue
                q = p + ((parent, tuple(cc), tuple(pc)),)
                if parent.lower() == obj.lower():
                    return q
                seen.add(parent.lower())
                todo.append((parent, q))
        return None

    def at(self, p) -> str:
        for k in range(1, len(p) + 1):
            if p[:k] not in self.alias:
                a = f"j{len(self.alias)}"
                prev = self.alias[p[:k - 1]]
                parent, cc, pc = p[k - 1]
                on = " AND ".join(self._on(prev, x, a, parent, y) for x, y in zip(cc, pc))
                self.joins.append(f"LEFT JOIN {qname(parent)} AS {a} ON {on}")
                self.alias[p[:k]] = a
        return self.alias[p]

    def _on(self, prev: str, x: str, a: str, parent: str, y: str) -> str:
        sh = self.shift
        if sh and parent.lower() == sh[0].lower() and y.lower() == sh[1].lower():
            self.shifted = True
            return (f'CAST(CAST({prev}."{x}" AS DATE) + INTERVAL ({sh[2]}) {sh[3]} AS DATE) = '
                    f'CAST({a}."{y}" AS DATE)')
        return f'{prev}."{x}" = {a}."{y}"'

    def column(self, obj: str, col: str) -> str | None:
        p = self.path(obj)
        return None if p is None else f'{self.at(p)}."{col}"'

    def rs_col(self, col: str) -> str:
        if col not in self.rs[2]:
            raise NotRun(f"{col} is not a column of the result set {self.rs[0]}")
        return f'r."{col}"'

    def ref(self, parts: tuple):
        if self.rs is not None:
            if len(parts) == 2 and parts[0].lower() == self.rs[0].lower():
                return f'r."{parts[1]}"'
            raise NotRun(f"{'.'.join(parts)} is not on the result set {self.rs[0]}")
        if len(parts) < 3:
            raise NotRun(f"reference {'.'.join(parts)} not resolved")
        sch, obj, col = parts[0], ".".join(parts[1:-1]), parts[-1]
        if sch != self.em.schema and sch.lower() == self.em.bs.lower():
            r = self.em.bsrows.get((obj.lower(), col.lower()))
            if r is None:
                raise NotRun(f"business view column {'.'.join(parts)} not found")
            if r.get("formula") and str(r.get("kind", "")).lower() != "column":
                return parse(r["formula"])
            src = r.get("source") or ""
            if src.count(".") < 2:
                raise NotRun(f"business view column {'.'.join(parts)} has no source column")
            return self.ref(tuple(src.split(".")))
        out = self.column(f"{sch}.{obj}", col)
        if out is None:
            raise NotRun(f"{sch}.{obj} is not reachable from {self.base}")
        return out

    def dim(self, t: str, c: str) -> str:
        if self.rs is not None:
            return self.rs_col(self.em.col(t, c))
        em, col = self.em, self.em.col(t, c)
        base_mv = em.mvs.get((self.base or "").split(".")[-1]) or {}
        cands = []
        stack = base_mv.get("stack")
        if stack and stack["colmap"].get(f"{t}[{c}]"):
            cands.append((self.base, stack["colmap"][f"{t}[{c}]"]))
        elif col in (base_mv.get("columns") or []):
            cands.append((self.base, col))
        cands += [(em.obj(t), col), (f"{em.schema}.{ident(t)}_{ident(c)}_Filter_MV", col)]
        for obj, cc in cands:
            out = self.column(obj, cc)
            if out is not None:
                return out
        raise NotRun(f"grouping column {t}[{c}] is not reachable from {self.base}")

    def filter(self, f) -> str:
        """A visual / page / report filter (planner IR) as DuckDB SQL; Power BI keeps blanks under NOT."""
        def c(n) -> str:
            if isinstance(n, Col):
                return self.dim(n.table, n.column)
            if isinstance(n, Lit):
                return literal(n.value)
            if isinstance(n, Null):
                return "NULL"
            if isinstance(n, Bin) and n.op in ("AND", "OR"):
                return f"({c(n.left)} {n.op} {c(n.right)})"
            if isinstance(n, Bin) and n.op in CMP:
                return f"({c(n.left)} {CMP[n.op]} {c(n.right)})"
            if isinstance(n, InList):
                return f"({c(n.x)} IN ({', '.join(c(v) for v in n.values)}))"
            if isinstance(n, IsNull):
                return f"({c(n.x)} IS NULL)"
            if isinstance(n, Un) and n.op == "NOT":
                return f"(NOT COALESCE({c(n.x)}, FALSE))"
            if isinstance(n, Fn) and n.name == "TIMESTAMP_LIT" and isinstance(n.args[0], Lit):
                return f"TIMESTAMP {sql_str(n.args[0].value)}"
            if isinstance(n, Fn) and n.name in LIKE:
                return f"(CAST({c(n.args[0])} AS VARCHAR) ILIKE {LIKE[n.name].format(c(n.args[1]))})"
            raise NotRun(f"filter not emulated ({f.text})")
        return c(f.ir)

    def slicer(self, s: dict) -> str | None:
        """WHERE on the dashboard filter's column when its object is reachable from the base, else None."""
        field = s.get("field") or ""
        parts = tuple(field.split("."))
        try:
            col = self.ref(parts) if len(parts) >= 3 else None
        except NotRun:
            col = None
        if col is None or isinstance(col, tuple):
            try:
                col = self.dim(s["table"], s["column"])
            except NotRun:
                return None
        return equals(col, s["value"])

    def sql(self, groups, exprs, where, names=None) -> str:
        names = names or [f"k{i}" for i in range(len(groups))] + [f"m{i}" for i in range(len(exprs))]
        sel = ", ".join(f'{e} AS "{n}"' for e, n in zip(list(groups) + list(exprs), names)) or "1"
        if self.rs is not None:
            frm = f"({self.rs[1]}) AS r"
        elif self.base is None:
            frm = "(SELECT 1) AS b"
        else:
            frm = f"{qname(self.base)} AS b " + " ".join(self.joins)
        out = f"SELECT {sel} FROM {frm}"
        if where:
            out += " WHERE " + " AND ".join(f"({w})" for w in where)
        if groups:
            out += " GROUP BY " + ", ".join(groups)
        return out
