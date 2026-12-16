"""Incorta formula subset -> DuckDB SQL, for the formulas the planner writes (insight, business view and result
set formulas): sum / count / avg / min / max / distinct, if / and / or / not / isNull, strlen / trim / year,
arithmetic and comparisons, groupBy() (a window over the grouping columns it keeps), rank / denseRank(groupBy(...),
orderBy(x, asc)). Anything else (ago, toDate, lookup, a text placeholder) raises NotRun with the reason."""
from __future__ import annotations

import re

from ...validation.compare import NotRun  # noqa: F401 - raised here, caught by the neutral reconcile


class AgoFound(Exception):
    """An aggregate with ago(): the caller compiles the formula again in parts mode (see Compiler)."""


_TOKEN = re.compile(r'\s*(?:(?P<num>\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)|(?P<str>"(?:[^"\\]|\\.)*")'
                    r'|(?P<id>[^\W\d]\w*(?:\.\w+)*)|(?P<op><=|>=|!=|<>|[-+*/=<>(),]))')


def tokens(text: str) -> list[tuple]:
    out, pos = [], 0
    text = text.strip()
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        if not m or m.end() == pos:
            raise NotRun(f"formula not emulated (unexpected text at {text[pos:pos + 20]!r})")
        pos = m.end()
        kind = m.lastgroup
        out.append((kind, m.group(kind)))
    return out


class _Parser:
    def __init__(self, text: str):
        self.t, self.i = tokens(text), 0

    def peek(self):
        return self.t[self.i] if self.i < len(self.t) else (None, None)

    def take(self, value=None):
        tok = self.peek()
        if tok[0] is None or (value is not None and tok[1] != value):
            raise NotRun(f"formula not emulated (expected {value or 'more'})")
        self.i += 1
        return tok

    def parse(self):
        node = self.cmp()
        if self.i != len(self.t):
            raise NotRun(f"formula not emulated (extra text {self.t[self.i][1]!r})")
        return node

    def cmp(self):
        left = self.add()
        if self.peek()[1] in ("=", "!=", "<>", "<", ">", "<=", ">="):
            op = self.take()[1]
            return ("bin", op, left, self.add())
        return left

    def add(self):
        node = self.mul()
        while self.peek()[1] in ("+", "-"):
            node = ("bin", self.take()[1], node, self.mul())
        return node

    def mul(self):
        node = self.unary()
        while self.peek()[1] in ("*", "/"):
            node = ("bin", self.take()[1], node, self.unary())
        return node

    def unary(self):
        if self.peek()[1] == "-":
            self.take()
            return ("neg", self.unary())
        return self.primary()

    def primary(self):
        kind, val = self.take()
        if kind == "num":
            return ("num", val)
        if kind == "str":
            return ("str", re.sub(r"\\(.)", r"\1", val[1:-1]))
        if kind == "op" and val == "(":
            node = self.cmp()
            self.take(")")
            return node
        if kind == "id":
            low = val.lower()
            if self.peek()[1] == "(":
                self.take("(")
                args = []
                if self.peek()[1] != ")":
                    args.append(self.cmp())
                    while self.peek()[1] == ",":
                        self.take(",")
                        args.append(self.cmp())
                self.take(")")
                return ("call", low, args)
            if low == "null":
                return ("null",)
            if low in ("true", "false"):
                return ("bool", low == "true")
            return ("ref", tuple(val.split(".")))
        raise NotRun(f"formula not emulated (unexpected {val!r})")


def parse(text: str):
    if not text or not text.strip():
        raise NotRun("no Incorta formula")
    return _Parser(text).parse()


def sql_str(v: str) -> str:
    return "'" + str(v).replace("'", "''") + "'"


AGG = {"sum": "SUM", "count": "COUNT", "avg": "AVG", "min": "MIN", "max": "MAX"}
SCALAR = {"strlen": "LENGTH", "trim": "TRIM", "year": "YEAR", "month": "MONTH", "day": "DAY", "abs": "ABS",
          "upper": "UPPER", "lower": "LOWER", "round": "ROUND", "floor": "FLOOR", "ceil": "CEIL",
          "concat": "CONCAT", "sqrt": "SQRT", "power": "POWER", "coalesce": "COALESCE"}
CMP = {"=": "=", "!=": "<>", "<>": "<>", "<": "<", ">": ">", "<=": "<=", ">=": ">="}


