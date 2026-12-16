# Pattern library

The rules that turn a Power BI measure, visual or tab into an Incorta design are data in `library/`. The engine
(`analyze/shapes.py`, `analyze/tabs.py`, `targets/incorta/homes.py`, `targets/incorta/tabs.py`, `incorta/plan.py`,
`incorta/neverblank.py`) reads them through
`pbi_insights/library` and keeps only the detectors: the Python that recognises a DAX shape or a model situation.
Which rule applies, which home it gives, which Incorta formula, SQL template, check text, decision text and note the
output carries: all of that comes from the library.

```
library/
  functions.yaml              DAX function -> groups, implicit aggregate, prerequisite, notes, sources
  patterns/<family>.yaml      one file per pattern family; one entry per pattern (the meaning, no target keys)
  sql/<name>.sql              generic SQL templates (lines starting with --! are notes, dropped when loaded)
  schema.json                 JSON Schema of all of the above
  targets/incorta/            merged into the meaning by the loader (load("incorta"); lib() is that merge)
    functions.yaml            per DAX function: Incorta template, Spark SQL template, layers, implicit function
    capabilities.yaml         homes (earliest to latest), tab classes, what each Incorta layer supports, sources
    implementations/<id>.yaml the pattern's `implementations` (and `date_parts.incorta`)
    sql/<name>.sql            the MV SQL templates
```

## How the engine reads it

- **Rule table.** Every pattern with an `order` is a row of the measure rule table (`targets/incorta/homes.py RULES`), in
  `order`. Its detector is either `kind: functions` (the measure calls a function of one of the listed
  `functions.yaml` groups), `kind: shape` (a named Python detector in `Shapes.SHAPES`, `analyze/shapes.py`) or `kind: context` (decided
  by the tab, `ignore_filter`). `applies_to` says whether it runs on measures, calculated columns or both. A measure's
  home is the latest home among its matching rules and its dependencies (`targets/incorta/capabilities.yaml` `homes`, in
  order); `todo` (the home with `decide: true`) wins over every other home; a tie goes to the lower `order`.
  A measure keeps its own home: only the insight-level homes of what it uses pass up (its formula expands theirs in
  the same insight). An `mv` measure it uses is read from `<Y>_MV` (`mv_read` prerequisite; the MV stores Y as
  additive parts by its shape, so sums and ratios over it stay right with several or no values selected), and it is
  `mv` itself only when its own DAX evaluates Y over a column that MV does not keep (`mv_rows`). A `todo` measure it
  uses makes it `Blocked by [Y]` (status), not todo. Counts keep own todo, blocked, own mv and reads-from-MV apart.
- **Other patterns** (`kind: plan`, `tab`, `engine`) document a decision the planner makes in code (prior-period MV,
  additive parts, stacked fact MV, filter reach, ...): the detector stays in Python, the texts and parameters
  (`dax_shape.detector.params`) come from the library.
- **Texts.** `checks` (Manual Check and per-measure check texts) and `texts` (placements, notes, MV names, kinds,
  reasons, decision options, formula templates) are Python `str.format` templates. Code reads them with
  `T(pattern_id, key, **fields)`; a missing key or field raises `LibraryError`. `[MANUAL CHECK REQUIRED]` is passed in
  as `{manual}`.
- **SQL templates.** `lib().sql(name, **fields)` reads `library/sql/<name>.sql`, drops the `--!` note lines and the
  last newline, and fills the fields.
- **Function sets.** `lib().group(name)` is every function whose `groups` list has `name`. `classified: false`
  keeps a function out of the known set (a measure that calls it is `unclassified`). `implicit` maps a visual's
  implicit aggregate (Sum, CountDistinct ...) to its Incorta function; `prereq` makes TREATAS / CROSSFILTER /
  USERELATIONSHIP schema prerequisites.
