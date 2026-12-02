"""The LLM part of a pipeline run (--explain-llm): project map, glossary, measure meanings.

    explain(data, path, out_dir)   -> {"glossary", "meanings", "reused", "warnings"}; raises ExplainError

The project map is built from the run's own analysis (no second analysis). <out>/<stem>_glossary.json and
<out>/<stem>_meanings.json are reused only when their prompt_version is the current one AND their fingerprint (a hash
of the project-map content the step uses; for the meanings, also of the glossary) matches this report. Otherwise the
step is built again; the answer cache in outputs/.llm_cache makes a rebuild of an unchanged report free.

Cost guard: before anything is sent, the estimated cost of the steps that will be built (prices.estimate, an upper
bound) is compared with LLM_MAX_COST_USD (default 0.10); over it, nothing is sent and ExplainError says why. The
result carries the estimate and the real cost of this run (0 for a reused step) from the API's usage numbers.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Callable

from . import glossary as gl
from . import meanings as mn
from . import prices
from .client import enabled, model_name
from .project_map import build_project_map


class ExplainError(RuntimeError):
    """The LLM step gave no usable result: the workbook is written as without --explain-llm."""


def _load(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def explain(data: dict, path: str | Path, out_dir: str | Path, say: Callable[[str], None] = lambda msg: None) -> dict:
    path, out = Path(path), Path(out_dir)
    stem = path.stem
    if not enabled():
        raise ExplainError("the LLM is off (LLM_PROVIDER=none)")
    pm = build_project_map(data, path.name)
    warnings: list[str] = []

    glossary = _load(out / f"{stem}_glossary.json")
    glossary_reused = (bool(glossary) and glossary.get("prompt_version") == gl.PROMPT_VERSION
                       and glossary.get("fingerprint") == gl.fingerprint(pm))
    saved_meanings = _load(out / f"{stem}_meanings.json")
    model = model_name()
    try:
        limit = prices.max_cost()
        estimated = 0.0 if glossary_reused else gl.estimate_cost(pm, model=model)
        if not (glossary_reused and _current_meanings(saved_meanings, pm, glossary)):
            estimated += mn.estimate_cost(pm, glossary if glossary_reused else None, model=model)
    except prices.PriceError as err:
        raise ExplainError(str(err)) from None
    say(f"Estimated cost at most ${estimated:.4f} with {model} (limit LLM_MAX_COST_USD ${limit:.2f})")
    if estimated > limit:
        raise ExplainError(f"the estimated cost ${estimated:.4f} with {model} is over LLM_MAX_COST_USD ${limit:.2f}; "
                           f"nothing was sent")
    if not glossary_reused:
        say("Building the glossary (AI)")
        glossary = gl.build_glossary(pm, stem, out_dir=out, say=say)
        if glossary is None:
            raise ExplainError("the glossary was not built")
    if glossary.get("errors"):
        warnings.append(f"Glossary: {len(glossary['errors'])} run(s) failed; their terms are missing or single-run.")

    meanings = saved_meanings
    meanings_reused = _current_meanings(meanings, pm, glossary)
    if not meanings_reused:
        say("Writing the business meaning of each measure (AI)")
        meanings = mn.build_meanings(pm, stem, out_dir=out, say=say)
        if meanings is None:
            raise ExplainError("the measure meanings were not built")
    if meanings.get("errors"):
        failed = sum(len(e.get("measures") or []) for e in meanings["errors"])
        warnings.append(f"Business meanings: {len(meanings['errors'])} batch(es) failed ({failed} measures keep the "
                        f"rule-based text).")
    def spent(result: dict, reused: bool) -> dict:
        built_for = (result.get("cost") or {}).get("cost_usd")
        return {"reused": reused, "cost_usd": 0.0 if reused else (built_for or 0.0), "cost_when_built_usd": built_for}
    steps = {"glossary": spent(glossary, glossary_reused), "meanings": spent(meanings, meanings_reused)}
    cost = {"model": model, "estimated_usd": round(estimated, 6), "limit_usd": limit,
            "this_run_usd": round(sum(s["cost_usd"] for s in steps.values()), 6), **steps}
    say(f"AI cost of this run: ${cost['this_run_usd']:.4f} (estimate ${estimated:.4f})")
    return {"glossary": glossary, "meanings": meanings, "warnings": warnings, "cost": cost,
            "reused": {"glossary": glossary_reused, "meanings": meanings_reused}}


def _current_meanings(meanings: dict | None, pm: dict, glossary: dict | None) -> bool:
    return (bool(meanings) and bool(glossary) and meanings.get("prompt_version") == mn.PROMPT_VERSION
            and meanings.get("fingerprint") == mn.fingerprint(pm, glossary))
