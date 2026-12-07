"""Optional data checks on the data saved inside the PBIX (import mode only):

* profile: rows, distinct values, nulls, min/max per column of the tables the report uses;
* relationship checks: fact keys missing from a dimension, dimension rows without facts;
* test run: every insight's reference SQL is regenerated for SQLite and executed on the saved data, so the
  workbook can show that each query runs and how many rows it returns.
"""
from __future__ import annotations

import datetime as dt
import re
import sqlite3
import time
from decimal import Decimal

import numpy as np
import pandas as pd
import sqlglot
from sqlglot import exp

MAX_ROWS = 5_000_000          # tables above this are not loaded
QUERY_SECONDS = 20            # per insight query


def sql_tables(sql: str, model: dict, view_prefix: str = "vw_") -> set[str]:
    """The model tables a generated query reads (its vw_<table> names), nested CTEs and subqueries included: a
    measure can aggregate a second fact inside another measure, which the plan's agg_tables does not list."""
    from .querygen import Naming
    view = Naming(view_prefix).view
    names = set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", sql or ""))
    return {t["name"] for t in model.get("tables", []) if t.get("name") and view(t["name"]) in names}


def used_tables(model: dict, plans: list[dict], view_prefix: str = "vw_") -> set[str]:
    out = set()
    for p in plans:
        out |= set(p.get("agg_tables") or [])
        out |= sql_tables(p.get("sql") or "", model, view_prefix)
        for d in p.get("dims", []):
            out.add(d.table)
        for f in p.get("filters", []):
            out.add(f.table)
    for r in model.get("relationships", []):
        if not r.get("auto_date"):
            out |= {r["from_table"], r["to_table"]}
    return out


def load_frames(model: dict, tables: set[str], progress=None) -> tuple[dict, list[dict]]:
    handle = model.get("_handle")
    frames, info = {}, []
    if handle is None:
        return frames, info
    for t in model.get("tables", []):
        if t.get("auto_date") or t["name"] not in tables:
            continue
        if (t.get("row_count") or 0) > MAX_ROWS:
            info.append({"table": t["name"], "rows": t.get("row_count"), "note": f"not loaded (over {MAX_ROWS:,} rows)"})
            continue
        if progress:
            progress(f"Reading {t['name']} data")
        try:
            frames[t["name"]] = handle.get_table(t["name"])
            info.append({"table": t["name"], "rows": len(frames[t["name"]]), "note": ""})
        except Exception as ex:  # noqa: BLE001
            info.append({"table": t["name"], "rows": t.get("row_count"), "note": f"could not read: {ex}"})
    return frames, info


def _is_binary(s) -> bool:
    if s.dtype != object:
        return False
    first = s.dropna().head(1)
    return len(first) > 0 and isinstance(first.iloc[0], (bytes, bytearray, memoryview))


def profile_frames(frames: dict, model: dict) -> dict:
    columns, findings = [], []
    for name, df in frames.items():
        for c in df.columns:
            s = df[c]
            if _is_binary(s):
                columns.append({"table": name, "column": c, "distinct": None, "nulls": int(s.isna().sum()),
                                "min": "(binary)", "max": ""})
                continue
            row = {"table": name, "column": c, "distinct": int(s.nunique(dropna=True)), "nulls": int(s.isna().sum()),
                   "min": None, "max": None}
            try:
                nn = s.dropna()
                if len(nn):
                    row["min"], row["max"] = str(nn.min()), str(nn.max())
            except Exception:  # noqa: BLE001 - mixed types
                pass
            columns.append(row)
    for r in model.get("relationships", []):
        if r.get("auto_date") or r["from_table"] not in frames or r["to_table"] not in frames:
            continue
        many, one = frames[r["from_table"]], frames[r["to_table"]]
        if r["from_column"] not in many or r["to_column"] not in one:
            continue
        fk = set(many[r["from_column"]].dropna().astype(str))
        pk = set(one[r["to_column"]].dropna().astype(str))
        orphans, unused = fk - pk, pk - fk
        if orphans:
            findings.append({"severity": "Medium", "area": "Data", "finding": "Fact keys missing from a dimension",
                             "detail": f"{len(orphans):,} {r['from_table']}[{r['from_column']}] values have no "
                                       f"{r['to_table']} row (Power BI shows them as (Blank)).",
                             "recommendation": "Use LEFT JOINs (the reference SQL does) and decide how to label blanks."})
        if unused and len(unused) < len(pk):
            findings.append({"severity": "Info", "area": "Data", "finding": "Dimension rows without facts",
                             "table": r["to_table"],
                             "detail": f"{len(unused):,} of {len(pk):,} {r['to_table']} rows have no "
                                       f"{r['from_table']} rows; they still count in {r['to_table']}-based measures.",
                             "recommendation": "Keep this in mind when reconciling counts and per-unit measures."})
    return {"columns": columns, "findings": findings}