- **Usage.** Some shape detectors read where the measure is used (`ctx["usage"]`, from `TabModel.usage()`: per
  visual that shows the measure or a measure that depends on it, its grouping columns and its slicer / page / report /
  visual filter columns). A column that crosses a many-to-many relationship to reach the aggregated table (directly
  or through a dimension) is a `m2m_slicer` prerequisite with a High Manual Check (no MV is exact); the
  relationship's key crossing is `bridge_mv`; the home stays either way. The selector
  cases (`selector.yaml`) resolve SELECTEDVALUE / IF(HASONEVALUE(c), VALUES(c)) by where `c` is used: grouping column
  (`selector_row_value`), slicer / filter column (`selector_filter_pv`) or a disconnected table switching measures
  (`selector_switch_pv`), with a disconnected table's visuals that have no filter on it taking the variable's
  default; automatic date levels (`T[Date].[Month]`) read that level of the date column; ISINSCOPE is known per
  insight from its grouping (`selector_in_scope`). `selector` (todo) is what no case resolves (ISFILTERED, a
  HASONEVALUE guard, a visual that neither groups nor filters by the column). A measure on no tab keeps the todo.
- **Presentation variables.** `targets/incorta/capabilities.yaml` `presentation_variables` (sources: the Incorta docs on
  presentation, derived and global variables): `ref_syntax` `${name}`, the layers that may read one (insight formula
  pills, insight and dashboard filters; never physical / MV formula columns, Analyzer views, prompt defaults or
  the business view), `multi_select: false`, `result_sets: false`. A measure that reads one is placed per insight,
  never in the business view. Each variable is typed from its column (date / long / double / string) with the
  column's values and SELECTEDVALUE's alternate as default ("Incorta Dashboard Filters", "Presentation Variables"
  sheets). One Decision Log entry per report, "Slicers read by SELECTEDVALUE: one selection or two": (a) the
  variable drives the dashboard filter (`column = $<name>`, single-select: noted where Power BI's slicer allowed
  several) or (b) a normal multi-select filter plus the variable as its own prompt. Default (a) for date / period
  columns (`period_words`), (b) for the others; `decisions/<report>.json` overrides it (`"choice"` for every filter,
  `"columns": {"T[c]": "a"}` per column), and `plan.pv_filters()` writes the filters again after it. Used as another
  type in a formula: one typed variable, converted there with Incorta's documented conversion functions
  (`conversion_functions`: a text variable read as a whole number is `long(double($pv))`, as a decimal `double($pv)`,
  a whole number read as text `string($pv)`; no documented form: a Manual Check note). Inside a result set: a High
  Manual Check (not covered by the docs; test it).
- **Parameter tables** (`parameter_prompt`): a slicer on a table with no active relationship filters no data. It is
  a presentation variable prompt only: no dashboard filter, no filter-reach check, not in the "one selection or two"
  decision (connected columns only). The variable exists even when no formula reads the column as one value (noted).
