# PBI Extraction Insights

Local web app + CLI that decodes a Power BI file (.pbix / .pbit / .bim) and writes a migration workbook
(Excel) and, optionally, a build package for rebuilding the report in Incorta. Targets: Incorta today; QuickSight and Tableau planned
(stubs under pbi_insights/targets/). Rules for agents are in AGENTS.md: @AGENTS.md
This file is a starter: grow it as the project grows (decisions, conventions, gotchas).

## Commands (Windows, from the project folder with .venv active)
- Set up: `python -m venv .venv`, `.venv\Scripts\activate`, `pip install -r requirements.txt -r requirements-dev.txt`
- Web app: `python app.py` then open http://127.0.0.1:5001 (or double-click `run.bat`)
- CLI: `python -m pbi_insights samples\MyReport.pbix --out outputs [--data] [--incorta [--reconcile [saved]]]`
  (`--reconcile` needs the report open in Power BI Desktop and `PBI_CHECK_MCP_CMD` / `PBI_CHECK_MCP_ARGS` in `.env`,
  see `.env.example`; `--reconcile saved` reuses the truth CSVs of an earlier run)
- Tests: `python -m pytest -q` (put real files in `samples/` to also run the sample test)

## How it works
`pbi_insights/pipeline.py` runs these steps; each lives in its own module:
1. `sources/pbix_file.py` (`PbixFileSource.open` -> `SourceBundle`: report, model, sources, data, provenance) runs
   steps 1-3. `extract/package.py` opens the zip. `extract/layout.py` reads pages, visuals, fields, filters, sorts
   (legacy `Report/Layout` and PBIR). Visual IDs are `<page prefix>-<nn>`, e.g. `OV-02`.
2. `extract/model.py` reads the semantic model: VertiPaq via pbixray for .pbix, TMSL JSON for .pbit/.bim.
3. `extract/mquery.py` decodes Power Query M (connector, server, database, native SQL, renames, types);
   `extract/sqllineage.py` parses the native SQL with sqlglot (objects, column lineage, risky patterns).
4. `analyze/dax_parser.py` -> `analyze/dax_translate.py` -> IR (`analyze/ir.py`) -> `analyze/sqlrender.py`. The IR
   contract: `ir.to_json` / `from_json` (`IR_VERSION`, `pbi_insights/contracts/ir.schema.json`), and `ir.fingerprint`
   (shape hash, no names or literals); the inventory JSON writes the IR this way, plus `ir_version` and `provenance`.
   The core reviews only what the DAX cannot express (`Translation.source_reviews`); a target's own limits are its
   `gaps(ir, functions)`. Translator notes are neutral; Incorta's wording is `targets/incorta/adapter.note_advice`
   (shown in its package, kept in `data["incorta"]["advice"]["measure_notes"]`).
5. `analyze/planner.py` + `analyze/querygen.py`: one build plan and one reference SQL query per visual.
6. `analyze/sources.py` (target views), `analyze/findings.py`, `analyze/formulas.py` (tool drafts),
   `analyze/profile.py` (optional: profile saved data, test-run every query on SQLite).
7. `report/workbook.py` (the Excel file). `report/webview.py` turns a run's JSON export into the web page's
   data (counts, review measures grouped by blocking pattern with «» marks, MV build plan, findings); `app.py`
   caches it in `outputs/<run>/meta.json`, keeps "Mark as done" flags in `done.json`, and serves
   `/api/history` (runs grouped by file, with a diff). Page: `templates/components/*.html`,
   `static/css/tokens.css` (all colours and fonts, fonts bundled in `static/fonts/`), `static/js/app.js`.
