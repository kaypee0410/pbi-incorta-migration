"""Not run reasons grouped: which run limit, truth gap or (a target's rules) emulator gap kept an insight from being
reconciled.

The first rule whose pattern finds the reason names its group: the run limits and the truth side here first, then the
rules the target passes (its emulator's gaps); the groups are what the corpus reconcile report counts (per report and
per rule) to show which gaps block the most evidence.
"""
from __future__ import annotations

import re

# (group, pattern on the Not run reason), first match wins: run limits and the truth side, before any target rule
GAPS: list[tuple[str, str]] = [
    ("limit: report time", r"report time limit"),
    ("limit: variants per insight", r"variant limit"),
    ("limit: query timeout", r"query timeout|no answer to tools/call"),
    ("limit: rows", r"more than [\d,]+ rows"),
    ("truth: Power BI Desktop", r"Power BI Desktop|PBI_CHECK_MCP|MCP server|did not open|no Power BI Desktop window"),
    ("truth: no saved truth", r"no saved Power BI truth"),
    ("truth: DAX query not built", r"not translated to DAX"),
    ("truth: Power BI query error", r"^Not run: RuntimeError"),
]
_RX = [(g, re.compile(p, re.I)) for g, p in GAPS]
OTHER = "other"


def compile_rules(rules: list[tuple[str, str]]) -> list[tuple[str, re.Pattern]]:
    return [(g, re.compile(p, re.I)) for g, p in rules]


def gap(reason: str, rules: list[tuple[str, re.Pattern]] = ()) -> str:
    """The group of a Not run reason ("Not run: ..."): the first of these rules, then `rules` (compile_rules of a
    target's), whose pattern finds it; "other" when none does."""
    text = str(reason or "")
    return next((g for g, rx in [*_RX, *rules] if rx.search(text)), OTHER)