- **Hand-written date filters** (`analyze/periods.py`, one detector for the engine and the translator):
  `manual_period_to_date` (FILTER(ALL(date), d <= A / EOMONTH(A, 0 | -1) && YEAR(d) = YEAR(A) [&& QUARTER / MONTH]),
  A = MAX / SELECTEDVALUE(d), optionally EDATE(A, -12)) and `date_filter_shift` (the whole year / month n back of A,
  as FILTER(ALL(date), ...) or REMOVEFILTERS(date) + a condition) become TimeShift: home time_series, not
  running_total, not filter_removal / ignore_filter (their ALL / REMOVEFILTERS node is consumed). No period
  condition: a cumulative total, still `running_total`. Per insight (`IncortaPlanner._period_route`):
  - grouped by date at month or finer: toDate() / ago(). Through the previous month-end is toDate() less the month
    (blank shown as 0 in the period's first month, a note). A month-end bound at day / week grain, or a whole period
    back at another grain than the period: High check. Grouped by quarter / year: toDate() with a Medium check.
  - no date grouping: the period MV (`<fact>_PM_MV`, generalised: each fact row also copied into the later months of
    its period, `<col>_YTD` / `_QTD` / `_MTD`, `_YTDL` through the previous month-end, `PY_YTD` the previous year's;
    Row_Type '<suffix>_copy'). A Medium check "exact when the dashboard selects one month" (one <part> for a whole
    period back), skipped where the tab's date filter is a single-select presentation variable (option a) on a column
    of that grain (`pv_filters` -> `_period_checks`, again after recorded decisions); it stays on a day-level date
    column or a multi-select filter.
  - estimated rows (saved fact rows x (1 + average copies: YTD 5.5, QTD 1, MTD 0, + 1 per ago offset)) over
    PERIOD_MV_MAX_ROWS (default 50,000,000): those insights are result sets (Medium check). `check_pm` verifies in
    DuckDB that sum(<col>_YTD ...) per month = the running sum from the period start.
- **Calendar period counts** (`calendar_period_count`, `analyze/periods.py` calendar_spec): COUNTROWS / SUMX / SUM over
  the date table's rows in the anchor's period with no fact table (FILTER(ALL(D), YEAR / QUARTER / MONTH(d) = of A
  [&& d <= A] [&& attributes of D]), REMOVEFILTERS / ALL(D) plus conditions, DATESxTD(d) on the date key, or
  COUNTROWS / SUMX(FILTER(ALL(D), ...))) is a property of the period: IR `CalendarCount`, one column of the date
  table's MV (`IncortaPlanner._calendar_columns`: SUM(CASE WHEN <attributes> THEN 1 END) OVER (PARTITION BY the
  period [ORDER BY the date]); a date table with no MV gets `<date>_CALENDAR_MV`), read as max(<date>.<column>). Home
  insight_formula; its ALL(D) / DATESxTD is consumed (not ignore_filter, filter_removal, running_total or
  period_to_date), so a measure that only inherited a result set from such a count gets its own home back. Exact where
  the insight groups by a date level inside the period; otherwise a Medium check "exact when the dashboard selects one
  <part>" (`_calendar_route`), skipped where a single-select presentation variable at that level or finer guarantees
  it. `check_calendar` compares each column with the DAX count per period in DuckDB on the saved rows.
- **Calculated tables** are no reason for a home: `calc_table_mv` is a schema prerequisite of the tab (the table's
  MV first; exact, since Power BI computes it at refresh and no slicer changes its rows).

The library is loaded once per process (`lib()`, cached). `PBI_LIBRARY_DIR` points the engine at another copy (for
an experiment); the default is `library/` in the repository.

### What stays in code

- Detectors: DAX shapes (`HomeEngine.shape_*`), filter removal (`RelGraph.removal`), the planner's choices (base
  table, stitch / stack / tab MV, filter reach).
- Verification: the DuckDB queries of `check_pm`, `check_flags`, `check_stacks`, `check_power_query`, and their
  result notes.
- Power Query and source-map texts (`_tables`, `_joins`, `m2sql.py`): they describe the model's tables, not a
  pattern.
- Presentation: the tab brief layout (`tabs.brief_md`), workbook sheets.

## Adding a pattern

1. **Find the family.** Pick the file in `library/patterns/` whose description fits, or add a file (`family`,
   `description`, `patterns`).