SQLITE_DATE = "%Y-%m-%d %H:%M:%S"            # how the test run keeps dates (add_date_functions reads this text)


def _native(v) -> bool:
    """Can SQLite bind this value as it is?"""
    return v is None or isinstance(v, (str, int, float, bytes))


def _bindable(v):
    """A value SQLite can bind: a fixed decimal (Decimal) as a float, a numpy scalar as its Python value, a date as
    the test run's date text, a missing value as NULL, anything else as its text."""
    if _native(v):
        return v
    if isinstance(v, Decimal):
        return float(v)
    if v is pd.NaT or v is pd.NA:
        return None
    if isinstance(v, (dt.datetime, dt.date)):
        return v.strftime(SQLITE_DATE)
    if isinstance(v, np.generic):
        return _bindable(v.item())
    return str(v)


def _sqlite_frame(df) -> tuple:
    """The test run's SQLite copy of a saved table (the profile keeps the original values): dates as text, binary
    columns as NULL, values SQLite cannot bind made bindable (_bindable). Two column names that differ only in case
    are one name in SQLite: the first is kept. -> (frame, [(kept name, left-out name)])."""
    keep, seen, clashes = [], {}, []
    for i, c in enumerate(df.columns):
        key = str(c).casefold()
        if key in seen:
            clashes.append((str(seen[key]), str(c)))
            continue
        seen[key] = c
        keep.append(i)
    out = df.iloc[:, keep].copy()
    for c in out.columns:
        s = out[c]
        if str(s.dtype).startswith("datetime"):
            out[c] = s.dt.strftime(SQLITE_DATE)
        elif _is_binary(s):
            out[c] = None            # images etc. are not needed to test the queries
        elif s.dtype == object and not s.map(_native).all():
            out[c] = s.map(_bindable)
    return out, clashes


def _sql_names(sql: str) -> set[str]:
    """The column names a query reads, case-folded (every identifier when sqlglot cannot parse it: more insights
    Not run, never a wrong result)."""
    try:
        return {c.name.casefold() for c in sqlglot.parse_one(sql, read="sqlite").find_all(exp.Column)}
    except Exception:  # noqa: BLE001
        return {x.casefold() for groups in re.findall(r'"([^"]+)"|`([^`]+)`|\[([^\]]+)\]|(\w+)', sql)
                for x in groups if x}


