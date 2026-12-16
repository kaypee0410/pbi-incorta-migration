"""Compare one insight's Power BI truth with the target's emulated build (one variant): join on the grouping values,
numbers equal within 0.01 absolute or 1e-6 relative. The result texts and the row-count keys keep their first
target's wording (saved results and the workbook read them)."""
from __future__ import annotations

import csv
import math
import re
from collections import Counter
from datetime import date, datetime
from decimal import Decimal

ABS_TOL, REL_TOL = 0.01, 1e-6
MATCH, BLANK0, EXTRA, DIFFERS, MISSING, NOT_RUN = ("Match", "Match (blank shown as 0)", "Extra rows in Incorta",
                                                   "Differs", "Missing rows", "Not run")
ACCEPTED = "Accepted difference"


class NotRun(Exception):
    """The insight cannot be emulated or asked; the message says why."""

SEVERITY = [MATCH, BLANK0, ACCEPTED, EXTRA, MISSING, DIFFERS, NOT_RUN]          # worst last
_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}([ T]\d{2}:\d{2}(:\d{2}(\.\d+)?)?)?$")


def norm_key(v) -> str:
    """One text form for a grouping value on both sides (Power BI groups text case-insensitively)."""
    if v is None:
        return ""
    if isinstance(v, (datetime, date)):
        v = v.isoformat()
    if isinstance(v, bool):
        return str(v).lower()
    if isinstance(v, (int, float, Decimal)):
        f = float(v)
        return str(int(f)) if math.isfinite(f) and f == int(f) else repr(f)
    s = str(v).strip()
    if _ISO.match(s):
        d = datetime.fromisoformat(s.replace(" ", "T"))
        return d.date().isoformat() if d.time() == datetime.min.time() else d.isoformat()
    try:
        f = float(s)
        if math.isfinite(f):
            return str(int(f)) if f == int(f) else repr(f)
    except ValueError:
        pass
    return s.casefold()


def num(v):
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        return float(v)
    try:
        f = float(v)
    except (TypeError, ValueError):
        return v
    return f if math.isfinite(f) else None


def equal(a, b) -> bool:
    if isinstance(a, float) and isinstance(b, float):
        return abs(a - b) <= ABS_TOL or abs(a - b) <= REL_TOL * max(abs(a), abs(b))
    return a == b if not (isinstance(a, str) or isinstance(b, str)) else norm_key(a) == norm_key(b)


def write_csv(path, header: list[str], rows: list[tuple]):
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        for r in rows:
            w.writerow(["" if x is None else (x.isoformat() if isinstance(x, (date, datetime)) else x) for x in r])


def read_csv(path) -> tuple[list[str], list[tuple]]:
    with open(path, newline="", encoding="utf-8") as fh:
        rows = list(csv.reader(fh))
    return (rows[0], [tuple(None if x == "" else x for x in r) for r in rows[1:]]) if rows else ([], [])


def _accepted_missing(tv: list, names: list[str], accept: dict | None) -> bool:
    """A row only Power BI shows whose non-blank values are all never-blank measures of a decided entry."""
    if not accept:
        return False
    nb = [names[n] for n, x in enumerate(tv) if x not in (None, 0.0)]
    return bool(nb) and set(nb) <= set(accept["measures"])


def _accepted_rank(bad: list[str], tv: list, names: list[str], accept: dict | None) -> bool:
    """Only rank measures differ, on a row whose ranked value (Power BI) is zero, negative or blank."""
    ranks = (accept or {}).get("ranks") or {}
    if not bad or not set(bad) <= set(ranks):
        return False
    for r in bad:
        order = ranks.get(r)
        if not order or order not in names:
            return False
        v = tv[names.index(order)]
        if v is not None and (not isinstance(v, float) or v > 0):
            return False
    return True


