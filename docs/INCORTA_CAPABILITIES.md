# Incorta capabilities: where each DAX pattern lives in Incorta

`tools/build_tabs.py` gives every measure an **Incorta home**: the earliest Incorta layer that can compute it. A tab
needs its own MV only when one of its measures truly cannot be done in an insight. The rules are data in the
pattern library (`library/patterns/*.yaml`, the entries with an `order`; `library/targets/incorta/capabilities.yaml` holds the
homes, layers and sources below as data); `targets/incorta/homes.py RULES` is read from it. This page says the same in plain
English and names the sources. How to add a rule: [PATTERN_LIBRARY.md](PATTERN_LIBRARY.md).

## Homes, earliest to latest

| Home | Incorta layer |
|---|---|
| schema_formula | A physical schema formula column: row-level logic only |
| insight_formula | A formula in the insight's measure tray: `sum()`, `count()`, `distinct()`, `average()`, `min()`, `max()`, `median()`, ratios, conditions |
| lookup | `lookup(result, key, value)`; `descendantOf(field, value[, depth])` for parent-child paths |
| level_based | `sum(x, groupBy(...))`: a level-based measure (a total at a coarser grain) |
| rank | `rank(groupBy, orderBy)` / `denseRank(groupBy, orderBy)` |
| time_series | `ago(date, n, datePart)` / `toDate(date, datePart)` |
| result_set | An insight over a result set (a two-step query) |
| mv | A materialized view |
| todo | A person decides; wins over every other home |

A measure that uses other measures (or calculated columns) takes the **latest** home among its own rules and its
inputs. `todo` wins over everything.

## The rules

| DAX pattern | Home | Incorta function | Check? |
|---|---|---|---|
| Calculated column, row level (arithmetic, IF, text, dates, RELATED over one join) | schema_formula | physical schema formula column | |
| Calculated column that aggregates (CALCULATE, SUM, COUNTROWS, RELATEDTABLE, EARLIER) | mv | MV column | |
| SUM, COUNT, COUNTA, COUNTROWS, AVERAGE, MIN, MAX, MEDIAN, X-iterators over a table | insight_formula | `sum()` / `count()` / `average()` / `min()` / `max()` / `median()` | |
| DISTINCTCOUNT, COUNTROWS(VALUES(col)), COUNTROWS(DISTINCT(col)) | insight_formula | `distinct(col)` | |
| TREATAS(key set of X filtered by c1..cn, Y[key]) with Y filtered by the same columns (scope pattern, see below) | insight_formula | `sum(if(in_<x>_scope = 1, col, 0))` | when the key set comes from the whole filter context |
| DIVIDE, IF, SWITCH, arithmetic on measures | insight_formula | formula in the measure tray | |
| CALCULATE with column filters (=, <>, IN, FILTER on one table) | insight_formula | a conditional inside the aggregate, or an insight filter | |
| ALL, ALLEXCEPT, REMOVEFILTERS, ALLSELECTED (totals, share of total) | level_based | `sum(x, groupBy(...))` | when the visual's grouping order does not fit (below) |
| ALL, ALLEXCEPT, REMOVEFILTERS on columns a slicer, page / report filter or the visual's own filter sets (tab context: `ignore_filter`) | result_set | result set without those dashboard filters; `sum(x, groupBy(...))` in the insight over it | always: the total must not change when that filter changes |
| RANKX | rank | `rank()` / `denseRank()` | |
| DATEADD, SAMEPERIODLASTYEAR, PARALLELPERIOD, PREVIOUSMONTH / QUARTER / YEAR | time_series | `ago()` | with a fiscal year end or a calendar table |
| TOTALYTD / QTD / MTD, DATESYTD / QTD / MTD | time_series | `toDate()` | with a fiscal year end or a calendar table |
| DATESINPERIOD, DATESBETWEEN (moving windows) | time_series | `ago()` / `toDate()` | always |
| STARTOF*, ENDOF*, FIRSTDATE, LASTDATE, OPENINGBALANCE*, CLOSINGBALANCE* | time_series | `ago()` / `toDate()` or a date filter | always |
| LOOKUPVALUE | lookup | `lookup()` | |
| RELATED to a table with no direct join | lookup | `lookup()` | |
| PATH, PATHCONTAINS (parent-child) | lookup | `descendantOf()` | always |
| SUMX / AVERAGEX / MAXX over VALUES / SUMMARIZE with a measure inside (per entity) | result_set | insight over a result set (none on a visual grouped by every key: see the tab classes) | |
| TOPN | result_set | insight over a result set | |
| Running total: CALCULATE with FILTER(ALL(date), date <= MAX(date)) | result_set | insight over a result set | |
| RELATEDTABLE in a measure | result_set | insight over a result set | always |
| Many-to-many relationship on the aggregated table | mv | MV | |
| Aggregates a DAX calculated table | mv | MV | |
| UNION, NATURALINNERJOIN, CROSSJOIN, GENERATESERIES, DATATABLE in a measure | mv | MV | |
| As-of / snapshot: FILTER on start <= date <= end | mv | MV | |
| SELECTEDVALUE, ISFILTERED, HASONEVALUE, ISINSCOPE | todo | presentation variable (to check) | always |
| Field parameter or what-if parameter table | todo | presentation variable (to check) | always |
| CROSSFILTER(..., None / OneWay), or TREATAS / USERELATIONSHIP whose columns or relationship are not found | todo | (decide) | always |
| A function not in this table, or DAX that does not parse | todo | (decide) | always |

