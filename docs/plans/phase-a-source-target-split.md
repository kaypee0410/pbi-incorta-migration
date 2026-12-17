# Phase A: split source, core and targets

This is the working spec for Phase A only. It replaces the Phase A section of the larger RefactorIQ plan. Phase B (packaging) and Phase C (RefactorIQ) are out of scope here.

## Goal

Sort today's code into three layers that only connect one way: **source** (reading Power BI) → **neutral core** (what the report means) → **targets** (one folder per BI tool). Incorta stays the only working target, and **its output stays byte-identical** through every task. QuickSight and Tableau get stub folders that later work can start from.

**Not in Phase A:**
- packaging, APIs, MCP or containers;
- any RefactorIQ work;
- working QuickSight or Tableau output;
- splitting the `IncortaPlanner` class in `incorta/plan.py` (3,605 lines, 42 shared attributes). It moves whole later.

## How this phase runs

- **One branch, `refactor/phase-a`,** created from an up-to-date `main`. Never commit to `main`.
- **One commit per task, in order A0 → A10,** with the message `A<n>: <task title>`. Each task ends green, so any commit can be reverted or used with `git bisect`.
- **One Claude Code session per task** (prompts in Appendix B). The session stops after the commit so you can review.
- **The full test suite runs once,** at the end of Phase A, before the pull request. Never merge without your review.
- Every command is wrapped in `timeout 300`. If one times out, stop and report it; do not retry with a bigger budget.
- Report corpus results as **counts per numbered file**, never with file, report or client names.

## Before you start (once, on `main`)

1. `git checkout main && git pull`
2. Check that the corpus is present: `ls samples | wc -l` should be more than 1. (`samples/` is git-ignored and holds your local .pbix files.)
3. Check that the Incorta snapshot exists: `ls tests/corpus/_golden/*.json | wc -l`. If it prints 0, run `timeout 300 python tools/corpus.py golden` on `main` first. It is git-ignored, so nothing is committed.
4. Check the layout test's tag: `git tag -l v0.2.0`. If nothing prints, `test_incorta_workbook_layout.py` skips itself; just note it.

**Known failures before Phase A:** `test_explain_llm.py::test_web_app_passes_the_checkbox` (em dash decoding on the web page; fails on main too; fix later on its own branch).

## The check every task uses

From A1 on there are two snapshots per corpus file:
- **analysis:** the neutral core's output;
- **incorta:** today's build plan.

A pure refactor leaves both "same". Only these planned changes are allowed:

| Task | Analysis snapshot | Incorta snapshot |
|---|---|---|
| A0, A1, A2, A3, A7, A8 | Same | Same |
| A4 | Only the removed tool-hint keys (plans[*].incorta etc., measures[*].formulas) and the neutral text of findings[*].recommendation and the 2 decisions | Same |
| A5 | Only the neutral text of measures[*].notes from PATTERN_NOTES | Same |
| A6 | Only the new `pattern_matches` key | Same |
| A9 | Only the new contract fields | Same |
| A10 | Only day-shift and mixed-shift measures, and the neutral text of the affected measures[*].notes | Same |

Commands: `timeout 300 python tools/corpus.py check` (Incorta) and `timeout 300 python tools/corpus.py check --layer analysis` (from A1).

---

## Task A0: Repo rules for agent work

**Why:** Claude Code reads `CLAUDE.md` in every session. Its lines 3–5 say "Incorta only … no QuickSight/Tableau output", which contradicts A2 and A4. And `.claude/settings.json` blocks reads only of `.env`, `.env.local` and `uploads/**`, so an agent can open `samples/` and the snapshots.

**Files:**
- Create: `AGENTS.md` (the text of Appendix A, exactly)
- Create: `.claude/hooks/check_names_before_commit.py`
- Create: `tests/test_agent_guardrails.py`
- Modify `CLAUDE.md`. Replace the two sentences starting "Incorta only:" with:
  `Targets: Incorta today; QuickSight and Tableau planned (stubs under pbi_insights/targets/). Rules for agents are in AGENTS.md: @AGENTS.md`
  (`@AGENTS.md` asks Claude Code to load that file; if your version ignores it, the sentence still points there.)
- Modify `.claude/skills/dax-to-sql/SKILL.md` line 21. Change "(the pipeline keeps only Incorta)" to "(target-specific formulas move under pbi_insights/targets/ in Phase A)".
- Modify `.claude/settings.json`. Keep every existing entry, then:
  - add to `deny`: `Read(./samples/**)`, `Read(./outputs/**)`, `Read(./decisions/**)`, `Read(./docs/private/**)`, `Read(./tests/private/**)`, `Read(./tests/corpus/_golden/**)` (same form as the existing `Read(./uploads/**)`);
  - add to `allow`: `Bash(timeout 300 python -m pytest *)` and `Bash(timeout 300 python tools/corpus.py *)`;
  - add a `hooks` block:

```json
"hooks": {
  "PreToolUse": [
    {
      "matcher": "Bash",
      "hooks": [
        {
          "type": "command",
          "if": "Bash(git commit *)",
          "command": "python \"${CLAUDE_PROJECT_DIR}/.claude/hooks/check_names_before_commit.py\"",
          "onFailure": "block"
        }
      ]
    }
  ]
}
```

**Hook behaviour.** It reads JSON on stdin; the command is at `tool_input.command`.
- If the command does not start with `git commit`, it exits 0.
- Otherwise it runs `python tools/check_client_names.py --staged`. If that exits non-zero, the hook writes the checker's message to stderr and **exits 2**.
- Any exception in the hook also **exits 2**, so a crash blocks the commit.

In Claude Code only exit 2 blocks a tool call. Any other non-zero exit, or a crash, lets the call through unless `onFailure` is `block`, which needs Claude Code v2.1.295 or later (Claude Code hooks docs). Check your version with `claude --version`.

**Steps:**
- [ ] 1. Write `tests/test_agent_guardrails.py`:
  - `test_deny_list_covers_client_folders`: loads `settings.json` and checks each new deny entry is present.
  - `test_hook_allows_non_commit`: stdin is a Bash `ls` command; expect exit 0.
  - `test_hook_blocks_when_checker_fails`: the checker is replaced by a stub that exits 1; expect exit 2.
  - `test_hook_blocks_on_crash`: stdin is not valid JSON; expect exit 2.
- [ ] 2. Run `timeout 300 python -m pytest -q tests/test_agent_guardrails.py`. Expected: FAIL.
- [ ] 3. Make the file changes above.
- [ ] 4. Run `timeout 300 python -m pytest -q tests/test_agent_guardrails.py tests/test_client_names.py`. Expected: PASS.
- [ ] 5. Commit `A0: agent rules, client-folder guardrails, commit hook`. The hook runs on this commit, which is its first real test.

