# QuickSight target (planned)

Not registered: `--target quicksight` gives "unknown target". Draft code only (`formula.py`, `visual_map.py`, labelled [DRAFT – NOT VERIFIED]); only tests import it. Capabilities per DAX construct: `capabilities.yaml`.

Copied from docs/plans/phase-a-source-target-split.md, Appendix C. Marks: [V] verified in the cited source, [I] inference, [U] standard practice not verified. The research date was December 2026.

## Facts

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
