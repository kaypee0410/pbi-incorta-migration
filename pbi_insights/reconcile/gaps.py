"""Not run reasons grouped (validation/gaps.py: run limits and the truth side first), then the Incorta emulator's and
plan's gaps below. GAPS lists them all in match order."""
from __future__ import annotations

from ..validation.gaps import GAPS as TRUTH_GAPS, OTHER, compile_rules, gap as _gap  # noqa: F401

# (group, pattern on the Not run reason), after the neutral rules: the emulated Incorta build and its plan
EMULATOR_GAPS: list[tuple[str, str]] = [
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
GAPS = TRUTH_GAPS + EMULATOR_GAPS
_RX = compile_rules(EMULATOR_GAPS)


def gap(reason: str) -> str:
    """The group of a Not run reason ("Not run: ..."), "other" when no rule finds it."""
    return _gap(reason, _RX)