class Compiler:
    """Compile a parsed formula in a query context: `ref(parts)` gives the SQL of a column (or a parsed formula to
    expand, for a business view measure); `groups` are the query's grouping expressions (groupBy() keeps some)."""

    def __init__(self, ref, groups: list[str], part_hook=None, ago_hook=None):
        """part_hook(sql) / ago_hook(agg name, inner node, ago args): parts mode, for formulas with ago(): every
        aggregate becomes a column of a grouped query (part_hook returns the reference to it) and every aggregate
        with ago() a column of the shifted query (ago_hook)."""
        self.ref, self.groups = ref, groups
        self.part_hook, self.ago_hook = part_hook, ago_hook
        self.depth = 0

    def __call__(self, node) -> str:
        return self.c(node)

    def c(self, n) -> str:
        k = n[0]
        if k == "num":
            return n[1]
        if k == "str":
            return sql_str(n[1])
        if k == "null":
            return "NULL"
        if k == "bool":
            return "TRUE" if n[1] else "FALSE"
        if k == "ref":
            r = self.ref(n[1])
            if isinstance(r, tuple):                       # a business view formula: expand it
                self.depth += 1
                if self.depth > 20:
                    raise NotRun("business view formulas refer to each other in a loop")
                try:
                    return f"({self.c(r)})"
                finally:
                    self.depth -= 1
            return r
        if k == "neg":
            return f"(-{self.c(n[1])})"
        if k == "bin":
            op, a, b = n[1], self.c(n[2]), self.c(n[3])
            if op in CMP:
                return f"({a} {CMP[op]} {b})"
            if op == "/":
                return f"({a} / NULLIF({b}, 0))"
            return f"({a} {op} {b})"
        if k == "call":
            return self.call(n[1], n[2])
        raise NotRun(f"formula not emulated ({k})")

    def _partition(self, node) -> str:
        if not (node[0] == "call" and node[1] == "groupby"):
            what = f"{node[1]}()" if node[0] == "call" else "a second argument"
            raise NotRun(f"{what} in an aggregate is not emulated (only groupBy())")
        cols = [self.c(a) for a in node[2]]
        for x in cols:
            if x not in self.groups:
                raise NotRun("groupBy() keeps a column that is not a grouping column of the insight")
        return f"PARTITION BY {', '.join(cols)}" if cols else ""

    def call(self, name: str, args: list) -> str:
        a = args
        if name in ("and", "or"):
            return "(" + f" {name.upper()} ".join(self.c(x) for x in a) + ")"
        if name == "not":
            return f"(NOT {self.c(a[0])})"
        if name == "isnull":
            return f"({self.c(a[0])} IS NULL)"
        if name == "if":
            other = self.c(a[2]) if len(a) > 2 else "NULL"
            return f"(CASE WHEN {self.c(a[0])} THEN {self.c(a[1])} ELSE {other} END)"
        if name in AGG or name == "distinct":
            if len(a) == 2 and a[1][0] == "call" and a[1][1] == "ago":
                if self.ago_hook is None:
                    raise AgoFound()
                return self.ago_hook(name, a[0], a[1][2])
            inner = f"COUNT(DISTINCT {self.c(a[0])})" if name == "distinct" else f"{AGG[name]}({self.c(a[0])})"
            if len(a) == 1:
                return self.part_hook(inner) if self.part_hook else inner
            if self.part_hook:
                raise NotRun("groupBy() next to ago() is not emulated")
            if name in ("distinct", "avg"):
                raise NotRun(f"{name}() with groupBy() is not emulated")
            outer = {"count": "SUM"}.get(name, AGG[name])
            return f"{outer}({inner}) OVER ({self._partition(a[1])})"
        if name in ("rank", "denserank"):
            if self.part_hook:
                raise NotRun("rank next to ago() is not emulated")
            if len(a) != 2 or a[1][0] != "call" or a[1][1] != "orderby":
                raise NotRun(f"{name}() not emulated (groupBy, orderBy expected)")
            order = a[1][2]
            asc = len(order) > 1 and order[1] == ("bool", True)
            fn = "RANK" if name == "rank" else "DENSE_RANK"
            part = self._partition(a[0])
            return f"{fn}() OVER ({part} ORDER BY {self.c(order[0])} {'ASC' if asc else 'DESC'} NULLS LAST)"
        if name in SCALAR:
            return f"{SCALAR[name]}({', '.join(self.c(x) for x in a)})"
        raise NotRun(f"{name}() is not emulated")
