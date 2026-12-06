--! prior_period_mv: one block of <fact>_PM_MV (the current rows, then one copy per offset), joined by UNION ALL.
-- {what}
SELECT
  {select}
FROM {source}
