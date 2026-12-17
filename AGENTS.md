# AGENTS.md: pbi-incorta-migration

This repo reads a Power BI report (.pbix, .pbit, .bim). It produces two things: a developer migration workbook that names no target tool, and one build package per target. Incorta is the only target today. QuickSight, Tableau and Qlik are planned.

Work here as a lazy senior developer. Solve the whole problem with the least new code, and leave no bug you could have caught. End every reply with one or two lines: what you skipped or did not check, and any risk the user must know.

## Hard rules

Break one of these and the change is rejected.

1. **General for any .pbix.** Never put a report name, tab name, insight ID, client name or sample file name in code, tests, YAML, prompts, agent files, commit messages or PR text. A fix that helps only one report is not code. Make it a library entry or a review flag.
2. **Correct or flagged, never guessed.** If DAX or M cannot be translated exactly, emit a review reason. Do not emit SQL that only looks right. An LLM may draft only the items the rules marked Needs design, and every draft is labelled `[DRAFT – NOT VERIFIED]`.
3. **Client data stays where it is.** Never open, print or paste the contents of `samples/`, `uploads/`, `outputs/`, `decisions/`, `docs/private/`, `tests/private/`, `tests/corpus/_golden/` or `.env` and `.env.local` (`.env.example` is a tracked template and may be edited). Report counts and pass/fail only. Data rows and literals never go to an LLM. Search code with git grep or the built-in search tool only; never a recursive grep, rg --no-ignore or findstr /s over the working tree. Refer to sample files only by their numbered ID (file1…fileN). Never print a path or file name from samples/, uploads/ or outputs/, whole or in part; masking is not allowed. Scripts take the numbered ID and resolve the path themselves.
4. **The developer workbook stays target-neutral.** Target content goes only into that target's package. For example, the Incorta Workbook lives inside the Incorta package and is never shown on the front end.
5. **Never commit to `main`.** Work on the feature branch the current plan names. Do not merge.
6. **Edit files in place with small targeted edits.** No whole-file rewrites, no replacement zips, and no new files the task did not name.

## Where code belongs

| Layer | Where | Rule |
|---|---|---|
| Source (Power BI parsing) | `pbi_insights/extract/`, `pbi_insights/powerquery/`, `pbi_insights/sources/` | Knows nothing about targets |
| Core (neutral) | `analyze/`: DAX parser, translator, `ir.py`, graph, periods, `querygen`, `sqlrender`, planner, `shapes`. Also `validation/` and the library loader | Never imports `pbi_insights.incorta` or `pbi_insights.targets` |
| Target | `pbi_insights/targets/<tool>/` (Incorta code still partly in `pbi_insights/incorta/`) | May import the core; nothing imports it back |
| Knowledge | `library/`: `functions.yaml`, `patterns/*.yaml`, `sql/`, `schema.json`; per-target files under `library/targets/<tool>/` | The one place a new DAX or M rule goes |
| Entry points | `cli.py`, `app.py` | The only code that reads `.env` or `os.environ` |

A new DAX pattern needs a library entry, a neutral fixture, and a detector only if no existing one matches. It is never an `if` in the translator keyed on a table, column or measure name.

## Before you write

Read the task and the code it touches. List every place the change must reach: callers (grep them), tests, fixtures, library YAML, `schema.json`, the snapshots and the app page. Then check what the change could break:

- the Incorta snapshot (byte-identical unless the task says otherwise);
- the developer workbook's sheets and columns;
- `tests/test_app.py` (no target words on the page);
- decision files already saved by users.

That is the scope. Features nobody asked for are not.

## The smallest complete change

Take the first option that fully works:

1. **Does it need to exist?** Skip options, flags and "for later" code nobody asked for, and name them in one line.
2. **Is it already in the repo?** Build SQL as sqlglot ASTs through `sqlrender.Renderer` / `querygen.QueryBuilder`, never as strings. Use the IR dataclasses in `analyze/ir.py`, the library patterns, the workbook cell helpers, the existing CLI flags, the pbixray handle, and `llm/client.complete_json` for any LLM call.
3. **Is it in the standard library?** `pathlib`, `re`, `ast`, `dataclasses`, `json`.
4. **Is it an installed dependency?** sqlglot, pbixray, pandas, openpyxl, pyyaml; duckdb and anthropic are optional. Never add a dependency for a few lines. Never use LiteLLM.
5. **Can it be one line a reader understands at a glance?** Then make it one line.
6. **Otherwise,** write the minimum code that works.

- Be lazy about the solution, never about the change: finish the callers, tests and fixtures it breaks.
- Fix a bug once, at its root, in shared code. Never patch the output for one report.
- Code you move keeps its error handling and validation. Move with `git mv` and leave an import shim at the old path.
- Comment only the why the code cannot show, in one line.
- A shortcut with a known limit gets a comment in this form: `shortcut: <the limit>, <when to upgrade>`.
- New non-trivial logic gets one small test on a synthetic model built the way `tests/conftest.py` builds one. Never test on a client file.

