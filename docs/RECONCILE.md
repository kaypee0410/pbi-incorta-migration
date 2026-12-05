# Reconcile: Power BI truth vs the Incorta build

`python -m pbi_insights <file.pbix> --incorta --reconcile` compares every data insight of the Incorta plan with
Power BI. `--reconcile saved` reruns the comparison on the truth CSVs of an earlier run (no Desktop needed).

## Truth (Power BI Desktop)

- Settings: `PBI_CHECK_MCP_CMD` / `PBI_CHECK_MCP_ARGS` in `.env` (see `.env.example`): the Power BI modeling MCP
  server, started over stdio by `reconcile/truth.py` (`McpClient`, JSON-RPC, no extra dependency).
- The instance is the Power BI Desktop window titled like the file (its stem). None open, or the settings missing:
  every insight is `Not run: Power BI Desktop not connected`, the run goes on.
- Per insight and variant:
  `EVALUATE SUMMARIZECOLUMNS(<grouping columns>, FILTER(ALL(<col>), <visual / page / report filter>)...,
  [TREATAS({<value>}, <slicer column>)], "<measure>", [<measure>], ...)`. Implicit measures become `SUM(...)`,
  `AVERAGE(...)`, `DISTINCTCOUNT(...)`. Saved slicer selections are left out on both sides. SUMMARIZECOLUMNS drops
  the rows where every measure is blank: what the visual shows.
- Variants: `none` (no slicer selection), then each dashboard filter of the insight's tab with its first value
  (`TOPN(1, FILTER(VALUES(col), NOT ISBLANK(col)), col, ASC)`).
- Saved as `outputs/<stem>_truth/<insight>__<variant>.csv` and `_variants.json` (client data: `outputs/` is ignored).

## Candidate (Incorta emulated in DuckDB)

- Each Power BI table's saved rows are its Incorta object (the Power Query MV output, checked by the layer checks),
  with Incorta column names. The derived MVs (flag columns, prior-period, insight-grain, stacked fact, filter values)
  run in run order, Spark SQL -> DuckDB through sqlglot.
- An insight: its base, LEFT JOIN of the parents along the plan's joins (child -> parent), the visual / page filters,
  the variant's dashboard filter when its object is reachable from the base (Incorta ignores one that is not: noted),
  GROUP BY the grouping columns, each measure's Incorta formula (insight formula, else business view formula, else the
  implicit aggregate) compiled by `reconcile/formula.py`: sum / count / avg / min / max / distinct, if / and / or /
  not / isNull, arithmetic, groupBy() -> window over the kept grouping columns, rank / denseRank -> window.
- Result set: a CTE (dashboard filters except the removed columns), the insight an outer query over it.
- Base Field per measure: one query per fact, combined on the grouping values.
- Not run (with the reason): ago() / toDate() / lookup(), placeholder formulas, Needs design measures, hand-built tab
  MVs, an MV that did not run in DuckDB, a visual with a Top N / measure filter, no saved rows (.pbit / .bim).

## Compare

Join on the grouping values (text case-insensitive, dates as ISO, numbers canonical). Numbers equal within 0.01
absolute or 1e-6 relative.

| Result | Meaning |
|---|---|
| Match | every row and value agrees |
| Match (blank shown as 0: n rows) | Power BI blank where Incorta has 0 (or a row of 0 / blank Power BI hides) |
| Extra rows in Incorta (n) | rows of only blanks in Incorta, which Power BI hides |
| Missing rows (n) | rows Power BI shows that Incorta has not |
| Differs (n rows) | values differ, or Incorta has numbers on a row Power BI has not; the first 3 keys are listed |
| Accepted difference (D#) | every difference is covered by a decided Decision Log entry (choice a) |
| Not run: reason | truth or candidate could not be computed |

Accepted differences: the never-blank rule (`incorta/neverblank.py`) writes a Decision Log entry "<dimension> rows
without <fact> rows (never-blank measures)" when a measure keeps a value for a member without fact rows (rank,
ALL() benchmark, HASONEVALUE, blank-as-0 arithmetic): Power BI lists those members, Incorta does not. Record the choice
in `decisions/<stem>.json` (git-ignored), keyed by the topic or the D#:

    {"<topic>": {"choice": "a", "owner": "...", "date": "YYYY-MM-DD"}}

With choice (a) the reconcile accepts the rows Power BI shows only because of those measures (every non-blank value
on the row is one of them) and rank differences on rows whose ranked value is zero, negative or blank. Any other
difference on the same insight still shows as Differs / Missing rows; the notes count the accepted rows.

The insight's "Reconciled" cell (Incorta Insights) is its worst variant; the "Reconciliation" sheet has one row per
insight and variant; the Overview counts insights per result.

## Data handling

Rows stay in the truth CSVs and the build-plan workbook. The run summary, the warnings and the log carry counts and
key names only: the AI layer (`--explain-llm`) reads the summary and never receives rows.
