"""The Power Query query graph: which queries a query reads, a database navigation that picks several tables split
into one query per table, the dependency order, and one unique object name per query.

Neutral (source side): no target imports. The names come from a `namer(query, position) -> name` callable that the
target passes (its naming rule); a repeated name (case-insensitive) gets _2, _3, ...
"""
from __future__ import annotations

import logging

from .mlang import MSyntaxError, parse_m

log = logging.getLogger(__name__)

# connectors whose result is a navigation table (database -> schema -> table)
NAV_FNS = {"Odbc.DataSource", "Sql.Database", "Sql.Databases", "Oracle.Database", "PostgreSQL.Database",
           "MySQL.Database", "Snowflake.Databases"}


def query_refs(name: str, code: str, all_queries, ast=None) -> list[str]:
    """Queries a query reads (by identifier), excluding its own step names."""
    try:
        ast = ast or parse_m(code)
    except MSyntaxError:
        return []
    local = {b[0] for b in ast[1]} if ast[0] == "let" else set()
    found = []

    def walk(n):
        if isinstance(n, tuple) and n:
            if n[0] == "call" and n[1] == ("id", "Table.ColumnNames") and n[2] and n[2][0][0] == "call":
                return                                 # column names of a sample file: not data
            if n[0] == "id" and n[1] in all_queries and n[1] != name and n[1] not in local and n[1] not in found:
                found.append(n[1])
            for x in n[1:]:
                walk(x)
        elif isinstance(n, list):
            for x in n:
                walk(x)
    walk(ast)
    return found


def split_navigation(name: str, code: str, queries) -> list:
    """A query that picks several tables of a database becomes one query per table plus the rest:
    [(new query, its M code, the rewritten AST of `name`)]; [] when there is at most one table."""
    try:
        ast = parse_m(code)
    except MSyntaxError:
        return []
    if ast[0] != "let":
        return []
    binds = dict(ast[1])
    text = lambda v: '"' + v.replace('"', '""') + '"'  # noqa: E731

    def nav(e, depth=0):
        """(M text of a navigation, its last selector) or None."""
        if depth > 12 or not isinstance(e, tuple):
            return None
        if e[0] == "id" and e[1] in binds:
            return nav(binds[e[1]], depth + 1)
        if e[0] == "call" and e[1][0] == "id" and e[1][1] in NAV_FNS and e[2] and all(
                a[0] in ("str", "record") for a in e[2]) and not any(
                a[0] == "record" and any(k == "Query" for k, _ in a[1]) for a in e[2]):
            return e[1][1] + "(" + ", ".join(text(a[1]) for a in e[2] if a[0] == "str") + ")", {}
        if e[0] == "field" and e[2] == "Data" and e[1] and e[1][0] == "item" and e[1][2][0] == "record":
            base = nav(e[1][1], depth + 1)
            sel = e[1][2][1]
            if base and all(v[0] == "str" for _, v in sel):
                rec = "[" + ", ".join(f'#"{k}"={text(v[1])}' if not k.isalnum() else f"{k}={text(v[1])}" for k, v in sel) + "]"
                return f"{base[0]}{{{rec}}}[Data]", {k: v[1] for k, v in sel}
        return None

    tables = {}
    for b, e in ast[1]:
        found = nav(e)
        if found and found[1] and (found[1].get("Kind") in ("Table", "View") or (found[1].get("Item") and "Kind" not in found[1])):
            tables[b] = found
    if len({t[0] for t in tables.values()}) < 2:
        return []

    def count(n, b):
        if isinstance(n, (tuple, list)):
            return (1 if tuple(n[:2]) == ("id", b) else 0) + sum(count(x, b) for x in n)
        return 0

    new, drop, replace = [], set(), {}
    for b, (path, sel) in tables.items():
        pick = [(s, e) for s, e in ast[1] if e[0] == "call" and e[1] == ("id", "Table.SelectColumns") and e[2][0] == ("id", b)
                and e[2][1][0] == "list" and all(x[0] == "str" for x in e[2][1][1])]
        if len(pick) != 1 or count(ast[1], b) + count(ast[2], b) != 1:
            return []                                  # the columns are not named: reported by the translator
        qn, n = f"{name} {sel.get('Item') or sel.get('Name')}", 2
        while qn in queries or any(qn == x[0] for x in new):
            qn, n = f"{name} {sel.get('Item') or sel.get('Name')} {n}", n + 1
        cols = "{" + ", ".join(text(x[1]) for x in pick[0][1][2][1][1]) + "}"
        new.append((qn, f"let\n    Source = {path},\n    Columns = Table.SelectColumns(Source, {cols})\nin\n    Columns"))
        drop.add(b)
        replace[pick[0][0]] = ("id", qn)
    out = ("let", [(b, replace.get(b, e)) for b, e in ast[1] if b not in drop], ast[2])
    return [(qn, part, out) for qn, part in new]


class QueryGraph:
    """The queries of a model (name -> M code) as a graph.

    queries: name -> M code, plus one query per table a multi-table navigation picks (split_navigation)
    asts:    queries rewritten by that split (name -> AST)
    refs:    name -> the queries it reads, in the order it reads them
    names:   name -> a unique object name, from namer(query, position) (default: the query name)
    """

    def __init__(self, queries: dict, namer=None):
        self.queries = dict(queries)
        self.asts: dict[str, tuple] = {}         # queries rewritten because they read several database tables
        for q, code in list(queries.items()):
            try:
                split = split_navigation(q, code, self.queries)
            except Exception:  # noqa: BLE001 - an unexpected shape stays one query: the translator reports it
                log.exception("splitting the database tables of %s failed", q)
                split = []
            for name, part, ast in split:
                self.queries[name] = part
                self.asts[q] = ast
        self.refs = {q: query_refs(q, code, self.queries, self.asts.get(q)) for q, code in self.queries.items()}
        namer = namer or (lambda q, i: q)
        self.names: dict[str, str] = {}
        taken: set[str] = set()
        for i, q in enumerate(self.queries, 1):
            first = namer(q, i)
            base, n = first, 2
            while base.lower() in taken:
                base, n = f"{first}_{n}", n + 1
            taken.add(base.lower())
            self.names[q] = base

    # ---- graph
    def order(self) -> list[str]:
        seen, out = set(), []

        def visit(q, stack=()):
            if q in seen or q in stack:
                return
            for r in self.refs.get(q, []):
                visit(r, stack + (q,))
            seen.add(q)
            out.append(q)
        for q in self.queries:
            visit(q)
        return out

    def upstream(self, names) -> list[str]:
        """The queries the given ones read, directly or through other queries (not including them)."""
        out, todo = [], list(names)
        while todo:
            q = todo.pop()
            for r in self.refs.get(q, []):
                if r not in out and r not in names:
                    out.append(r)
                    todo.append(r)
        return [q for q in self.order() if q in out]

    def downstream(self, q: str) -> list[str]:
        return [x for x, rs in self.refs.items() if q in rs]

    def depth(self, q: str, _memo=None) -> int:
        _memo = {} if _memo is None else _memo
        if q not in _memo:
            _memo[q] = 0 if not self.refs.get(q) else 1 + max(self.depth(r, _memo) for r in self.refs[q])
        return _memo[q]