When `INCORTA_RESULT_SETS=off`, every `result_set` home becomes `mv`.

**Level-based check.** `groupBy` columns must be the insight's grouping columns, the leading ones, in the same order.
For each visual that shows the measure, the columns the removal keeps must be the visual's first grouping columns.

**Ignoring a dashboard filter (`ignore_filter`, confirmed in practice).** Incorta has no per-measure "ignore this
dashboard filter": `groupBy()` changes the grouping, not the filters. So, per visual, when ALL / REMOVEFILTERS /
ALLEXCEPT (not ALLSELECTED, which keeps the slicers in Power BI too) clears a column that a slicer, a page or report
filter, or the visual's own filter sets, and the visual does not group by it, the measure's home there is
`result_set` (rule `ignore_filter`):

- Result set: group by the visual's columns plus the removed filtered columns; the base measures the formulas need
  (the leaf measures behind them); the dashboard filters on the removed columns are NOT applied to the result set;
  all other dashboard filters are.
- Insight on the result set: group by the visual's columns; apply the removed-column filters here; the total is
  `sum(x, groupBy(...))` over the columns Power BI keeps. Measures that use the measure (a gap, a value from the
  share) are computed in the same insight (home `result_set`, rule `inherits`).
- Check: "the total must not change when the <columns> filter changes".

Each visual has its own result set, so these do not count toward `TAB_MV_REUSE_MIN`. A measure another result-set
rule already decides (TOPN, per entity) keeps that design and gets a check to leave the filter out of its result
set. When no slicer or filter of the tab touches the removed columns, the measure stays `level_based`, with no
manual check. The tab class follows from the homes (result-set). In the build plan the Incorta Measures home is the
latest home over the tabs, the Result set column of Incorta Insights holds the spec, and manual check "Measures ...
(insights ...)" lists the steps.

## Build first: schema prerequisites

Some patterns do not need a different home: they need something built in the schema first. They are listed per
tab in `schema_prereqs` (and in each brief under "Build first"); they never change a measure's home or the tab's
class. A relationship function also sets `needs_check` on its measure, which keeps the home of the expression it
wraps.

| Pattern | Prerequisite type | What to build |
|---|---|---|
| A table built with Power Query steps beyond select / rename / filter | `source_mv` | The table's own MV (`<query>_MV` in the source map), before the insights that use it |
| TREATAS over several columns (SUMMARIZE(...) onto several target columns) | `schema_join` | A join between the values' columns and the target columns (a virtual relationship in Power BI). None when the source table already reaches the target through relationships |
| Key-only TREATAS(VALUES(X[k]), Y[k]), no tab slicer, filter or grain filtering both X and Y | `key_flag` | A 0/1 column `in_<x>_keys` on Y's source MV: 1 when Y[k] is among the X[k] values (EXISTS). Always a flag, never a join, unique key or not; exact, no check |
| Key-only TREATAS on a tab whose slicers, filters or grain filter both X and Y | `scope_flag` | `in_<x>_scope` on k + those columns, each mapped to the table's own column (itself, or the table's foreign key on its path to the filtered table); check "matches Power BI only when a cell is one value of each of ..." |
| TREATAS(key set of X filtered by c1..cn, Y[key]), Y filtered by the same columns | `scope_flag` | A 0/1 column `in_<x>_scope` on Y's source MV: 1 when an X row exists with the same key and the same c1..cn (EXISTS); the column pairs are listed |
| CROSSFILTER(..., Both) | `base_table` | A base table on the insight (the many side), so the filter reaches the other table |
| USERELATIONSHIP(a, b) | `alias_table` | An alias of the one-side table joined on the inactive relationship's columns; the measure uses the alias |

CROSSFILTER with None or OneWay, or a relationship function whose columns or relationship cannot be found, has no
prerequisite and stays `todo`. Prerequisites are deduplicated per measure and per tab.