---

## Task A1: Two-layer snapshot (safety net)

**Files:** Modify `tools/corpus.py` and `tests/corpus/test_corpus.py`. Nothing in `pbi_insights/`.

**What to build:**
- Add `--layer {incorta,analysis}` (default `incorta`, which is today's behaviour) to the `golden`, `check` and `stable` commands.
- The analysis layer is `pipeline.analyze(path, Options())`:
  - with the keys `graph`, `naming` and every key starting with `_` removed;
  - with volatile values stripped the same way the current snapshot strips them;
  - written with `_jsonable` and `sort_keys=True`.
- `run_one` writes **both layers from one parse**, so the corpus is read once.
- Crashes are recorded in the analysis layer the same way as in the Incorta layer.
- Analysis files go to `tests/corpus/_golden/analysis/`. Confirm it is git-ignored with `git check-ignore -v`.

**Steps:**
- [ ] 1. Add `test_analysis_layer_matches_golden` (marked `corpus`; it skips when no analysis snapshot exists).
- [ ] 2. Run `timeout 300 python -m pytest -q tests/corpus/test_corpus.py -m corpus`. Expected: the new test SKIPs.
- [ ] 3. Implement.
- [ ] 4. Run, in order:
  - `timeout 300 python tools/corpus.py stable --layer analysis` (must match). If it fails, fix the ordering at its source in this task, as its own small step, before going on.
  - `timeout 300 python tools/corpus.py golden --layer analysis`
  - `timeout 300 python tools/corpus.py check --layer analysis`
  - `timeout 300 python tools/corpus.py check`

  Expected: "same" for every file on both layers. Taking the snapshot on this branch is fine, because A1 doesn't touch `pbi_insights/`.
- [ ] 5. Commit `A1: target-neutral analysis snapshot`.

---

## Task A2: Target registry, Incorta adapter, QuickSight and Tableau stubs

**Files:**
- Create: `pbi_insights/targets/__init__.py`, `targets/base.py`, `targets/registry.py`, `targets/incorta/__init__.py`, `targets/incorta/adapter.py`
- Create the stubs: `targets/quicksight/{__init__.py, README.md, capabilities.yaml}` and `targets/tableau/{__init__.py, README.md, capabilities.yaml}`
- Modify: `pbi_insights/pipeline.py` (the Incorta block in `run()` becomes a loop over targets), `pbi_insights/cli.py`
- Test: `tests/test_boundaries.py`, `tests/test_target_registry.py`

**Interfaces:**
- In `targets/base.py`:
  - `class TargetAdapter(typing.Protocol)` with `name: str`, `plan(data: dict, settings: dict) -> dict`, `apply_decisions(plan: dict, path: Path) -> int`, `write_package(plan: dict, data: dict, out_dir: Path, stem: str) -> dict` and `emulator(plan: dict, frames: dict) -> object | None`.
  - `class Support(enum.Enum)`: `UNKNOWN`, `UNSUPPORTED`, `NOT_IMPLEMENTED`, `VERSIONED`, `FULL`.
- In `targets/registry.py`: `register(name, factory)`, `get(name)` (raises `KeyError`) and `names() -> list[str]`.
- `Options.targets: tuple[str, ...] = ()`. `Options.incorta=True` maps to `("incorta",)`.
- CLI: `--target NAME` (repeatable). Every existing `--incorta*` flag keeps working.
- The Incorta adapter only calls the existing `build_plan`, `classify_tabs`, `decisions.apply` and `write_package`, in today's order. `data["incorta"]`, `data["summary"]["incorta"]` and `Result.incorta_zip` stay exactly as today. No module moves.

**Stubs:**
- They are **not registered**: `--target quicksight` gives "unknown target".
- They contain no runnable code: each `__init__.py` is one docstring line, "Planned target: not registered; nothing imports this package."
- `README.md` and `capabilities.yaml` are copied from **Appendix C**, keeping every [V]/[I]/[U] mark and URL. Nothing is invented.
- Each `capabilities.yaml` entry is `{support: unknown, proven: false, doc: V|I|U, source: "<url or empty>", note: "<text from Appendix C>"}`. `proven` becomes true only when a reconcile run shows matching numbers.

**Steps:**
- [ ] 1. Write the tests:
  - `test_core_never_imports_targets`: parses every `.py` under `pbi_insights/extract`, `analyze` and `library` with `ast`; no import may start with `pbi_insights.targets` or `pbi_insights.incorta`.
  - `test_registry_has_incorta`.
  - `test_planned_targets_not_registered`: `names() == ["incorta"]`, and `get("quicksight")` raises `KeyError`.
  - `test_planned_target_capabilities_valid`: every entry has `support: unknown` and `proven: false`, and the keys match Appendix C's list.
- [ ] 2. Run them. Expected: the registry and stub tests FAIL; the boundary test PASSES (keep it that way).
- [ ] 3. Implement.
- [ ] 4. Run `timeout 300 python -m pytest -q tests/test_pipeline.py tests/test_incorta.py tests/test_app.py tests/test_boundaries.py tests/test_target_registry.py`, then both corpus checks. Expected: PASS; both layers "same".
- [ ] 5. Commit `A2: target registry, Incorta adapter, planned-target stubs`.

---

## Task A3: Developer workbook drops the duplicate Incorta columns

**Files:** Modify `pbi_insights/report/workbook.py` only. Tests: `tests/test_incorta_workbook_layout.py`, `tests/test_plan_sheet_incorta.py`; create `tests/test_workbook_neutral.py`.

**What to change:**
- Remove the duplicate columns "Incorta class" and "Why MV" (Tabs sheet), "Incorta formula" (both Measures sheet variants) and "Incorta" (Build Plan sheet) from `report/workbook.py`. They already exist in the Incorta Workbook ("Incorta Tabs", "Incorta Measures", "Incorta Insights"), so nothing is added there and no `report/xlsx.py` is created.
- Replace the Plan sheet's `incorta_package_line` text with a neutral pointer: "Each selected target's build is in its own package, next to this workbook (one folder and one zip per target)."
- Rewrite the approach text "(an MV in Incorta)" (`workbook.py` ~line 42) to "(a pre-built table in the target)".

- [ ] 1. Change the tests:
  - `test_incorta_workbook_layout.py`: the developer workbook may differ from v0.2.0 by exactly these four removed columns and nothing else; the Incorta Workbook stays identical to v0.2.0.
  - `test_plan_sheet_incorta.py`: the Plan sheet shows the neutral pointer.
  - New `tests/test_workbook_neutral.py`: `test_developer_workbook_has_no_target_words` builds the developer workbook from the synthetic `conftest` model and checks that no header or cell matches `(?i)incorta|quicksight|tableau|qlik`. Mark it `pytest.mark.xfail(strict=True, reason="tool hints and findings move in A4, pattern texts in A5")`.
- [ ] 2. Run them. Expected: FAIL (the new test XFAILs).
- [ ] 3. Remove the columns, replace the Plan sheet text and rewrite the approach text.
- [ ] 4. Run `timeout 300 python -m pytest -q tests/test_pipeline.py tests/test_incorta_workbook_layout.py tests/test_plan_sheet_incorta.py tests/test_workbook_neutral.py`, then both checks. Expected: PASS (the new test still XFAILs); both layers "same" (the workbook isn't in either snapshot).
- [ ] 5. Commit `A3: developer workbook drops the duplicate Incorta columns`.

---

## Task A4: Tool hints leave the core (and fill the stubs)

**Files:**
- Modify: `analyze/planner.py` (`TOOL_VISUALS`, `ROLE_WORDS`), `analyze/formulas.py`, `pipeline.py` (`_measure_extras`; the `pop("quicksight")` / `pop("tableau")` lines 151–154), `analyze/findings.py` (Incorta advice at lines 108, 138, 145, 207)
- Create: `targets/incorta/formula.py`, `targets/incorta/visual_map.py`, `targets/quicksight/formula.py`, `targets/quicksight/visual_map.py`, `targets/tableau/formula.py`, `targets/tableau/visual_map.py`
- Test: update `tests/test_sources.py` (it asserts the three-way output today)

**Rules:**
- `visual_map` is keyed on the neutral `extract.layout.GENERIC_VISUAL` values.
- The QuickSight and Tableau files start with `# [DRAFT – NOT VERIFIED]` and stay unregistered; a test only checks they import.
- **Order trap:** `formulas.py` reads Incorta library data today (`lib().incorta_function` at line 21, `date_parts()["incorta"]` at line 29). Move those reads into `targets/incorta/formula.py` here, or A5 breaks the core.
- The Incorta findings advice moves behind an adapter hook, and the Incorta output keeps the same text.
- `test_developer_workbook_has_no_target_words` must pass, without the marker, by the end of A10 (A5 and A10 each remove it if it starts passing).

- [ ] 1. `test_visual_plans_have_no_tool_keys` (no plan from `Planner.plan_report()` has `incorta`, `quicksight` or `tableau` keys) and `test_core_formulas_read_no_target_library_data`.
- [ ] 2. Run them. Expected: FAIL.
- [ ] 3. Move the code. The pipeline stops popping keys.
- [ ] 4. Run `timeout 300 python -m pytest -q tests/test_sources.py tests/test_querygen.py tests/test_incorta.py`, then both checks. Expected: Incorta "same"; analysis differs only by the removed keys. Show the counts table.
- [ ] 5. Commit `A4: tool hints move from core to targets`.

---

## Task A5: Pattern library split into meaning and Incorta how-to

**Files:**
- Modify: `library/schema.json` (the `incorta`, `spark_sql` and `layers` keys become optional for neutral files) and `pbi_insights/library/__init__.py` (merges the target files)
- Create: `library/targets/incorta/`, holding `capabilities.yaml` (moved with `git mv` from `library/incorta_capabilities.yaml`), `implementations/<pattern_id>.yaml`, and the MV SQL templates (`filter_values_mv`, `flags_mv_base`, `period_copy_block`, `prior_period_block`, `tab_mv_header`; confirm the full list by reading each template)
- Test: `tests/test_library.py`

**Interface:** `library.load(target: str | None = None)` returns meaning only for `None`, and meaning plus implementations for `"incorta"`. Add `Library.implementation(pattern_id, target)`.

**Order trap:** `analyze/tabs.py` and `analyze/incorta_homes.py` stay in `analyze/` until A6. Keep `lib().tab_classes`, `lib().home_order`, `lib().todo_home`, the `LAYERS` constant and the presentation-variable accessors working, served from the merged Incorta files. Keep `PBI_LIBRARY_DIR` working.

Also move the Incorta wording of `PATTERN_NOTES` (`pipeline.py`) behind the Incorta adapter, the same rule as the findings in A4: neutral core text (only the Incorta part removed), and the adapter restores today's text.

`test_developer_workbook_has_no_target_words` must pass, without the marker, by the end of A10 (A5 and A10 each remove it if it starts passing).

- [ ] 1. `test_neutral_library_validates_without_target_keys`, plus `test_incorta_merge_equals_today`. The second compares `load("incorta")` with a JSON snapshot of today's loaded library, made on `main` and kept git-ignored.
- [ ] 2. Run them. Expected: FAIL.
- [ ] 3. Split with `git mv` and targeted edits.
- [ ] 4. Run `timeout 300 python -m pytest -q tests/test_library.py tests/test_incorta_homes.py tests/test_evidence.py`, then `corpus.py hits` before and after, then both checks. Expected: all "same".
- [ ] 5. Commit `A5: library meaning separated from Incorta implementation`.

---

## Task A6: Shape detectors to core, Incorta engines to the target

**Files:** Create `analyze/shapes.py`. Move `analyze/incorta_homes.py` and the Incorta half of `analyze/tabs.py` to `targets/incorta/` with `git mv`. No shims in `analyze/` for code moved into `targets/`: update every importer (git grep, tests included). Shims are only allowed in a target folder, for code moved into the core (A7). The neutral half of `TabAnalyzer` (usage, grouping, slicers, fact and dimension roles) stays in core. Test: `tests/test_shapes.py`.

**Interface:** `shapes.match(ir_node, library) -> list[PatternMatch]`, where `PatternMatch(pattern_id, family, evidence)` has no home field. The analysis output gains `pattern_matches`. `HomeEngine` calls `shapes.match`.

**Do not touch `incorta/plan.py`** in this task.

- [ ] 1. `test_shapes_match_without_home` on the synthetic model.
- [ ] 2. Run it. Expected: FAIL.
- [ ] 3. Extract the detectors and move the files.
- [ ] 4. Run `timeout 300 python -m pytest -q tests/test_shapes.py tests/test_incorta_homes.py tests/test_tabs.py tests/test_incorta_tabs.py tests/test_filter_removal_matrix.py tests/test_boundaries.py`, then both checks. Expected: Incorta "same"; analysis gains only `pattern_matches`.
- [ ] 5. Commit `A6: shape detectors in core, Incorta engines in target`.

---

## Task A7: Power Query and the source adapter on the source side

**Files:**
- `git mv incorta/mlang.py pbi_insights/powerquery/mlang.py`, with a shim at the old path.
- Create `powerquery/graph.py` with the neutral query graph split out of `incorta/m2sql.py` (`query_refs`, `split_navigation`, the `PowerQueryGraph` ordering).
- Create `pbi_insights/sources/base.py` and `sources/pbix_file.py`.
- Test: `tests/test_source_adapter.py`.

**Interfaces:**
- `SourceAdapter.open(path) -> SourceBundle`, where `SourceBundle` holds `report`, `model`, `sources`, `data` (a `DataProvider` or `None`) and `provenance` (file SHA-256, size, extractor version).
- `DataProvider.get_table(name) -> DataFrame`.
- `PbixFileSource.open` wraps today's `open_package → parse_report → extract_model → analyze_sources`.

**Order trap:** `m2sql.py` lazily imports `plan.ident` and `plan.is_placeholder` (lines 2314 and 2319). `ident` is an Incorta naming rule. The neutral graph in `powerquery/` must not import it; it takes a `namer` callable, and the Incorta code passes `ident`.

- [ ] 1. `test_pbix_adapter_bundle_has_provenance` and `test_bim_has_no_data_provider`. Extend `test_core_never_imports_targets` to cover `powerquery/` and `sources/`.
- [ ] 2. Run them. Expected: FAIL.
- [ ] 3. Implement; `pipeline.analyze` calls the adapter.
- [ ] 4. Run `timeout 300 python -m pytest -q tests/test_source_adapter.py tests/test_m2sql.py tests/test_robustness.py tests/test_boundaries.py`, then both checks. Expected: "same".
- [ ] 5. Commit `A7: Power Query and source adapter on the source side`.

---

## Task A8: Neutral reconcile and per-target decisions

**Files:** Move `reconcile/truth.py`, `compare.py`, `Limits` and the neutral gaps to `pbi_insights/validation/`, and `reconcile/emulate.py` and `formula.py` to `targets/incorta/`, all with shims. Extend `tools/migrate_decisions.py` to move `decisions/<stem>.json` to `decisions/incorta/<stem>.json`. Tests: `tests/test_reconcile.py`, `tests/test_reconcile_decisions.py`, `tests/test_corpus_reconcile.py`.

**Interface:** `validation.run_reconcile(plan, data, emulator_factory, truth)`, where `truth` is `DesktopTruth` or `SavedTruth(csv_dir)`. `DesktopTruth` raises `TruthUnavailable` off Windows, or when `PBI_CHECK_MCP_CMD` is unset.

**Order traps:**
- `reconcile/__init__.py` imports `incorta.decisions.accepted` and `incorta.plan.ident` (lines 24–25). In `validation/` both become parameters, passed in by the Incorta adapter.
- **Keep the result key `rows_incorta` unchanged** in Phase A. Renaming it changes reconcile output that saved files and tests read; it's for a later task.
- Extend the boundary test to `validation/`.

- [ ] 1. `test_reconcile_takes_any_emulator`, using a fake emulator with fixed frames.
- [ ] 2. Run it. Expected: FAIL.
- [ ] 3. Move the code and inject the dependencies. Run the decision migration only on a copy of `decisions/` first.
- [ ] 4. Run the three reconcile tests and `test_boundaries.py` with `timeout 300`, then both checks. Expected: "same"; the decision files are migrated with nothing lost (compare file counts before and after).
- [ ] 5. Commit `A8: neutral reconcile, per-target decisions`.

---

## Task A9: IR contract JSON and shape fingerprints

**Files:** Modify `analyze/ir.py`. Create `pbi_insights/contracts/ir.schema.json`. Test: `tests/test_ir_roundtrip.py`.

**Interfaces:**
- `ir.to_json(node) -> dict` and `ir.from_json(d) -> node`, with `IR_VERSION = "1"`.
- `ir.fingerprint(node) -> str`: `"fp1:"` plus the SHA-256 of the node tree with every name and literal replaced by its type. It contains no names.
- The inventory JSON writes contract IR instead of `repr` strings (`pipeline.py` lines 92–105).
- `pattern_match_errors` becomes an always-present list in the contract (empty when nothing failed); this is part of A9's planned analysis change.

- [ ] 1. `test_roundtrip_every_measure` (synthetic model), `test_fingerprint_rename_invariant` and `test_fingerprint_has_no_identifiers`.
- [ ] 2. Run them. Expected: FAIL.
- [ ] 3. Implement.
- [ ] 4. Run `timeout 300 python -m pytest -q tests/test_ir_roundtrip.py`, then both checks. Expected: Incorta "same"; analysis gains only the contract fields.
- [ ] 5. Commit `A9: IR contract JSON and fingerprints`.

---

## Task A10: Capability checks move to the targets

**Files:** Modify `analyze/dax_translate.py` (`shift_call` from line 935; `SQL_GAP_PREFIXES` at line 50 and its use at line 1565) and `analyze/ir.py` (`ptd_ready` line 172, `ago_ready` line 180). Create `targets/incorta/capabilities.py`. Test: `tests/test_capability_gates.py`.

**Interface:** `Translation` gains `source_reviews: list[str]`. Target gaps leave the core. `TargetAdapter.gaps(ir_node) -> list[str]` holds Incorta's Month/Quarter/Year-only `ago()` rule.

**Order trap:** `incorta/plan.py` line 1128 and `pipeline.py` line 121 also use `SQL_GAP_PREFIXES`. Update both, keeping their behaviour.

Also make the Incorta-specific translator notes in `dax_translate.py` neutral (lookup key, rank, insight dates). Their Incorta wording uses the mechanism of the A5 follow-ups: it goes into `data["incorta"]["advice"]` (`incorta_advice` in `targets/incorta/adapter.py`), never back into shared data, and an Incorta package writer that shows it reads it from there (or calls `incorta_advice(data)` while the plan is built). `test_developer_workbook_has_no_target_words` passes without a marker since the A5 follow-ups and must keep passing.

- [ ] 1. `test_day_shift_translates_in_core` (no source review for a 7-day `DATEADD`) and `test_incorta_still_flags_day_shift` (same review text as today).
- [ ] 2. Run them. Expected: the first FAILS, the second PASSES.
- [ ] 3. Implement.
- [ ] 4. Run `timeout 300 python -m pytest -q tests/test_capability_gates.py tests/test_dax_translate.py tests/test_period_back.py tests/test_period_to_date.py`, `tools/regress_measures.py` before and after, then both checks. Expected: **Incorta "same"**; analysis changes only on day-shift and mixed-shift measures (list their count).
- [ ] 5. Commit `A10: capability checks move to targets`.

---

## End of Phase A

1. Run the full suite once: `python -m pytest -q`. This may take longer than 5 minutes; it's the one exception.
2. Run both checks one last time and write one counts table per numbered file.
3. `python tools/check_client_names.py` over the whole branch.
4. Push `refactor/phase-a` and open a pull request whose description lists the tasks and the counts table, with no report names. You review and merge.

## If a check fails

Find the root cause before fixing anything.

1. **Record it.** Which check, which layer, which files (numbers only), which commit.
2. **Match the symptom:**
   - Analysis same, Incorta differs: a target-side move (a lost default, the wrong object behind a shim, or state a moved method no longer sets).
   - Analysis differs where the planned table says "same": a core change that wasn't planned.
   - Both differ: something shared (the library loader, the source adapter, or `ident` naming).
   - An import error: a shim or the `m2sql` ↔ `plan` lazy imports.
   - Only ordering differs: non-determinism; sort at the source.
3. **Reproduce and isolate.**
   - Confirm the branch causes it: `git stash`, rerun, `git stash pop`.
   - Keep a `main` copy for side-by-side runs: `git worktree add ../pbi-main main`.
   - Find the commit with `git bisect`.
   - `corpus.py check` prints the first 20 differing paths per file. Read them locally only, because they contain names.
4. **One hypothesis, one failing synthetic test** (`tests/conftest.py` style, never a client file), then one fix. Rerun the task's tests and both checks.
5. **Three failed fixes on one task means stop.** The boundary is wrong; revert the task's commit and re-scope it.

---

## Appendix A: AGENTS.md (copy exactly into `AGENTS.md` in Task A0)

```markdown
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
```

---

## Appendix B: Claude Code prompts

**Start (first session, on `main` with this file in `docs/plans/`):**

```text
Read docs/plans/phase-a-source-target-split.md in full. It is the spec for this work.
1. Run the "Before you start" checks and report the results as counts only.
2. Create branch refactor/phase-a from an up-to-date main.
3. Commit this plan file alone as "docs: Phase A plan".
4. Do Task A0 only, following its steps in order. Show the failing tests before the fix.
5. Commit as "A0: agent rules, client-folder guardrails, commit hook" and let the new hook run.
6. Report: commands run and results, git diff --stat for A0, the check_client_names result,
   and what you did not check. Then stop and wait for me.
```

**Each next task (change the number):**

```text
Continue Phase A on branch refactor/phase-a. Re-read AGENTS.md and
docs/plans/phase-a-source-target-split.md, then do Task A<n> only.
Follow its steps in order and show the failing test before the fix.
Run only the commands the task names, each wrapped in timeout 300.
Show the per-file counts table (numbered files) for both snapshot layers
and compare it with the planned-changes table.
Commit as the task says. Report what you ran, what you did not check, and any risk. Then stop.
```

**If a check fails:**

```text
A check failed on Task A<n>: <command>, layer <analysis|incorta|both>, files <numbers>.
Follow "If a check fails" in docs/plans/phase-a-source-target-split.md. Do not change code yet.
Say which symptom matches, state one hypothesis, write the synthetic test that reproduces it,
show it failing, and stop for me.
```

**End of Phase A:**

```text
Phase A tasks A0–A10 are committed on refactor/phase-a. Follow "End of Phase A" in
docs/plans/phase-a-source-target-split.md: full suite once, both checks with the counts table,
check_client_names over the branch, push the branch, and draft the PR description
(tasks plus counts, no report names). Do not merge.
```

---

## Appendix C: Content for the QuickSight and Tableau stubs (Task A2)

Marks: [V] verified in the cited source, [I] inference, [U] standard practice not verified. The research date was December 2026. Copy each note as written; do not add facts.

### Capability keys (same order in both `capabilities.yaml` files)

`aggregate`, `calculate_filter_replace`, `remove_filters_all`, `allexcept_coarser_grain`, `allselected`, `time_shift_month_quarter_year`, `time_shift_day`, `period_to_date`, `fiscal_year_start`, `rank`, `lookup`, `blank_arithmetic`, `inactive_relationship`, `bidirectional_filter`, `many_to_many`, `calculated_table`, `calculation_groups_field_parameters`, `row_level_security`

### QuickSight

| Key | doc | Note | Source |
|---|---|---|---|
| aggregate | V | `sum`, `distinct_count` | |
| calculate_filter_replace | I | `sumIf` intersects with filters where DAX replaces them (a semantic gap); an exact override is only possible via `PRE_FILTER`, which drops all filters | |
| remove_filters_all | I | `sumOver(x, [], PRE_FILTER)`; its scope is wider than ALL(T) | |
| allexcept_coarser_grain | V | Level-aware `sum({x},[{c}])`; totals show blank in tables and pivots | https://docs.aws.amazon.com/quick/latest/userguide/level-aware-calculations.md |
| allselected | V | `sumOver(sum(x), [])`, `percentOfTotal` (functions exist; equivalence not proven) | |
| time_shift_month_quarter_year | V | `periodOverPeriodLastValue(…, YEAR, 1)`, a table calculation that needs the date in the visual | |
| time_shift_day | V | `periodOverPeriodLastValue` accepts period `DAY` | https://docs.aws.amazon.com/quicksight/latest/user/periodOverPeriodLastValue-function.html |
| period_to_date | V | `periodToDateSum` / `periodToDateSumOverTime` | |
| fiscal_year_start | V | No native fiscal calendar: analysis options have only time zone and week start | https://docs.aws.amazon.com/quick/latest/userguide/analysis-date-time.html |
| rank | V | `rank`, `denseRank` exist; argument order not verified | |
| lookup | V | A dataset LEFT join | |
| blank_arithmetic | V | `coalesce` / `nullIf` guards | |
| inactive_relationship | V | An extra role-playing join or dataset | |
| bidirectional_filter | V | No direction setting; Topic relationships are inner joins only | https://docs.aws.amazon.com/quick/latest/userguide/topics-relationships.md |
| many_to_many | V | Topics claim support without a bridge table; reconcile the totals | |
| calculated_table | V | Custom SQL, or data-prep Aggregate/Append steps | |
| calculation_groups_field_parameters | I | A parameter plus `ifelse`; partial | |
| row_level_security | V | `RowLevelPermissionDataSet` or tag-based RLS (API) | |

**QuickSight README facts:**
- Package: one request JSON per API call (CreateDataSource, CreateDataSet, CreateAnalysis with `Definition`, CreateDashboard), optionally a `.qs` asset bundle [V, botocore 1.44.23 service model].
- Offline check: a checker generated from the botocore service model; botocore itself checks only required fields, types, minimums and unions [V].
- Online check: `ValidationStrategy: STRICT` and `Describe*Definition` errors [V].
- Deploy: boto3 client `quicksight`; the API name is unchanged by the product renames [V].
- Limits: 20 sheets per analysis, 75 visuals per sheet, 2,000 calculated fields, 50 datasets per analysis, 32 physical tables per dataset [V, service model].
- Dev environment: a 30-day, 25-user trial, then Enterprise at $40 per user plus $250 per account per month [V, https://aws.amazon.com/quick/pricing, fetched Dec 2026].
- Main traps:
  - CALCULATE replaces filters while `sumIf` intersects;
  - BLANK and NULL behave differently;
  - level-aware totals show blank;
  - no fiscal calendar;
  - table calculations need the date in the visual;
  - Topic joins drop orphan fact rows that Power BI shows as "(Blank)".

### Tableau

| Key | doc | Note | Source |
|---|---|---|---|
| aggregate | I | `SUM`, `COUNTD` | |
| calculate_filter_replace | I | `IF` intersects; `{EXCLUDE [c] : …}` to override | |
| remove_filters_all | V | `{FIXED : SUM([x])}` ignores dimension filters, but not context filters | https://help.tableau.com/current/pro/desktop/en-us/calculations_calculatedfields_lod_filters.htm |
| allexcept_coarser_grain | I | `{FIXED [a],[b] : …}` plus context filters | |
| allselected | I | A `WINDOW_SUM` table calculation, or EXCLUDE | |
| time_shift_month_quarter_year | I | A `LOOKUP(SUM, -1)` table calculation, or a date-shifted copy | |
| time_shift_day | I | `DATEADD('day', …)` | |
| period_to_date | I | `RUNNING_SUM`, or an anchored IF | |
| fiscal_year_start | U | The Fiscal Year Start property | |
| rank | I | A `RANK` table calculation, which depends on the view; a rank used as a filter input needs SQL | |
| lookup | I | A relationship, or a row-level calc in the same tree (the multi-fact limit is [V]) | |
| blank_arithmetic | I | `ZN()` / `IFNULL` | |
| inactive_relationship | I | A role-playing copy of the logical table; the workbook XSD has no "active" attribute [V] | |
| bidirectional_filter | I | No per-relationship direction | |
| many_to_many | V | Many-to-many is the default relationship cardinality | https://help.tableau.com/current/pro/desktop/en-us/datasource_relationships_perfoptions.htm |
| calculated_table | I | A view, custom SQL, or a `.hyper` extract | |
| calculation_groups_field_parameters | V | A parameter plus `CASE`; parameter swaps fail silently in multi-fact models | |
| row_level_security | U | `USERNAME()` user filters | |

**Tableau README facts:**
- Package: `.twb` XML (and `.tds`); `.twbx` only to bundle a `.hyper` file [V/I].
- Offline check: the official XSD for 2026.1–2026.3 checks structure only; calculated-field formulas are not checked [V, https://github.com/tableau/tableau-document-schemas].
- Online check: REST `validateWorkbook` (API 3.29); "validate calculated field" in Studio [V].
- Deploy: TSC/REST publish, or the Tableau MCP `publish-workbook` tool [V].
- Dev environment: a Developer Program sandbox [V].
- Main traps:
  - LOD calculations ignore dimension filters but not context filters;
  - time intelligence depends on how the worksheet is laid out (table calculation addressing);
  - parameter swaps fail silently in multi-fact models.

---

## Changes from the spec

- **A1:** each corpus command builds only the layer it asks for (`run_layers` can build both from one parse; `run_one` and `_run_all` take `layer=`), so `--layer analysis` does not pay for the Incorta build. The analysis layer also drops `summary.seconds` (the run's duration), besides `generated_at` and decision dates.
- **A2:** the adapter interface adds `title`, `warnings(plan)` and `summary(plan, package)`, so the Incorta-only warning and summary code leaves the loop in `run()`. `Options.targets` is kept out of `data["options"]`, so the analysis snapshot and the inventory JSON stay the same.
- **A3:** Plan sheet one-liner still keyed on `data['incorta']`; make it generic when a second target exists.
- **A4:** the Incorta findings advice moves too, so the analysis layer also changes the 3 finding recommendations and the 2 open decisions to neutral text (the Incorta part removed; "or in Incorta (MVs and formulas)" becomes "or in the target tool"). The adapter interface adds `advise(data)`, which puts today's Incorta text back after the package is built, so the Incorta snapshot, the inventory JSON and the page stay the same. `analyze/formulas.py` keeps the shared IR walker (with its per-tool branches) but reads no library data; `targets/<tool>/formula.py` subclass it (`IncortaFormula` holds the library reads and `_pv_typed`), and `draft(f, ir)` replaces `tool_formulas`. Nothing reads `visual_map.py` yet.
- **A4 follow-ups:** every per-tool branch of `analyze/formulas.py` moved into the subclasses in `targets/<tool>/formula.py`; the core keeps the shared walker, its generic forms and the hooks, and names no tool (`test_core_formulas_have_no_tool_branches`). `test_core_tool_words_only_go_down` keeps a per-file allow-list of target words in `extract/`, `analyze/` and `pipeline.py` (a count may fall, never rise). The stub `__init__.py` and README say only tests import the draft modules. The Incorta wording of `PATTERN_NOTES` moves in A5 and the translator notes in A10, so the neutral-workbook test must pass by the end of A10, not A5. `pipeline.py` no longer uses `SQL_GAP_PREFIXES` since A4 (it only chose the measure formula), so A10's order trap has one caller left there.
- **A5:** `lib()` is `load("incorta")` and `Library(root)` defaults to `target="incorta"` (one cached load per folder and target). The target's functions.yaml carries `incorta` / `spark_sql` / `layers` and `implicit.incorta_function`; `date_parts.incorta` moves with the period_to_date implementation. `Library.sql_text(name)` reads library/sql, then the target's sql/ (the 8 Incorta MV templates incl. calendar_column, flag_column, flag_wrap). The boolean-name check runs at load, before the merge. tests/test_incorta_workbook_layout.py gives BASE the merged library in its one-folder layout. PATTERN_NOTES moves like the findings (the adapter restores the Incorta wording), so the developer workbook still shows it with --incorta: test_developer_workbook_has_no_target_words passes for no_target and keeps a strict xfail for incorta only. The library word guard counts source keys (`incorta-*`) and pattern texts today (not moved in A5). The `hits` JSON key order depends on PYTHONHASHSEED (before A5 too): compared at a fixed seed.
- **A5 follow-ups:** decision: Incorta wording never goes back into shared data. `advise()` keeps it in `data["incorta"]["advice"]` (`incorta_advice`: `decisions` topic -> options, `findings` title -> recommendation, `measure_notes` measure -> note; sorted), set after the package is written, so the package and its plan JSON are unchanged; the shared findings, open decisions and measure notes stay neutral in every mode (developer workbook, inventory JSON, page). git grep found one package reader of the restored text: the Decision Log's workbook-finding entries (`IncortaPlanner._model_decisions`, shown in the Incorta Workbook and the design document), which had read the neutral options since A4 (a report with RLS roles got "Rebuild RLS"; none of the 10 corpus files has one). The plan is built before `data["incorta"]` exists and the corpus calls `build_plan` directly, so it calls `incorta_advice(data)` itself: v0.2.0's text again, tested on the synthetic model with one role. No package writer read the findings or measure notes. The layout test maps BASE's Incorta note wording to the neutral text (`NEUTRAL_NOTES`). `test_developer_workbook_has_no_target_words` passes in both modes, no marker.
- **A6:** no import shims in `analyze/` for the code moved into `targets/incorta/` (a shim there would import a target from the core); every importer, tests included, imports the new path. A shim is only allowed in a target folder, for code moved into the core (A7).
- **A6 (done):** `incorta/plan.py` keeps its logic and `IncortaPlanner` is not split: only its 6 function-local import lines (each where it was) and the docstring lines that name the moved files change. That is 9 lines, not 8: three docstring lines name them (line 9, and the two lines of `classify_tabs`' docstring). `_vars` is imported from `analyze/shapes.py` (core); `HomeEngine`, `RULE_BY_ID`, `later`, `measure_mv`, `TabAnalyzer` and `CLASSES` from `targets/incorta/`. The Incorta layer stayed 10/10 same. `match` is a method, `Shapes.match(ast, home_table, column=False, usage=(), name="")`, not a module function `shapes.match(ir_node, library)`: the detectors need the model (index, graph, calculated and parameter tables) and the tab usage, so `Shapes(model, graph, deps, library)` holds them; it reads the parsed DAX (`dax_parser`), not the IR, because the detectors were written on the parsed DAX and the IR loses the function names they match. `HomeEngine` is a subclass of `Shapes`: `HomeEngine.matches()` calls `self.match()` and adds the Incorta checks (scope, presentation variable, in-scope) and the removal of a filter_removal match. The neutral half of the tab analyzer is `analyze/tabs.TabModel` (usage, grouping, slicers, paths, table roles, `pattern_matches()`); `targets/incorta/tabs.TabAnalyzer(TabModel)` keeps the tab classes and gives the home engine through `_engine()`. The analysis output gains `pattern_matches`: measure name or `Table[Column]` (calculated columns) -> `[{pattern_id, family, evidence}]`, in model order, the measures then the columns, each match in its tab context. The unused function sets `SHIFT_FNS`, `WINDOW_FNS`, `OTHER_TI_FNS`, `TABLE_BUILD_FNS` and `PATH_FNS` stay in `targets/incorta/homes.py`.
- **A6 follow-ups:** (1) the output capture rule in AGENTS.md "How to check" and Appendix A now says: full output to outputs/_logs/, report the exit code, the last summary line and any FAILED/ERROR lines, Bash tool timeout 300000 ms for commands that may run over 2 minutes. Rule 3 names `.env` and `.env.local` instead of `.env*` (`.env.example` is a tracked template and may be edited); its stale path is fixed. (2) Decision: pattern matching is optional enrichment. `TabModel.pattern_matches(errors)` leaves out an item whose detectors raise and lists `{measure, error type}`; `pipeline.analyze` stores them sorted in `pattern_match_errors` (present only when one failed, so a clean run's analysis output is unchanged) and logs a warning with the count. AGENTS.md "Errors" names it as the one exception; core translation never does this. Building the tab model (usage) is guarded by the next follow-up. Test: `test_pattern_match_error_is_recorded`.
- **A6 follow-up (tab model guard):** building the tab model is guarded too: a failure records `{"step": "tab_model", "error": <exception type>}` in `pattern_match_errors`, leaves `pattern_matches` empty and logs a warning with no names (test `test_tab_model_error_is_recorded`). A9 makes `pattern_match_errors` an always-present list.
- **A7:** `powerquery/graph.py` holds a neutral `QueryGraph(queries, namer)`: the navigation split, `refs`, `order` / `upstream` / `downstream` / `depth`, and one unique object name per query from `namer(query, position)` (case-insensitive `_2`, `_3` as before). `incorta/m2sql.py` keeps `PowerQueryGraph(QueryGraph)`: its namer is the Incorta rule (`ident`, a placeholder named after its file / table, else `Query_<i>`), `raw` is the base's `names`, and `renamed`, the column namer (`namer=`) and the translator are unchanged. `NAV_FNS`, `query_refs` and `split_navigation` moved to `powerquery/graph.py`; `m2sql.py` imports `NAV_FNS` and `QueryGraph`, and `tests/test_m2sql.py` imports `query_refs` and `mlang` from `powerquery/` (no re-export from `m2sql.py`). `incorta/mlang.py` is a shim. `PbixFileSource.open(path, progress)` runs pipeline steps 0-3 and returns the bundle; `data` is a `SavedRows` provider over the pbixray handle (a .pbix), `None` for a .pbit and a .bim as today. `model["_handle"]` stays in the model, so profile, verify and reconcile read the rows as before. `provenance` stays in the bundle and is not in the `analyze()` output (A9 adds contract fields), so the analysis layer stayed the same. Extra test: `test_saved_rows_become_the_data_provider` (fake handle). The boundary test and the tool-word guard cover `powerquery/` and `sources/` (0 words).
- **A8:** `validation.run_reconcile(plan, data, emulator_factory, truth, *, accepted, namer, frames, progress, limits, clock, unavailable)`: the target passes its recorded-decision reader (`accepted`) and its naming rule (`namer`) as keyword arguments. `truth` is `DesktopTruth(csv_dir, stem, client=None)` or `SavedTruth(csv_dir)`; `DesktopTruth.open()` raises `TruthUnavailable` (no client and `PBI_CHECK_MCP_CMD` unset; with a client: Desktop not found), which the reconcile turns into today's "Power BI Desktop not connected" Not run. `reconcile/__init__.py` keeps the old call (`mode`, `client`, `out_dir`, `stem`) and passes the Incorta pieces, so the pipeline, the corpus reconcile and the tests call it unchanged. `NotRun` moved to `validation/compare.py` (the truth side raises it too); the formula module re-exports it. The reconcile formula compiler moved to `targets/incorta/emulate_formula.py`, not `formula.py`, which A4 already uses for the formula drafts. `gaps.py` split: `validation/gaps.py` keeps the limit and truth rules and `gap(reason, rules)`; `reconcile/gaps.py` keeps the Incorta emulator and plan rules (same groups, same match order); `library/evidence.py` still reads it. Shims: `reconcile/compare.py`, `truth.py`, `emulate.py`, `formula.py`. `rows_incorta` and the "Extra rows in Incorta" result text are unchanged, so `validation/__init__.py` (3) and `validation/compare.py` (4) are on the tool-word allow-list. (The Windows-only check of the first A8 commit was removed by the follow-up below.) Decisions: `pipeline.decisions_file(dir, target, stem)` reads `decisions/<target>/<stem>.json`, else the old `decisions/<stem>.json` with a warning (no report name); the pipeline and the corpus reconcile use it. `tools/migrate_decisions.py --move` moves the files (never overwrites, leaves `.bak` files, prints counts only); the key rewrite reads both places.
- **A8 follow-up (correction of the spec):** the spec said `DesktopTruth` raises `TruthUnavailable` off Windows. That would stop the offline oracle (`tools/daxsql_oracle`, any OS) from serving as the truth through `PBI_CHECK_MCP_CMD`, so truth availability is not tied to the OS: `DesktopTruth` raises `TruthUnavailable` only when no truth command is configured (`PBI_CHECK_MCP_CMD` unset and no client passed). Test: `test_truth_command_works_off_windows` (fake command, platform patched to linux).
- **A9:** the contract JSON is `{"type": <node class>, <field>: <value>, ...}` for every field, tuples as lists (`from_json` turns every list back into a tuple: IR fields never hold lists); `TimeShift.joins` is written too, so a period to date stays translated after a round trip. `Hidden` (a calendar count's row expressions) is a contract node although the tree walks do not enter it. `fingerprint()` hashes `_shape(node)`: operators, aggregate and function names, time-intelligence kind / part, Total kind and flags stay; every other string (names, review texts, labels) and every literal (Lit values, TimeShift.n, year_end) becomes its type; fields outside equality (`joins`) are left out. The schema is generated from the dataclasses and a test checks it lists every node and field. The analysis output gains `ir_version`, `provenance` (from the A7 bundle), a `fingerprint` per measure, the `ir` field of the measures' translation and of the plans' measures and filters (left out until now; no IR was written as repr text in the corpus), and `pattern_match_errors` always. The analysis snapshot was retaken after the changed paths were checked.
- **A10:** `Translation.source_reviews` is a property (every review but the generic-SQL gaps, `SQL_GAP_PREFIXES`, which stays a core detail): no new field, so the analysis output does not change shape. `incorta/plan.py` and `classify_measure` use it; the pipeline caller had gone in A4. The core translates a day shift (DATEADD / PARALLELPERIOD by DAY, PREVIOUSDAY / NEXTDAY with the same whole-period note as PREVIOUSMONTH) and a shift inside a shift by another period or of another date column; `ir.ago_ready` keeps both generic-SQL gaps (same part and same date column inside). `targets/incorta/capabilities.gaps(node, functions=())` holds the ago() rule with the old review texts; the IR does not keep the DAX function, so the measure's own functions name it ("a date shift" when none or several). `TargetAdapter.gaps` is in the Protocol, `IncortaAdapter.gaps` calls it. Incorta uses it in the measure and formula-column reviews and in `IncortaFormula.time_shift` (raises Unsupported). Behaviour change for such measures only (none in the corpus): the Incorta row's reason is the limit text instead of "no Incorta formula equivalent", and "Joins used" lists the date join. Translator notes (lookup key, RANKX over ALLSELECTED, the SELECTEDVALUE date anchor) are neutral; `note_advice` gives Incorta's wording to the formula-column notes, the MV SQL comments and `advice.measure_notes` (several advised notes of a measure are joined). `dax_translate.py` tool words: 10 -> 0 (left the allow-list). The tests that pinned the old core reviews in `test_period_back.py` now check the core translation and Incorta's gap.
- **A10 notes:** before the change no corpus measure carried the day-shift or mixed-shift review (0 on all 10 files), so the analysis changed only by the neutral translator notes (7 measures on 3 files, each in `measures[*].notes` and `translation.notes`; every old text equals `note_advice` of the new one); `regress_measures --before` the A9 follow-ups commit: the same translated counts, 0 status drops, 0 SQL changes; Incorta layer 10/10 same; the CLI package on the two smallest files the same as main (zip members, .sql SHA-256, Incorta Workbook cells, PDF content streams).
- **Guard (end of Phase A):** AGENTS.md rule 3 (and Appendix A) adds that sample files are named only by their numbered ID, never by a path or file name, whole or in part, and that scripts resolve the path themselves. `tools/compare_cli.py --file N --main <worktree>` runs the CLI on this repo's HEAD and the main worktree's HEAD (git archive exports: no .env, no decisions/) and prints only the ID and same / different per item; `tests/test_compare_cli.py` checks that no word of a file name reaches its output.
- **Known limitations:** (1) PREVIOUSDAY / NEXTDAY translate as a one-day shift with the whole-period note; at a grain coarser than a day that is not the DAX value, so it stays flagged (a generic-SQL gap, an Incorta gap); a synthetic test at month grain is planned for Phase B. (2) The Incorta day-shift text names the DAX function from the measure's own functions; a day shift read from another measure, or several candidates, gives "a date shift". (3) `tests/test_reconcile.py` keeps one xfail: ago() is not emulated in the reconcile.
- **A9 follow-ups:** `test_ir_schema_version_pinned` keeps `{IR_VERSION: SHA-256 of contracts/ir.schema.json}` (line endings as LF, so a Windows checkout gives the same hash): a schema change without a version bump and a new entry fails. The `fingerprint()` docstring says it describes the DAX's shape, not model context (`TimeShift.joins` left out on purpose).
- **Note for Phase B, B1:** package data must include `pbi_insights/contracts/*.json`.
- **Note for Phase B, B5:** plans copy measure IR; reference it instead to cut output size.
- **Note for Phase B, B5** (this plan has no Phase B section, so the note is kept here): tokenising must also cover `pattern_matches` evidence (it holds DAX fragments: names of measures, tables and columns, and string and number literals, e.g. a filter_removal call's text; shape detectors' details also name tables and columns).