8. `incorta/` (with `--incorta`): `plan.py` applies `incorta/spec.md` to the analysis (source map, joins,
   formula columns, MVs, business schema, measures, insights, decisions, manual checks); `sparksql.py` writes
   MV Spark SQL; `package.py` writes the SQL files, design PDF, DAG PNG, the Incorta Workbook and the zip.
   Two workbooks: the migration workbook (`report/workbook.py`, for developers: Plan, Tabs, Insights, Insight
   Lineage, Sources, Columns, Relationships, Measures, Insight SQL, Data Profile, Appendix sheets; with --incorta the
   Plan sheet says in one line that the build is in the package) and the Incorta Workbook
   (`<slug>_incorta_workbook.xlsx`, `incorta/sheets.py`: Overview, then `SHEETS` in build order), a file of the
   package only (the page links the zip, never the Incorta Workbook on its own).
   Power Query: `powerquery/mlang.py` parses M into a tuple AST; `powerquery/graph.py` (`QueryGraph`, neutral:
   refs, navigation split, order, unique names from a `namer` callable) orders the queries by their references;
   `m2sql.py` translates each query step by step to Spark SQL (Rel = the table so far, one CTE per group of steps)
   and `PowerQueryGraph(QueryGraph)` names them for Incorta (one physical table per external source, one
   `<query>_MV` per query with steps); `verify.py`
   runs each MV in DuckDB on the rows saved in the .pbix (`check_graph`, `run_query`, `run_chain`).