2. **Write the entry.** Required: `id` (snake_case, unique in the library), `title`, `dax_shape` (`description`,
   `detector`, `applies_to`), `context` (when it applies, in words), `known_differences`, `sources` (keys of `targets/incorta/capabilities.yaml`
   `sources`), `verified` (`tests` that cover it; the evidence counts `reports_hit`, `measures_hit`,
   `reconciled_match`, `reconciled_accepted`, `reconciled_unexplained`, `reconciled_not_run` are written by
   `python tools/corpus.py evidence` / `reconcile` from the golden plans and the corpus reconcile results, never by
   hand). A rule-table row also needs `order`, `home`, `reason`, `needs_check`. The Incorta `implementations` (one per
   layer: `layer`, `incorta`, `sql_template`, `result_set`) go in `library/targets/incorta/implementations/<id>.yaml`. Status: candidate (fewer than 2
   reports, no reconciled match), seen (2+ reports, no reconciled match), verified (a reconciled match, no unexplained
   difference), disputed (a reconciled difference no recorded decision covers); engine mechanisms have none. A
   candidate rule of the home rule table or of `evidence.marks.insight` marks the insights built on it ("Rule
   evidence" in Incorta Insights); one of `evidence.marks.prereq` marks its Schema Prereqs row. A new insight-level
   rule: record it in the insight's `plan_rules` (plan.py `_plan_rule`) so the evidence sees it.
3. **Functions.** A new DAX function goes into `functions.yaml` with its `groups`. Quote names YAML would read as
   something else (`"TRUE"`, `"FALSE"`, `"NULL"`, `"ON"`, `"NO"`); the loader refuses an unquoted one.
4. **Detector.** Only for a new `shape`: add `shape_<name>` to `Shapes` and to `Shapes.SHAPES` (`analyze/shapes.py`).
5. **Texts.** Put every new output text in the pattern's `checks` or `texts` and read it with `T()`. Never write a
   report name, tab name or insight id into the library or the code: they arrive as fields.
6. **Test.** A unit test for the shape (`tests/test_incorta_homes.py` style), `python -m pytest -q tests/test_library.py`
   (schema, references, every `T()` key the code names), then the corpus:

   ```
   python tools/corpus.py check      # a pattern that changes output: every difference is listed per report
   python tools/corpus.py golden     # accept the new output (only after reading the differences)
   python tools/corpus.py hits       # outputs/pattern_hits/: pattern ids per report, DAX that matched nothing
   python tools/corpus.py reasons    # outputs/pattern_hits/: todo and MV measures by rule id and DAX functions
   python tools/corpus.py stable     # the same output under two PYTHONHASHSEED values (sort what a set feeds)
   ```

   `tests/corpus/_golden/` and `outputs/` are git-ignored: they hold client names and DAX.

## Worked example: a percentile rule

Suppose a model has `P90 Amount = PERCENTILEX.INC(Sales, Sales[Amount], 0.9)` and the hit report lists it under
"DAX that matched no pattern" with `unknown function(s) PERCENTILEX.INC`. In this example we assume the insight layer
has no percentile aggregate, so the measure is computed in an MV. (Check the Incorta documentation first and name the
page in `sources`: the library says what Incorta can do, it does not guess.)

1. `library/functions.yaml`, a new group `percentile`:

   ```yaml
     PERCENTILEX.INC:
       groups: [percentile, calc_aggregating]
       incorta: null
       spark_sql: "PERCENTILE({expr}, {k})"
       layers: [mv]
       notes: "no insight-level percentile: computed in an MV at the insight grain"
       sources: [incorta-aggregation]
   ```

2. `library/patterns/mv_only.yaml`, a new rule-table row (its `order` puts it among the other `mv` rules):

   ```yaml
     - id: percentile
       order: 245
       title: "Percentile"
       dax_shape:
         description: "PERCENTILEX.INC / PERCENTILE.INC over a table"
         detector: {kind: functions, groups: [percentile]}
         applies_to: [measure]
       context: []
       home: mv
       reason: "no insight-level percentile: computed in an MV"
       needs_check: false
       known_differences:
         - "PERCENTILE in Spark interpolates like PERCENTILEX.INC; check one value with Power BI."
       sources: [incorta-aggregation]
       verified: {tests: [tests/test_incorta_homes.py]}
   ```
   and `library/targets/incorta/implementations/percentile.yaml`:
   ```yaml
   implementations:
     - layer: mv
       incorta: "MV column PERCENTILE(<expr>, <k>) at the insight grain"
       sql_template: null
       result_set: null
   ```

3. `tests/test_incorta_homes.py`: a case with a small neutral model (a `Sales` table with `Amount`) asserting that the
   measure's home is `mv` and its rule `percentile`.
4. `python -m pytest -q tests/test_library.py tests/test_incorta_homes.py`, then `python tools/corpus.py check`: only
   the reports with a percentile measure change (the measure's home and its tab class); read the differences, then
   `python tools/corpus.py golden`.
5. `python tools/corpus.py hits`: the measure now counts under `percentile`.

## TODO

- time_shift.ago in reconcile: test_ago_inside_an_aggregate_says_so fails since the reconcile WIP commit; fix when
  ago() becomes a library implementation.