**Scope pattern.** A key set built as `CALCULATETABLE(VALUES(X[key]), X[c1] = v1, ..., X[cn] = vn)` (or
`TREATAS(v, X[c])`), applied with `TREATAS(set, Y[key])` inside a CALCULATE that also filters `Y[c'1] = v1 ...` on
the same variables, is a row-level semi-join, not a join. The flag replaces the TREATAS and the measure takes the
home of what remains:

- SUMX over the scope combinations of a flagged SUM: insight_formula, `sum(if(in_<x>_scope = 1, col, 0))`;
- a ratio of such sums: insight_formula;
- AVERAGEX over the combinations: result_set, grouped by c1..cn;
- a key set built from VALUES(dimension) of the whole filter context, not per combination: the same home, plus the
  check "matches Power BI only when a cell is one value of each of c1..cn".

If Y is not filtered on every scope column, the pattern does not apply and the TREATAS stays `todo`.

A flag whose X is a DAX calculated table reads X's MV: the prerequisite carries `run_order` (X's MV, then Y's source
MV), shown under "Build first".

## Facts and dimensions

A table is a **fact** when it is on the many side of its relationships (never the one side) and a measure
aggregates it. A table on the one side (dates, products, entities, calendars) is a **dimension**, even when a measure
counts its rows. An aggregated table with no relationship is listed as **unrelated** and gets a check.

## Tab classes

| Class | When |
|---|---|
| static | No measures (text, images, slicers only): 0 measures, 0 TODOs |
| direct | Every home is schema_formula, insight_formula, lookup, level_based, rank or time_series; facts combined in one visual share a dimension used on the tab (`INCORTA_MULTI_FACT=stitch` adds "check: multi-fact"; `=mv` makes the tab tab-mv) |
| result-set | Direct except measures that need a result set |
| tab-mv | A measure with home mv, facts in one visual with no shared dimension, or one result-set measure used by `TAB_MV_REUSE_MIN` visuals or more. `why_mv` names the measures and the rule |

The class comes from the visuals. A per-entity measure (SUMX / AVERAGEX over VALUES / SUMMARIZE) shown in a
visual whose grouping holds every key of the iterator (the same column, or the other end of a relationship) runs
over one entity per cell: that visual uses an insight formula, not a result set (`measure_homes` per visual,
`collapsed_on` per measure). A measure's `tab_home` is the latest home over its visuals; the class, result-set reuse
and TODOs use it, and the report's `measures_by_home` counts the latest `tab_home` over all tabs.

A slicer's saved selection is a **default filter value** (users change it), not a filter on the data. When a slicer
does not reach a fact that has a column of the same name, the tab gets the check "Power BI ignores this slicer for
<fact>; joining on <fact>[col] would change the numbers: decide".

**Multi-fact insights (planner, `IncortaPlanner._stitch`).** An insight whose measures aggregate several facts, none
of which reaches the others through the joins, has no single base table.
- Each measure reads one fact: Incorta sets the base per measure pill, so each measure's **Base Field** is the fact it
  aggregates ("Base Field per measure: <measure> -> <fact>" in Incorta Insights) and the insight gets "check:
  multi-fact insight (stitched): compare one number with Power BI". Every grouping column and slicer of the tab must
  reach every one of those facts: a column of one fact that Power BI also applies to the other fact becomes the shared
  `<table>_<column>_Filter_MV` both facts join to; a slicer Power BI does not apply to a fact stays off it (a note).
