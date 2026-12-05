"""Never-blank measures: a measure that still has a value for a member of dimension D with no fact rows (a rank, an
ALL() benchmark, a HASONEVALUE test, blank-as-0 arithmetic with one of those). Power BI lists every member of D for a
visual with such a measure; an Incorta insight based on the fact lists only the members with fact rows. The rule
writes one Decision Log entry per (fact, dimension) with the measures and insights it finds; a recorded choice (a)
turns the matching reconcile differences into "Accepted difference (D#)".
"""
from __future__ import annotations

from ..analyze.ir import (Agg, Bin, BlankArith, Case, Col, Fn, InList, IsNull, Lit, Null, Rank, SafeDiv, Scalar,
                          TimeShift, Total, Un, children, walk)

TOPIC = "{dim} rows without {fact} rows (never-blank measures)"
CMP = {"=", "==", "<>", "!=", "<", ">", "<=", ">=", "AND", "OR"}


def never_blank(n, dim: str, fixed: set, removal=None, grouping: set | None = None) -> bool | None:
    """True: n has a value for a member of `dim` without fact rows; False: it is blank there; None: unknown.
    `fixed` = the (table, column) pairs the visual fixes to one value (grouping columns, slicers), `grouping` the
    grouping columns among them; `removal(tables, columns, keep)` is RelGraph.removal (which filters a CALCULATE
    with ALL / REMOVEFILTERS clears). A Total is never blank only when it clears every fixed column of `dim`
    (ALLSELECTED clears the grouping, not the slicers); otherwise the member still filters it."""
    nb = lambda x: never_blank(x, dim, fixed, removal, grouping)  # noqa: E731
    if isinstance(n, Lit):
        return n.value is not None
    if isinstance(n, Null):
        return False
    if isinstance(n, (Scalar, Rank)):
        return True
    if isinstance(n, Total):
        return True if _clears(n, dim, fixed, removal, grouping or set()) else nb(n.expr)
    if isinstance(n, TimeShift):
        return None
    if isinstance(n, Agg):
        return n.table == dim
    if isinstance(n, Col):
        return None
    if isinstance(n, (IsNull, InList)):
        return True
    if isinstance(n, Un):
        return True if n.op == "NOT" else nb(n.x)
    if isinstance(n, BlankArith):
        a, b = nb(n.left), nb(n.right)
        return True if (a or b) else (None if None in (a, b) else False)
    if isinstance(n, Bin):
        if n.op in CMP:
            return True
        a, b = nb(n.left), nb(n.right)
        return False if False in (a, b) else (True if a and b else None)
    if isinstance(n, SafeDiv):
        num, den = nb(n.num), nb(n.den)
        if num is False:
            return False
        if den is False:
            return nb(n.alt) if n.alt is not None else False
        return True if num and den else None
    if isinstance(n, Case):
        for cond, val in n.whens:
            c = _cond(cond, dim, fixed)
            if c is True:
                return nb(val)
            if c is None:
                vals = [nb(v) for _, v in n.whens] + [nb(n.default) if n.default is not None else False]
                return True if all(v is True for v in vals) else (False if all(v is False for v in vals) else None)
        return nb(n.default) if n.default is not None else False
    if isinstance(n, Fn):
        vals = [nb(a) for a in n.args]
        if n.name.upper() in ("COALESCE", "IFBLANK"):
            return True if any(v is True for v in vals) else (False if all(v is False for v in vals) else None)
        return True if vals and all(v is True for v in vals) else (False if False in vals else None)
    return None


def _clears(t: Total, dim: str, fixed: set, removal, grouping: set) -> bool:
    cols = [(a, b) for a, b in fixed if a == dim]
    if not cols:
        return False
    if removal is None:
        rm = lambda a, b: "*" in t.tables or a in t.tables or any((c.table, c.column) == (a, b) for c in t.columns)  # noqa: E731
    else:
        rm = removal(t.tables, t.columns, t.keep)
    for a, b in cols:
        if str(t.kind).upper() == "ALLSELECTED" and (a, b) not in grouping:
            return False                          # ALLSELECTED keeps the slicer selection
        if not rm(a, b):
            return False
    return True


def ignores(n, dim: str, fixed: set, removal=None, grouping: set | None = None) -> bool:
    """Does the measure ignore the filters on `dim` (every aggregate of another table sits in a Total that clears
    them, or in a filter-independent Scalar)? Such a measure shows the same value whatever the member, so a member
    without fact rows makes no difference (a benchmark card)."""
    if isinstance(n, Scalar):
        return True
    if isinstance(n, Total) and _clears(n, dim, fixed, removal, grouping or set()):
        return True
    if isinstance(n, Agg) and n.table != dim:
        return False
    return all(ignores(c, dim, fixed, removal, grouping) for c in children(n))


def _cond(c, dim: str, fixed: set) -> bool | None:
    """The value of an IF condition for a member of `dim` without fact rows: HASONEVALUE (a distinct count of a fixed
    column of dim = 1) is true; anything else unknown."""
    if isinstance(c, Bin) and c.op in ("=", "==") and isinstance(c.right, Lit) and c.right.value == 1:
        a = c.left
        if isinstance(a, Agg) and a.distinct and isinstance(a.arg, Col) and (a.arg.table, a.arg.column) in fixed \
                and a.arg.table == dim:
            return True
    return None


