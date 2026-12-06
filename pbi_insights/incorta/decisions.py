"""Recorded decisions per report: decisions/<report stem>.json (git-ignored: client material), e.g.

    {"never_blank:Sales|Customer": {"choice": "a", "owner": "...", "date": "2026-12-05"}}

Keys are the Decision Log entry's `key`: the rule id and the objects the decision is about (key()), never its text,
so a key stays valid when the wording, the order of the entries (D#) or another rule changes. Older files keyed by
topic are still read; a D# key (the row number of one run) is not. `python tools/migrate_decisions.py` rewrites
older files to the keys (migrate(): topics and D# of the current plan).

A recorded choice sets the entry's Status to "Decided" with its owner, date and choice; the reconcile then accepts the
differences a decision with choice (a) covers. A recorded key that matches no entry is never dropped silently: it is
listed in plan["decisions_not_applied"], the run's warnings and the Decision Log ("recorded decision not applied").
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

log = logging.getLogger(__name__)
DECIDED = "Decided"
NOT_APPLIED = "Not applied"


def key(rule: str, about=()) -> str:
    """The stable id of a decision: `<rule>` or `<rule>:<object>|<object>...` (the objects in the order given)."""
    objs = [str(o).strip() for o in about or () if str(o).strip()]
    return f"{rule}:{'|'.join(objs)}" if objs else str(rule)


def not_applied_text(k: str) -> str:
    from ..library import lib
    return lib().decision_text("not_applied", key=k)


def _norm(k) -> str:
    return str(k).strip().lower()


def load(path) -> dict:
    """The recorded file: {normalized key: record}."""
    p = Path(path)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as ex:
        log.warning("recorded decisions not read (%s: %s)", p.name, type(ex).__name__)
        return {}
    return {_norm(k): v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}


def match(rec_key: str, decisions: list[dict], ids: bool = False) -> tuple[dict | None, str]:
    """The entry a recorded key names: (entry, "key" | "topic" | "id") or (None, ""). A D# names a row of one run
    only: it is read when migrating (ids=True), never when applying."""
    k = _norm(rec_key)
    for how, field in (("key", "key"), ("topic", "topic")) + ((("id", "id"),) if ids else ()):
        hit = [d for d in decisions if _norm(d.get(field) or "") == k]
        if len(hit) == 1:
            return hit[0], how
    return None, ""


def apply(plan: dict, path) -> int:
    """Apply the recorded choices to plan["decisions"]; returns how many entries they decided. Recorded keys that
    match no entry: plan["decisions_not_applied"] (and a warning, a Decision Log row and summary count)."""
    rec = load(path)
    n = 0
    missed: list[str] = []
    legacy: list[str] = []
    for k, r in sorted(rec.items()):
        d, how = match(k, plan.get("decisions") or [])
        if d is None:
            missed.append(k)
            continue
        if how != "key":
            legacy.append(k)
        if not (str(r.get("choice", "")).strip() or isinstance(r.get("columns"), dict)):
            continue
        d["status"], d["choice"] = DECIDED, str(r.get("choice") or "").strip().lower().strip("()")
        if isinstance(r.get("columns"), dict):          # a choice per column (the PV filter entry)
            d["columns"] = {str(c): str(v) for c, v in r["columns"].items()}
        d["owner"], d["date"] = str(r.get("owner") or d.get("owner") or ""), str(r.get("date") or d.get("date") or "")
        n += 1
    from .plan import pv_filters
    pv_filters(plan)                                    # a recorded PV filter choice rewrites those filters
    plan["decisions_not_applied"] = missed
    for k in missed:
        log.warning("%s (%s)", not_applied_text(k), Path(path).name)
    if legacy:
        log.info("recorded decisions keyed by topic or D#: %d (python tools/migrate_decisions.py)", len(legacy))
    summ = plan.setdefault("summary", {})
    summ["decisions_decided"] = n
    summ["decisions_not_applied"] = len(missed)
    summ["decisions"] = sum(1 for d in plan.get("decisions") or [] if d.get("status") != DECIDED)
    return n


def warnings(plan: dict) -> list[str]:
    """The run's warnings for recorded decisions that matched no entry."""
    return [not_applied_text(k) for k in plan.get("decisions_not_applied") or []]


def accepted(plan: dict) -> dict[str, list[dict]]:
    """insight id -> the decided entries whose choice accepts a difference on it (Decision Log `accepts`)."""
    out: dict[str, list[dict]] = {}
    for d in plan.get("decisions") or []:
        acc = d.get("accepts")
        if d.get("status") == DECIDED and acc and d.get("choice") == acc.get("choice"):
            for i in acc.get("insights") or []:
                out.setdefault(i, []).append({"id": d["id"], **acc})
    return out


def migrate(recorded: dict, decisions: list[dict]) -> tuple[dict, list[tuple[str, str]], list[str]]:
    """A recorded file (as written: original keys) -> (the file keyed by the entries' keys, [(old, new) renamed],
    [keys that match no entry, kept as they are]). Two old keys naming one entry: the first by its key order wins."""
    out: dict = {}
    renamed, missed = [], []
    for k in sorted(recorded):
        d, how = match(k, decisions, ids=True)
        if d is None:
            missed.append(k)
            out.setdefault(k, recorded[k])
            continue
        new = d["key"]
        if how != "key":
            renamed.append((k, new))
        if new not in out:
            out[new] = recorded[k]
    return out, renamed, missed