- A measure combines facts (Total Inventory = SUM(Inventory) + SUM(GIT)): a **stacked fact MV**
  `<F1>_<F2>..._STACK_MV` (one per set of facts, reused across tabs, `_stack_route`, `incorta/stack.py`). It reads each
  fact's final MV (the prior-period MV with Row_Type when there is one): UNION ALL of the facts' rows with Source_Fact,
  the keys to the dimensions the facts share (each fact's foreign key mapped to the dimension's key, one column per
  set of foreign keys, joined to each dimension), the grouping / slicer columns of a fact (filled by every fact with a
  column of that name), `<F>_<col>` for each summed column (0 on the other facts' rows) and the other columns the
  measures read (NULL there). Formulas: a part is sum(<F>_<col>); counts, distinct counts, averages and min / max add
  Source_Fact = "<F>"; the measure's expression combines them (DIVIDE keeps its blank-on-zero rule); rank, cumulative
  and measures waiting for a decision get a result set over the stack. A slicer the stack cannot apply to a fact's
  rows (no key, no column, or Power BI does not apply it): High Manual Check "the stack drops <F> rows when <col> is
  filtered; Power BI keeps them"; a grouping column like that: the tab MV. `check_stacks` runs each stack on the saved
  rows (DuckDB): every measure on the stack = the per-fact results combined by the shared keys.
- The tab is **tab-mv** and the insight's base is `<TAB>_TAB_MV` (Needs design) only when the facts share no
  dimension used on the tab, or a grouping column cannot be applied to every fact's rows.
No data insight ends without a base.

A tab whose data visuals have no measures (a listing of columns) is **direct**, not static: it still needs an
insight. A `todo` home does not change the class; it adds a "decide" check and a TODO.

TODOs are counted per measure, never per visual: at most one TODO per measure, so a tab never has more TODOs than
measures. Tab-level points (multi-fact, a slicer that misses a fact, unrelated tables) are **checks**.

## Settings (`.env`, read only by `IncortaSettings.from_env`)

| Setting | Default | Meaning |
|---|---|---|
| `INCORTA_RESULT_SETS` | on | Insights over result sets exist (Incorta 2024.1+); off turns result_set homes into mv |
| `INCORTA_MULTI_FACT` | stitch | stitch: an insight may combine facts that share a dimension (checked); mv: such a tab gets an MV |
| `TAB_MV_REUSE_MIN` | 3 | A result-set measure used by this many visuals on one tab makes the tab an MV |

## Confirmed in practice

Rules an Incorta practitioner confirmed on real builds (not in the documentation pages below):

- **No per-measure "ignore dashboard filter".** A measure that ignores a slicer in Power BI (ALL / REMOVEFILTERS /
  ALLEXCEPT on the filtered columns) is built as an insight over a result set that leaves the filter out, with the
  filter applied in the insight over it (`ignore_filter` above). Without such a slicer, `sum(x, groupBy(...))` alone
  is right.
- **Business view formulas may reference other business view formulas.** An aggregate formula in a business view
  can use another business view formula, so a measure reused by other measures stays in the business view and the
  others reference it (`IncortaPlanner.compose`); no check is needed for it.

## Sources and what they confirm

- [Physical schema table formula column](https://docs.incorta.com/latest/concepts-physical-schema-table-formula-column),
  "Additional considerations → Aggregations": "To aggregate data in a physical schema, consider creating an Incorta
  Analyzer Table with an Aggregated Table insight … You can also aggregate data in a physical schema using a
  Materialized View." This is the source of "no aggregation in a physical schema formula column" (also in the
  project's `pbi_insights/incorta/spec.md`). The sentence "Aggregation functions are not available in physical schema
  table formula columns" was not on the aggregation page below when it was read (December 2026, latest, cloud, 6.0
  and 2024 versions).
- [Aggregation functions](https://docs.incorta.com/latest/references-built-in-functions-aggregation):
  `average`, `median`, `min`, `max`, `sum`, `count`, `distinct`. The page documents `sum(exp, groupBy)` and says
  "the sequence of the groupBy dimensions in the formula is important and should match the sequence of grouping
  dimensions in the insight". The signature is shown for `sum` only. The page also says aggregation functions "can
  take, as a second argument, the groupBy parameter".
- [Analytic functions](https://docs.incorta.com/latest/references-built-in-functions-analytic): `ago(date exp, int
  rollBack, string datePart)`, `toDate(date exp, string datePart)`, `rank(groupBy, orderBy)`,
  `denseRank(groupBy, orderBy)`, `index(groupBy, orderBy)`.
- [Miscellaneous functions](https://docs.incorta.com/latest/references-built-in-functions-miscellaneous):
  `lookup(result, key, value)` ("returns a value from a table using primary key values"),
  `descendantOf(field, value[, depth])`, `rowNumber()`.
- [Insights over result sets](https://docs.incorta.com/latest/references-visualizations-insights-over-result-sets):
  a two-step query for Top N, level of detail, running totals, moving averages and rank analysis; all
  visualizations accept a result set "as of the 2024.1.x releases"; a result set is built from a Listing or
  Aggregated table, and the final insight can use only the result set's columns. Feature Limitations: "A result set
  is limited to its insight. You cannot use the same result set for multiple insights." This is the source of the
  `TAB_MV_REUSE_MIN` rule: a result-set measure shown by several visuals needs one result set per visual, so past
  the setting the tab gets an MV instead.
- [Date functions](https://docs.incorta.com/cloud/references-built-in-functions-date): row-level date functions
  (`addMonths`, `dateTrunc`, `year`, `month` ...), usable in formula columns.
- [Base table](https://docs.incorta.com/6.0/concepts-base-table): a base table (usually the fact) fixes the join
  path of a query, allows queries across dimensions with no direct join, and handles many-to-many joins.

What these pages do **not** state:

- Fiscal years and custom calendars for `ago()` / `toDate()` are not covered by the docs: hence the time-series
  check. Verify each such measure in Incorta.
- The base-table page names many-to-many joins as something a base table can handle. The rule table still sends
  many-to-many to an MV (safer); a reviewer may move such a measure to an insight with a base table.