def facts_of(ir, dim: str) -> set:
    return {a.table for a in walk(ir) if isinstance(a, Agg) and a.table != dim}


def rank_order(ir) -> object | None:
    return next((n.expr for n in walk(ir) if isinstance(n, Rank)), None)


def count_without(model: dict, fact: str, dim: str) -> int | None:
    """Rows of dim whose key has no fact row, from the rows saved in the .pbix (None when there are none)."""
    rel = next((r for r in model.get("relationships", []) if r.get("from_table") == fact
                and r.get("to_table") == dim and r.get("active", True)), None)
    if rel is None or model.get("_handle") is None:
        return None
    try:
        from ..analyze.profile import load_frames
        fr, _ = load_frames(model, {fact, dim})
        if fact not in fr or dim not in fr:
            return None
        keys = set(fr[fact][rel["from_column"]].dropna().astype(str))
        return int((~fr[dim][rel["to_column"]].dropna().astype(str).isin(keys)).sum())
    except Exception:  # noqa: BLE001 - the count is a bonus
        return None


def find(planner) -> list[dict]:
    """[{fact, dim, measures, insights, ranks: {rank measure: order measure}}] for the plan's insights."""
    found: dict[tuple, dict] = {}
    rows = {i["id"]: i for i in planner.insight_rows}
    slicers: dict[str, set] = {}
    for f in planner.filters:
        slicers.setdefault(f["tab"], set()).add((f["table"], f["column"]))
    for p in planner.plans:
        i = rows.get(p["id"])
        if i is None or i.get("_tab_mv") or p.get("visual_type") == "slicer":
            continue
        names = [m["name"] if isinstance(m, dict) else m for m in p.get("measures") or []]
        irs = {mn: planner._mir(mn) for mn in names}
        irs = {k: v for k, v in irs.items() if v is not None}
        if not irs:
            continue
        dims = {(d["table"], d["column"]) for d in p.get("dims") or []}
        cands = {t for t, _ in dims} or {t for t, _ in slicers.get(p.get("page"), set())}
        fixed = dims | slicers.get(p.get("page"), set())
        graph = planner.translator.graph
        for dim in sorted(cands):
            facts = set().union(*(facts_of(ir, dim) for ir in irs.values()))
            if len(facts) != 1:
                continue
            fact = next(iter(facts))
            if fact == dim or not planner._pbi_filters(dim, fact):
                continue
            if i.get("base_table") == f"{planner.names.schema}.{planner.names.object(dim)}":
                continue
            removal = graph.removal if graph is not None else None
            nbm = [mn for mn, ir in irs.items() if never_blank(ir, dim, fixed, removal, dims) is True]
            if not nbm or all(ignores(ir, dim, fixed, removal, dims) for ir in irs.values()):
                continue                          # no measure, or every measure ignores dim: no difference
            e = found.setdefault((fact, dim), {"fact": fact, "dim": dim, "measures": [], "insights": [],
                                               "ranks": {}, "cards": []})
            e["measures"] += [m for m in nbm if m not in e["measures"]]
            e["insights"].append(p["id"])
            if not dims:
                e["cards"].append(p["id"])
            for mn in nbm:
                order = rank_order(irs[mn])
                if order is not None:
                    e["ranks"][mn] = next((x for x, ir in irs.items() if ir == order and x != mn), "")
    return list(found.values())


def add_decisions(planner) -> list[dict]:
    """One Decision Log entry per (fact, dimension) the rule finds; each keeps `accepts` for the reconcile."""
    out = []
    for e in find(planner):
        fact, dim = e["fact"], e["dim"]
        n = count_without(planner.model, fact, dim)
        ms = ", ".join(f"[{m}]" for m in e["measures"])
        text = (f"Incorta lists only {dim} values with {fact} rows; Power BI also lists the "
                f"{f'{n:,} ' if n is not None else ''}{dim} rows without, because {ms} "
                f"{'are' if len(e['measures']) > 1 else 'is'} never blank.")
        orders = sorted({o for o in e["ranks"].values() if o})
        if e["ranks"]:
            text += (f" Ranks of rows with zero or negative {' / '.join(f'[{o}]' for o in orders) or 'ranked value'} "
                     f"differ for the same reason.")
        if e["cards"]:
            text += (f" Cards ({', '.join(e['cards'])}) show blank in Incorta when the slicers select only {dim} "
                     f"values without {fact} rows.")
        text += f" Insights: {', '.join(e['insights'])}."
        did = planner.decision(
            TOPIC.format(dim=dim, fact=fact), text,
            f"(a) accept and document; (b) build the result set on the {dim} list instead of {fact} to copy Power BI",
            "(a)", "never-blank rule: these measures have a value for a member without fact rows (rank, ALL() "
            "benchmark, HASONEVALUE, blank-as-0 arithmetic), so Power BI keeps the row")
        d = next(x for x in planner.decisions if x["id"] == did)
        d["accepts"] = {"choice": "a", "fact": fact, "dim": dim, "measures": list(e["measures"]),
                        "insights": list(e["insights"]), "ranks": dict(e["ranks"])}
        out.append(d)
    return out