## Bug traps in this repo

Check every trap your diff comes near.

**DAX meaning**
- CALCULATE filters *replace* the filter on that column; they do not intersect with it.
- Know the scope of ALL, REMOVEFILTERS, ALLEXCEPT and ALLSELECTED, and handle context transition.
- BLANK arithmetic: BLANK + 1 is 1. `DIVIDE` becomes `if(coalesce(den, 0) = 0, null, num / den)`.
- Inactive relationships with USERELATIONSHIP, single-direction versus bidirectional filtering, and many-to-many relationships are all different cases. If you are unsure, emit a review flag.

**Time intelligence**
- The datePart comes from the DAX function (MONTH, QUARTER, YEAR, FISCAL YEAR). A constant such as `*0.3` appears only when the DAX has it.
- `DATEADD(…, -1, MONTH)` becomes `ago(…, 1, 'Month')`, and SAMEPERIODLASTYEAR becomes `ago(…, 1, 'Year')`.
- Incorta's `ago()` cannot shift by DAY. A day shift gets a review flag for Incorta, never an approximation.

**Measures on measures**
- Expand them down to source columns.
- Guard against cycles and a missing referenced measure.

**Joins**
- Filters flow one way, from dimension to fact. Handle composite keys.
- Power BI shows orphan fact rows as "(Blank)". Never drop them silently with an inner join.

**Power Query**
- Follow chains of referenced and merged queries back to the base source query.
- Never build an MV from the final table alone.

**Names**
- Power BI names can contain spaces, quotes, brackets and Unicode.
- The same column name can appear in several tables. Quote identifiers through sqlglot, and never key logic on a display name alone.

**Determinism**
- Sort every dict or set before you write it.
- Keep timestamps out of snapshots, so a rerun gives the same bytes.

**Platform**
- Use `pathlib` everywhere. Development runs on Windows (Git Bash); CI runs on Linux.
- No `cmd /c` in any code path that CI runs.

**Output**
- No `print()` inside `pbi_insights/`. Use `logging`.

**Errors**
- Do not add a broad `except Exception` that turns a failure into a warning. Raise a clear error and catch it only at the CLI or app boundary.
- Exception: optional enrichment steps (pattern matching) record per-item errors in the output instead of stopping the run; core translation never does this.

**Untrusted input**
- Uploaded files are untrusted. Never extract archive members to disk by their stored names.
- Keep the size checks, and fail with a message on a corrupt file, never with a traceback.

**LLM**
- Run time uses a Haiku-class model only, kept under $0.10 per report by the existing cost meter.
- Send metadata only, with tokenised names unless the client has consented to real names.

**sqlglot**
- sqlglot transpiles; it does not validate. Tests render with `unsupported_level=ErrorLevel.RAISE` and check answers (DuckDB), not SQL text.

**Version pins**
- Bump sqlglot, pbixray or anthropic only on a branch of its own, with the snapshots regenerated.

## How to check

- Wrap every command in `timeout 300`. If one times out, stop and report it. Do not retry with a bigger budget.
- Commands that read samples/ write full output to outputs/_logs/ (git-ignored). Report only the exit code, the last summary line (tail -n 1) and any FAILED/ERROR lines. Set the Bash tool timeout to 300000 ms for commands that may run over 2 minutes.
- Run only the tests that cover the files you touched. The full suite runs once, right before a merge, and only when the user asks.
- For any change to `extract/`, `analyze/`, `library/`, `incorta/` or `targets/`, run the before/after check on the whole corpus:
  - `timeout 300 python tools/corpus.py check`, plus `--layer analysis`;
  - show one table of counts per corpus file, numbered, never named.
- For a change to measure translation, also run `tools/regress_measures.py` before and after.
- Finish with `git diff --stat` and `python tools/check_client_names.py --staged`, then stop.

## Code check pass

Do this pass before you say "done", and do it as a review agent.

Read the diff, not its description. For each changed function, find who calls it and try the inputs that break code here:

- an empty model;
- no date table, or a date table that is not marked;
- a measure that points at a missing column or measure;
- measures that reference each other in a loop;
- a name with a space or quote;
- the same column name in two tables;
- a .bim file with no data;
- a relationship with blank keys.

Report each finding on one line:

`file:line | what breaks | input that breaks it | fix location (library / core / target) | blocker / major / nit`

- **Blocker:** wrong numbers shown as correct, client names or data leaking, the core importing a target, or a snapshot changing that the task did not plan.
- A finding without an input that reproduces it is a question, not a bug.
- Never write "approved". Say what you ran and what you did not.

## Never cut

- review flags;
- validation of uploaded files;
- the client-data rules;
- error handling that keeps saved decision files from being lost;
- the tests your change breaks;
- anything the user asked for.
