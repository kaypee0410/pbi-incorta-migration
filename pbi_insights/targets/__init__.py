"""Build targets (one folder per BI tool). Only registered targets run; quicksight/ and tableau/ are planned stubs."""
from __future__ import annotations

from .registry import register


def _incorta():
    from .incorta.adapter import IncortaAdapter     # lazy: the Incorta build is loaded only when it runs
    return IncortaAdapter()


register("incorta", _incorta)
