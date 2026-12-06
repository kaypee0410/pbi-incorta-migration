"""Recorded decisions per report: decisions/<report stem>.json (git-ignored: client material), e.g.

    {"Rows without Sales rows (never-blank measures)": {"choice": "a", "owner": "...", "date": "2026-12-05"}}

Keys are a Decision Log topic (stable across runs) or an id (D3: stable only while the plan does not change). A
recorded choice sets the entry's Status to "Decided" with its owner, date and choice; the reconcile then accepts the
differences a decision with choice (a) covers.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

log = logging.getLogger(__name__)
DECIDED = "Decided"


def load(path) -> dict:
    p = Path(path)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as ex:
        log.warning("recorded decisions not read (%s: %s)", p.name, type(ex).__name__)
        return {}
    return {str(k).strip().lower(): v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}


def apply(plan: dict, path) -> int:
    """Apply the recorded choices to plan["decisions"]; returns how many entries they decided."""
    rec = load(path)
    n = 0
    for d in plan.get("decisions") or []:
        r = rec.get(str(d["id"]).lower()) or rec.get(str(d["topic"]).strip().lower())
        if not r or not (str(r.get("choice", "")).strip() or isinstance(r.get("columns"), dict)):
            continue
        d["status"], d["choice"] = DECIDED, str(r.get("choice") or "").strip().lower().strip("()")
        if isinstance(r.get("columns"), dict):          # a choice per column (the PV filter entry)
            d["columns"] = {str(k): str(v) for k, v in r["columns"].items()}
        d["owner"], d["date"] = str(r.get("owner") or d.get("owner") or ""), str(r.get("date") or d.get("date") or "")
        n += 1
    from .plan import pv_filters
    pv_filters(plan)                                    # a recorded PV filter choice rewrites those filters
    summ = plan.setdefault("summary", {})
    summ["decisions_decided"] = n
    summ["decisions"] = sum(1 for d in plan.get("decisions") or [] if d.get("status") != DECIDED)
    return n


def accepted(plan: dict) -> dict[str, list[dict]]:
    """insight id -> the decided entries whose choice accepts a difference on it (Decision Log `accepts`)."""
    out: dict[str, list[dict]] = {}
    for d in plan.get("decisions") or []:
        acc = d.get("accepts")
        if d.get("status") == DECIDED and acc and d.get("choice") == acc.get("choice"):
            for i in acc.get("insights") or []:
                out.setdefault(i, []).append({"id": d["id"], **acc})
    return out