9. Tabs (with `--incorta`, step "Classify tabs"): `analyze/shapes.py` (core) matches each measure and calculated
   column to library patterns with no home (`Shapes.match` -> `PatternMatch`, the analysis output's `pattern_matches`)
   in the tab context of `analyze/tabs.py` (`TabModel`: usage, grouping, slicers, table roles);
   `targets/incorta/homes.py` (`HomeEngine(Shapes)`) is the one rule engine for measure homes (plan.py keeps tables,
   joins, MVs and the formula `placement`); `targets/incorta/tabs.py` (`TabAnalyzer(TabModel)`) classifies each tab
   (static / direct / result-set / tab-mv) with checks and schema prerequisites. `plan.classify_tabs` fills the
   "Incorta Tabs" and "Schema Prereqs" sheets; key / scope flags (TREATAS over a key set) become 0/1 columns on Y's
   source MV (`_flag_columns`, `flag_sql`, checked on saved rows by `check_flags`); the package gets `tabs/`
   (tab-closure.json, one brief.md per tab). Rules: docs/INCORTA_CAPABILITIES.md.
10. Reconcile (with `--incorta --reconcile`, after "Classify tabs"): `validation/` is the neutral reconcile
   (`run_reconcile(plan, data, emulator_factory, truth, accepted=, namer=)`, truth `DesktopTruth` / `SavedTruth`,
   `TruthUnavailable`); `reconcile/__init__.py` passes the Incorta pieces (emulator, `decisions.accepted`, `ident`) with
   the old call. `validation/truth.py` asks the open Power BI
   Desktop (stdio MCP client, no extra dependency) one `SUMMARIZECOLUMNS` per insight and variant (no slicer, then
   each dashboard filter of the tab at its first value) and saves `outputs/<stem>_truth/<insight>__<variant>.csv`;
   `targets/incorta/emulate.py` runs the Incorta build in DuckDB on the saved rows (derived MVs in run order, then each
   insight: base + joins child -> parent, filters, the Incorta formula through `targets/incorta/emulate_formula.py`;
   result set = CTE, Base Field per measure = one query per fact); `validation/compare.py` joins on the grouping
   values (0.01 abs or 1e-6 rel) -> Match / Match (blank shown as 0) / Extra rows in Incorta / Differs / Missing
   rows / Not run. The insight's "Reconciled" cell is its worst variant; "Reconciliation" sheet; Overview counts. Rows
   stay in the CSV files and the workbook: summary, warnings and logs carry counts only (the AI layer reads the
   summary).
   Details: docs/RECONCILE.md.
   Offline oracle (`tools/daxsql_oracle`): a stdio MCP server that answers connection_operations (ListLocalInstances /
   Connect: one instance per .pbix in `--folder`, titled with the file name) and dax_query_operations Execute by
   compiling the DAX with dax-sql to DuckDB SQL over the .pbix rows (exported once to `--cache` as model.bim + parquet;
   bare [Column] refs in measures are qualified to 'Table'[Column]). A fast pre-check on any machine; Power BI Desktop
   stays the sign-off. A dax-sql error becomes "Not run" with that reason.
11. Decisions: `incorta/neverblank.py` (end of `build()`) finds measures that keep a value for a dimension member
   without fact rows (rank, ALL() benchmark, HASONEVALUE, blank-as-0 arithmetic; a Total counts only when it clears
   that dimension's filter, by `RelGraph.removal`) and writes one Decision Log entry per (fact, dimension) with
   `accepts`. `incorta/decisions.py` applies `decisions/incorta/<stem>.json` (`pipeline.decisions_file`; the old
   `decisions/<stem>.json` is read with a warning until `tools/migrate_decisions.py --move`; git-ignored, client
   material; keys = the entry's
   `key`: rule id + the objects it is about, `decisions.key()`, never its text or D#; older topic keys still read,
   `tools/migrate_decisions.py` rewrites them): Status "Decided" with owner, date, choice. A recorded key that matches
   no entry is "recorded decision not applied: <key>" (plan, warnings, Decision Log, corpus reconcile), never silent.
   Every `planner.decision()` call passes `rule=` and `about=`. A decided choice (a) turns the differences it covers
   into "Accepted difference (D#)" in the reconcile; any other difference on the insight still counts. A rule guard
   that fires goes to `plan["rule_errors"]` (warnings, corpus output), never only to the log.

12. Pattern library (`library/`, read by `pbi_insights/library`: `lib()`, `T(pattern, key, **fields)`): the rule
   table, function groups, homes, tab classes, every check / note / placement / decision text and the SQL templates
   (`library/sql/`) are data; the engine keeps the detectors, the verification queries and the Power Query texts.
   `library/schema.json` validates it (`tests/test_library.py`). How to add a pattern: docs/PATTERN_LIBRARY.md.
   Corpus: `python tools/corpus.py golden | check | hits | reasons | stable | evidence | reconcile` (planner output of every samples/ file
   in tests/corpus/_golden/, git-ignored; `tests/corpus/test_corpus.py` compares; hits / reasons (todo and MV measures
   by rule id and DAX functions) -> outputs/pattern_hits/; stable runs two PYTHONHASHSEED values and compares).
   The corpus tests are marked `corpus` (slow): `python -m pytest -q -m "not corpus"` skips them.

## Conventions
- Robustness (any legal .pbix must produce a workbook): every model leaves the readers through
  `extract.model.normalize_model` and every layout through `extract.layout.normalize_report` (names are
  non-empty str, no pandas NaN / numpy values, unnamed items dropped with a warning). The DAX and M
  translators never raise: unexpected shapes become `Review` / `Unsupported`. Each workbook sheet, each
  visual plan and each package file is guarded: a failure becomes a warning on the page ("Not written" sheet,
  a SQL file that says so), never a stopped run. Check data (`analyze/profile.py`): the SQLite copy of a table makes
  every value bindable (`_sqlite_frame`: Decimal -> float, other types -> text); of two columns that differ only in
  case one is left out and every insight whose SQL reads either name is "Not run"; a
  table that still cannot load is "Not loaded: <error>" and its insights "Not run"; a failed SQLite plan makes every
  insight "Not run"; a failed `data_checks()` is a page warning and the run goes on. When a guard fires, fix the root cause and add the case to
  `tests/test_robustness.py` (odd names, missing names, broken DAX/M, randomized mutations).
- Correct or flagged, never guessed: anything the translator cannot reproduce exactly becomes a
  `Review(reason)`, and the insight's approach becomes "Needs review".
- Generated SQL targets one view per Power BI table (`vw_<table in snake_case>`), LEFT JOIN from the many side.
- Keep DAX semantics (filter context, BLANK, one-way filters, grain). See the dax-to-sql skill.
- Manual Checks: `IncortaPlanner.check(..., rule=<pattern id>, cause=<reason without the affected lists>, insights=, measures=)`.
  The "Manual Checks" sheet is one row per (rule, cause) (`plan.group_checks`, High -> Low, then by count); each check
  stays in "Manual Check Detail". A new check without a cause groups by its issue text.
- Workbook text is data: write cells through `_set`/`_sheet` (strips illegal characters, blocks formulas).
- Output never follows a set's order (Python orders strings by a per-process hash): sort first, by model order or by
  name. `python tools/corpus.py stable` and tests/test_stable_output.py catch a set that reaches the output.
- Python 3.10+, type hints, no new heavy dependencies without a reason.
- Power Query semantics to keep: joins match nulls (`<=>`), Table.Combine unions by column name, Table.Distinct
  keeps the first row, `null = x` is false, try/otherwise catches errors not nulls, untyped (any) columns are
  text in Power BI. A step the translator cannot express raises `Unsupported(reason)`: the MV is Needs design,
  never a guessed SQL. Test new M patterns in tests/test_m2sql.py with `run_chain` on small frames.
- Incorta rules: a physical formula column cannot aggregate or use another formula column of the same table
  (repeat the logic or move the table's calculated columns to an MV); joins go child to parent with a unique
  parent key; one MV per grain.
- Filter reach (`IncortaPlanner._filter_reach`): every slicer must reach every insight of its tab (the filter's object
  is the base or a parent of it through the joins). Fixes: an insight MV carries the column and joins to the filter
  table's key or `<table>_<column>_Filter_MV`; otherwise the base becomes a table the visual aggregates that reaches
  it; what is left is a Manual Check. `plan["filter_reach"]` keeps the pairs before and after the fix.
- Insight MVs store additive parts, never finished non-additive values (`_mv_parts`, `MVPartFormula`): ratio
  `_num` / `_den`, average `_sum` / `_cnt`, MIN / MAX kept, a distinct count's key in the grain + `_has`. The insight
  formula reads sum() of a part the extra grain columns split and max() of one they repeat. No additive form (or rows
  that would drop out of the MV): finished values, and carried dashboard filters become single-select (High check).
- A measure keeps its own home (`HomeEngine._decide`): an mv measure it uses is read from `<Y>_MV` (additive parts,
  `IncortaPlanner._mv_read_mv`), a todo one makes its status "Blocked by [Y]" (`is_open()` treats it as Needs design);
  only insight-level homes (lookup ... result_set) pass up. A many-to-many crossing is a prerequisite, never a home.
- Period to date (TOTALYTD / TOTALQTD / TOTALMTD, CALCULATE with DATESYTD / DATESQTD / DATESMTD; library time_shift.yaml
  `period_to_date`, `library/sql/period_*.sql`): TimeShift(todate) with `year_end` (a DAX year-end other than 12/31) and
  `joins` (fact -> date table, `_ptd`); `ir.ptd_ready` = translated (pattern "Time intelligence (period to date)",
  Medium, not an SQL gap). Engine keys stay "Year"/"Quarter"/"Month"; Incorta datePart only on output (`date_parts`:
  MONTH / QUARTER / YEAR / FISCAL YEAR + a Manual Check that the CMC Fiscal Year start = the day after the year-end;
  every toDate() incl. hand-written ones). Generic SQL: one subquery per aggregate, anchor = MAX(date) of the date
  table in view; Insight SQL (`QueryBuilder._period_to_date`): grouped by the date table at the period's grain or
  finer = running total per period driven by the date table (`_ptd_running`), else a window filter on each aggregate
  (`_ptd_window`, `sqlrender.ptd_hooks`); SQLite test run: `PTD_START` in profile.py. Stays a review: a year-end that
  is not a literal "m/d", a date argument that is not a column, no / inactive date relationship, date on the fact.
- "Joins used" (Measures, Incorta Measures): `RelGraph.join_lines(tables)` over the tables the measure and its
  dependent measures read (`Planner._tables_read`), model order; no active relationship = a line that says so.
- Hand-written date filters (`analyze/periods.py`: period to date, a whole period back) are TimeShift, never a running
  total or ignore_filter; per insight toDate() / ago() at month grain or finer, else the period MV (`<fact>_PM_MV` with
  period copies, PERIOD_MV_MAX_ROWS, `check_pm`). Slicers on tables with no active relationship are prompts only.
  A count of date-table rows in the anchor's period (no fact) is a column of the date table's MV read with max()
  (calendar_period_count, `_calendar_columns`, `check_calendar`), never ignore_filter.
- Library evidence: each pattern's `verified` counts come from `python tools/corpus.py evidence` / `reconcile` (golden
  plans + corpus reconcile results); never edit them by hand. Status candidate / seen / verified / disputed
  (`Library.rule_status`; a difference counts for the rules of the measures that differ, accepted ones apart). Only
  candidate rules that decide a measure home or the insight's own base / MV mark the insight; prerequisites are marked
  on their Schema Prereqs row (`evidence.marks` in targets/incorta/capabilities.yaml). The planner records the insight-level
  rules it applies in `plan_rules`; a rule the counters cannot see reads 0 by mistake: record it, do not guess.
- Corpus reconcile (`python tools/corpus.py reconcile [--refresh | --saved]`, `reconcile/corpus.py`): one file at a
  time, Desktop started and closed by the run (settings PBI_DESKTOP_* / PBI_RECONCILE_* in .env.example); finished
  files resume from `<stem>_truth/_done.json`; a limit or gap is "Not run: <reason>", grouped by
  `validation/gaps.py` (limits, truth) then `reconcile/gaps.py` (the Incorta emulator's gaps).
- Date tables (marked, or a calendar: one row per date, snowflaked only to lookups) are dimensions, never a base by
  fact rules, and the base is never picked by name order (`_choose_base`).
- Multi-fact insights (no fact reaches the others): a Base Field per measure = the fact it aggregates, with every
  grouping column / slicer reaching every fact (shared `<t>_<c>_Filter_MV` only where Power BI applies the column to
  that fact). A measure over several facts: the stacked fact MV `<F1>_<F2>_STACK_MV` (`_stack_route`,
  `incorta/stack.py`: UNION ALL, Source_Fact, shared keys, `<F>_<col>` parts; checked by `check_stacks`). Tab MV only
  when the facts share no dimension used on the tab or a grouping column misses a fact (`_to_tab_mv`). Every data
  insight has a base table or Base Fields.
- Per-row aggregates in calculated columns are `CorrAgg` in the IR (window or grouped subquery); LOOKUPVALUE is
  `Lookup`, time intelligence `TimeShift`, RANKX `Rank`, ALL / REMOVEFILTERS / ALLSELECTED / ALLEXCEPT `Total`. Plain
  SQL still flags TimeShift and Rank for review; the Incorta formulas cover them.
- Filter removal is decided by one function, `RelGraph.removal` (DAX expanded tables: many -> one, recursively), used
  by the translator, the window partition, the slicer flag and Incorta's groupBy(). Rules F0-F8 and the "not
  supported yet" list are in docs/plan_a_logic.md; the shapes are tested in tests/test_filter_removal_matrix.py
  (DuckDB vs pandas). Run `python tools/regress_measures.py --data` after changing the translator.
- No client names in git: code, tests and committed docs use neutral names; notes about a client report go to
  docs/private/ (ignored). `python tools/check_client_names.py --staged` before committing.

## Data handling
- `uploads/` and `samples/` hold client files: never commit them, never paste their data into chats or docs.
- `decisions/` holds recorded decisions per client report (owners, choices): git-ignored, never commit.

## Claude Code helpers in .claude/
- Skills: `extract-pbix` (run and summarise a file), `dax-to-sql` (extend the translator),
  `add-workbook-sheet` (change the Excel output), `build-incorta-package` (generate and review the package).
- Agent: `dax-sql-reviewer` (checks generated SQL against DAX semantics).

## Roadmap / open items
- Fine-grain the workbook layout with the team (it follows the Retail Analysis Sample Phase 1 plan).
- Time intelligence: period to date and period back / forward are translated (DATEADD / SAMEPERIODLASTYEAR /
  PARALLELPERIOD / PREVIOUSxxx / NEXTxxx by month, quarter, year -> TimeShift(ago), `ir.ago_ready`; Incorta
  ago(d, rollBack, "PART"), generic SQL by DATEADD's month-end rule, library time_shift.yaml + sql/period_back*.sql;
  a DAY shift or a shift inside a shift by another period translates in the core as a generic SQL gap; Incorta
  flags it through `TargetAdapter.gaps` / `targets/incorta/capabilities.py`, and its formula writer refuses it).
  Still open: a DATESxTD used as the table of an iterator (AVERAGEX(DATESYTD(...), ...)).
- Incorta plan round trip: read an edited Incorta Workbook back (approved rows) and regenerate the package.
- TOPN-style measures (Top N share) have no automatic Incorta home: Decision Log + manual design.
- Thin reports (live connection) have no model inside: export a .pbit or use the model's own .pbix.
- Reconcile does not emulate yet: ago() / toDate() / lookup(), hand-built tab MVs, listing tables without a
  measure, visuals with a Top N or measure filter (all reported as Not run with the reason).