def add_date_functions(con):
    """Date functions the generated SQL uses and SQLite lacks (dates are kept as 'YYYY-MM-DD hh:mm:ss' text)."""
    import calendar
    import datetime as dt

    def parse(v):
        return None if v is None else dt.datetime.fromisoformat(str(v)[:19])

    def text(d):
        return d.strftime("%Y-%m-%d %H:%M:%S")

    def part(name):
        return lambda v: None if v is None else getattr(parse(v), name)

    def date(y, m, d):
        if y is None or m is None or d is None:
            return None
        base = dt.datetime(int(y) + (int(m) - 1) // 12, (int(m) - 1) % 12 + 1, 1)       # DAX DATE rolls over
        return text(base + dt.timedelta(days=int(d) - 1))

    def edate(v, n):
        if v is None or n is None:
            return None
        d = parse(v)
        k = d.year * 12 + d.month - 1 + int(n)
        return text(d.replace(year=k // 12, month=k % 12 + 1, day=min(d.day, calendar.monthrange(k // 12, k % 12 + 1)[1])))

    def eomonth(v, n=0):
        e = edate(v, n)
        if e is None:
            return None
        d = parse(e)
        return text(dt.datetime(d.year, d.month, calendar.monthrange(d.year, d.month)[1]))

    def ptd_start(v, unit, year_end):
        """The first day of v's period (period to date, sqlrender.ptd_start_expr): YEAR / QUARTER / MONTH, or with a
        year-end "m/d" the day after the last year-end on or before v."""
        if v is None:
            return None
        d = parse(v)
        if year_end:
            m, day = (int(x) for x in str(year_end).split("/"))
            y = d.year if (d.month, d.day) > (m, day) else d.year - 1
            return text(dt.datetime(y, m, day) + dt.timedelta(days=1))
        month = {"YEAR": 1, "QUARTER": 3 * ((d.month - 1) // 3) + 1}.get(str(unit).upper(), d.month)
        return text(dt.datetime(d.year, month, 1))

    for name in ("YEAR", "MONTH", "DAY"):
        con.create_function(name, 1, part(name.lower()), deterministic=True)
    con.create_function("PTD_START", 3, ptd_start, deterministic=True)
    con.create_function("DATE_FROM_PARTS", 3, date, deterministic=True)
    con.create_function("EDATE", 2, edate, deterministic=True)
    con.create_function("EOMONTH", 2, eomonth, deterministic=True)
    con.create_function("ADD_MONTHS", 2, edate, deterministic=True)            # Spark's names (library sql period_back)
    con.create_function("LAST_DAY", 1, lambda v: eomonth(v, 0), deterministic=True)


def _index_join_keys(con, model: dict, frames: dict, view) -> None:
    """One index per relationship column, built once: without it SQLite builds a temporary index on the join key of
    every query again (a fact of millions of rows then takes longer than QUERY_SECONDS per query)."""
    done = set()
    for r in model.get("relationships") or []:
        for t, c in ((r.get("from_table"), r.get("from_column")), (r.get("to_table"), r.get("to_column"))):
            if t not in frames or c not in frames[t].columns or (t, c) in done:
                continue
            done.add((t, c))
            q = lambda s: '"' + str(s).replace('"', '""') + '"'  # noqa: E731
            try:
                con.execute(f"CREATE INDEX {q(f'ix_{len(done)}')} ON {q(view(t))} ({q(c)})")
            except sqlite3.Error:                     # an index is only a speed-up: never a failed test run
                pass


def error_text(ex: BaseException) -> str:
    """The exception class and the first line of its message (pandas wraps a sqlite3 error: the cause is told)."""
    ex = ex.__cause__ or ex
    first = (str(ex).strip().splitlines() or [""])[0][:200]
    return f"{type(ex).__name__}: {first}" if first else type(ex).__name__


def test_run(frames: dict, report: dict, model: dict, view_prefix: str = "vw_", progress=None, ids=(),
             load_notes: dict | None = None) -> dict:
    """Regenerate every insight query for SQLite and run it on the saved data. Never a stopped run: a failure of the
    SQLite plan makes every insight of `ids` Not run with the reason; a table SQLite cannot load is left out
    (load_notes[table] = "Not loaded: <error>") and the insights that read it are Not run. Two column names of a
    table that differ only in case: the SQLite copy keeps one, and SQLite matches names case-insensitively, so an
    insight that reads either name would read the kept column: Not run (load_notes says which column was left out)."""
    load_notes = {} if load_notes is None else load_notes
    try:
        from .planner import Planner
        planner = Planner(report, model, dialect="sqlite", view_prefix=view_prefix)
        plans = planner.plan_report()
    except Exception as ex:  # noqa: BLE001 - the SQLite plan failed: nothing to test-run
        why = f"the SQLite queries could not be planned ({error_text(ex)})"
        return {i: {"status": "Not run", "rows": None, "detail": why} for i in ids}
    con = sqlite3.connect(":memory:")
    add_date_functions(con)
    failed, clashes = {}, {}
    for name, df in frames.items():
        try:
            frame, clashes[name] = _sqlite_frame(df)
            frame.to_sql(planner.naming.view(name), con, index=False)
            if clashes[name]:
                load_notes[name] = "; ".join(f"column {b} left out (same name as {a} apart from case)"
                                             for a, b in clashes[name])
        except Exception as ex:  # noqa: BLE001 - pandas wraps the sqlite3 error in its own DatabaseError
            failed[name] = error_text(ex)
            load_notes[name] = f"Not loaded: {failed[name]}"
    frames = {k: v for k, v in frames.items() if k not in failed}
    _index_join_keys(con, model, frames, planner.naming.view)
    results = {}
    for p in plans:
        if p["approach"] == "Static" or not p.get("sql"):
            continue
        if progress:
            progress(f"Test-running {p['id']}")
        reads = set(p.get("agg_tables") or []) | {d.table for d in p["dims"]} | sql_tables(p["sql"], model, view_prefix)
        missing = [t for t in sorted(reads) if t not in frames]
        if missing:
            why = "; ".join(f"{t} ({failed[t]})" for t in missing if t in failed)
            results[p["id"]] = {"status": "Not run", "rows": None,
                                "detail": f"table(s) not loaded: {', '.join(missing)}" + (f": {why}" if why else "")}
            continue
        pairs = [(a, b) for t in sorted(reads) for a, b in clashes.get(t, [])]
        if pairs:
            names = _sql_names(p["sql"])
            hit = [f"{a} / {b}" for a, b in pairs if a.casefold() in names]
            if hit:
                results[p["id"]] = {"status": "Not run", "rows": None,
                                    "detail": f"column names differ only in case: {'; '.join(hit)}"}
                continue
        deadline = time.time() + QUERY_SECONDS
        con.set_progress_handler(lambda: 1 if time.time() > deadline else 0, 10_000)
        try:
            cur = con.execute(p["sql"])
            cols = [d[0] for d in cur.description or []]
            rows = cur.fetchall()
            preview = "; ".join(", ".join(f"{c}={_fmt(v)}" for c, v in zip(cols, r)) for r in rows[:3])
            if any("REVIEW:" in x for x in [p["sql"]]):
                preview = "PARTLY: the parts marked REVIEW in the SQL are NULL. " + preview
            results[p["id"]] = {"status": "Runs", "rows": len(rows), "columns": cols, "detail": preview}
        except Exception as ex:  # noqa: BLE001
            results[p["id"]] = {"status": "Error", "rows": None, "detail": str(ex)[:300]}
        finally:
            con.set_progress_handler(None, 0)
    con.close()
    return results


def _fmt(v):
    if isinstance(v, float):
        return f"{v:,.2f}"
    return str(v)


def data_checks(model: dict, report: dict, plans: list[dict], view_prefix: str = "vw_", progress=None) -> dict:
    if model.get("_handle") is None:
        return {"tables": [], "columns": [], "findings": [], "test_run": {},
                "note": "No data in this file (template or model-only), so nothing was profiled or test-run."}
    frames, info = load_frames(model, used_tables(model, plans, view_prefix), progress)
    prof = profile_frames(frames, model)
    notes = {}
    runs = test_run(frames, report, model, view_prefix, progress,
                    ids=[p["id"] for p in plans if p["approach"] != "Static" and p.get("sql")], load_notes=notes)
    for row in info:
        if row["table"] in notes:
            row["note"] = "; ".join(x for x in (row["note"], notes[row["table"]]) if x)
    return {"tables": info, "columns": prof["columns"], "findings": prof["findings"], "test_run": runs, "note": ""}