def compare(n_keys: int, truth: list[tuple], cand: list[tuple], measures: list[str] | None = None,
            accept: dict | None = None) -> dict:
    """{result, rows_truth, rows_incorta, differs, missing, extra, blank0, keys, detail, off}: `off` names the measures
    that differ or are non-blank on the missing rows; `keys` holds the first three
    differing / missing grouping values (for the workbook only; the summary carries counts); `detail` names the
    measures that differ and those non-blank on the missing rows (names and counts only).

    `accept` (a decided Decision Log entry: {id, measures, ranks}) accepts the rows Power BI lists only because
    those measures are never blank, and rank differences on rows with a zero / negative ranked value; any other
    difference still counts.

    No grouping column (a card): SQL aggregates over no rows still return one row of NULLs where Power BI returns
    none; both show a blank card, so that row is not an extra row."""
    def split(rows):
        out = {}
        for r in rows:
            vals = [num(x) for x in r[n_keys:]]
            if n_keys == 0 and all(x is None for x in vals):
                continue
            out[tuple(norm_key(x) for x in r[:n_keys])] = vals
        return out

    t, c = split(truth), split(cand)
    width = max([len(v) for v in list(t.values()) + list(c.values())] or [0])
    names = list(measures or []) + [f"measure {k + 1}" for k in range(len(measures or []), width)]
    differs, missing, extra, blank0, acc = [], [], [], 0, 0
    off, present = Counter(), Counter()
    for k, tv in t.items():
        cv = c.get(k)
        if cv is None:
            if all(x in (None, 0.0) for x in tv):
                blank0 += 1                           # Power BI shows 0 (COUNTROWS + 0), the target has no row
            elif _accepted_missing(tv, names, accept):
                acc += 1
            else:
                missing.append(k)
                present.update(names[n] for n, x in enumerate(tv) if x not in (None, 0.0))
            continue
        bad = []
        for n, (a, b) in enumerate(zip(tv, cv)):
            if a is None and b is None:
                continue
            if (a is None and b == 0.0) or (b is None and a == 0.0):
                blank0 += 1
                continue
            if a is None or b is None or not equal(a, b):
                bad.append(names[n])
        if bad and _accepted_rank(bad, tv, names, accept):
            acc += 1
        elif bad:
            off.update(bad)
            differs.append(k)
    for k, cv in c.items():
        if k in t:
            continue
        if all(x is None for x in cv):
            extra.append(k)
        elif all(x in (None, 0.0) for x in cv):
            blank0 += 1
        else:
            differs.append(k)
            off.update(names[n] for n, x in enumerate(cv) if x not in (None, 0.0))
    if differs:
        result = f"{DIFFERS} ({len(differs)} rows)"
    elif missing:
        result = f"{MISSING} ({len(missing)})"
    elif extra:
        result = f"{EXTRA} ({len(extra)})"
    elif acc:
        result = f"{ACCEPTED} ({accept['id']})"
    elif blank0:
        result = f"Match (blank shown as 0: {blank0} rows)"
    else:
        result = MATCH
    detail = []
    if off:
        detail.append("differs: " + ", ".join(f"{m} {n}" for m, n in off.most_common()))
    if acc:
        detail.append(f"accepted ({accept['id']}): {acc} rows")
    if present:
        detail.append(f"non-blank on the {len(missing)} missing rows: "
                      + ", ".join(f"{m} {n}" for m, n in present.most_common()))
    keys = [" | ".join(k) or "(total)" for k in (differs or missing or extra)[:3]]
    return {"result": result, "rows_truth": len(t), "rows_incorta": len(c), "differs": len(differs),
            "missing": len(missing), "extra": len(extra), "blank0": blank0, "accepted": acc, "keys": keys,
            "detail": "; ".join(detail), "off": sorted(set(off) | set(present))}


def kind(result: str) -> str:
    """The result's category: Match / Match (blank shown as 0) / Extra rows in Incorta / Differs / Missing rows /
    Not run."""
    if result.startswith("Match (blank"):
        return BLANK0
    return next((k for k in (ACCEPTED, EXTRA, DIFFERS, MISSING, NOT_RUN) if result.startswith(k)), MATCH)


def worst(results: list[str]) -> str:
    """An insight's overall result: its worst variant (Not run only when no variant ran)."""
    ran = [r for r in results if kind(r) != NOT_RUN]
    pool = ran or results
    return max(pool, key=lambda r: SEVERITY.index(kind(r))) if pool else f"{NOT_RUN}: no variant"
