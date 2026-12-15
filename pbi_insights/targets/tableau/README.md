# Tableau target (planned)

Not registered: `--target tableau` gives "unknown target". Draft code only (`formula.py`, `visual_map.py`, labelled [DRAFT – NOT VERIFIED]); only tests import it. Capabilities per DAX construct: `capabilities.yaml`.

Copied from docs/plans/phase-a-source-target-split.md, Appendix C. Marks: [V] verified in the cited source, [I] inference, [U] standard practice not verified. The research date was December 2026.

## Facts

- Package: `.twb` XML (and `.tds`); `.twbx` only to bundle a `.hyper` file [V/I].
- Offline check: the official XSD for 2026.1–2026.3 checks structure only; calculated-field formulas are not checked [V, https://github.com/tableau/tableau-document-schemas].
- Online check: REST `validateWorkbook` (API 3.29); "validate calculated field" in Studio [V].
- Deploy: TSC/REST publish, or the Tableau MCP `publish-workbook` tool [V].
- Dev environment: a Developer Program sandbox [V].
- Main traps:
  - LOD calculations ignore dimension filters but not context filters;
  - time intelligence depends on how the worksheet is laid out (table calculation addressing);
  - parameter swaps fail silently in multi-fact models.
