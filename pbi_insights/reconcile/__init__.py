"""Reconcile every insight of the Incorta plan with Power BI: the neutral reconcile (pbi_insights.validation) with
the Incorta pieces passed in: the emulated Incorta build (targets/incorta/emulate.py), the recorded decisions it
accepts (incorta/decisions.py) and the Incorta naming rule (plan.ident) for the variant names.

Same call as before the split: mode "desktop" (Power BI Desktop through the MCP server) or "saved" (the truth CSVs of
an earlier run under outputs/<stem>_truth/).
"""
from __future__ import annotations

import time
from pathlib import Path

from ..incorta.decisions import accepted
from ..incorta.plan import ident
from ..validation import NO_VARIANT, NOT_RUN_MARK, Limits, _blocked, _plans, _safe  # noqa: F401 - old imports
from ..validation import run_reconcile as _run_reconcile
from ..validation.truth import DesktopTruth, SavedTruth


def _emulator(plan: dict, frames: dict):
    from ..targets.incorta.emulate import Emulator      # lazy: an import failure is the emulator's Not run reason
    return Emulator(plan, frames)


def run_reconcile(plan: dict, data: dict, out_dir, stem: str, mode: str = "desktop", frames: dict | None = None,
                  client=None, progress=None, limits: Limits | None = None, clock=time.monotonic,
                  unavailable: str = "") -> dict:
    """validation.run_reconcile for the Incorta plan: the truth CSVs live in <out_dir>/<stem>_truth."""
    csv_dir = Path(out_dir) / f"{_safe(stem)}_truth"
    truth = SavedTruth(csv_dir) if mode == "saved" else DesktopTruth(csv_dir, stem, client)
    return _run_reconcile(plan, data, _emulator, truth, accepted=accepted, namer=ident, frames=frames,
                          progress=progress, limits=limits, clock=clock, unavailable=unavailable)
