"""Not run reasons grouped: which emulator gap (or run limit) kept an insight from being reconciled.

The first rule whose pattern finds the reason names its group; the groups are what the corpus reconcile report counts
(per report and per rule) to show which gaps block the most evidence.
"""
from __future__ import annotations

import re

# (group, pattern on the Not run reason), first match wins: run limits and the truth side first, then the emulator
GAPS: list[tuple[str, str]] = [
    ("limit: report time", r"report time limit"),
    ("limit: variants per insight", r"variant limit"),
    ("limit: query timeout", r"query timeout|no answer to tools/call"),
    ("limit: rows", r"more than [\d,]+ rows"),
    ("truth: Power BI Desktop", r"Power BI Desktop|PBI_CHECK_MCP|MCP server|did not open|no Power BI Desktop window"),
    ("truth: no saved truth", r"no saved Power BI truth"),
    ("truth: DAX query not built", r"not translated to DAX"),
    ("truth: Power BI query error", r"^Not run: RuntimeError"),
    ("emulator: no saved rows", r"no rows saved"),
    ("emulator: presentation variable", r"\$|presentation variable|prompt"),
    ("emulator: ago()", r"\bago\(\)|next to ago"),
    ("emulator: toDate()", r"\btoDate\b"),
    ("emulator: lookup()", r"\blookup\b"),
    ("emulator: period MV", r"_PM_MV|period MV|period copies"),
    ("emulator: tab MV (by hand)", r"tab MV"),
    ("emulator: Top N filter", r"Top N"),
    ("emulator: measure / visual filter", r"filter the plan does not carry|filter not emulated"),
    ("emulator: rank()", r"\brank\b"),
    ("emulator: groupBy()", r"groupBy\(\)"),
    ("emulator: MV failed in DuckDB", r"did not run in DuckDB|emulation failed"),
    ("plan: Needs design", r"Needs design|no Incorta formula"),
    ("emulator: join path / result set", r"not reachable|not on the result set|not a column of the result set|"
                                         r"business view column|reference .* not resolved|no base table"),
    ("emulator: other formula", r"formula not emulated|in an aggregate is not emulated|not emulated"),
]
_RX = [(g, re.compile(p, re.I)) for g, p in GAPS]
OTHER = "other"


def gap(reason: str) -> str:
    """The group of a Not run reason ("Not run: ..."), "other" when no rule finds it."""
    text = str(reason or "")
    return next((g for g, rx in _RX if rx.search(text)), OTHER)
