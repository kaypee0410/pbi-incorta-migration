--! prior_period_mv (period copies): one block of <fact>_PM_MV, each fact row copied into the later months of its period
--! (k months forward, kmin <= k <= the months left in the period), joined to the other blocks by UNION ALL.
-- {what}
SELECT
  {select}
FROM {source}
CROSS JOIN (VALUES {ks}) AS k(k)
WHERE k.k >= {kmin} AND k.k <= {plen} - 1 - ((month({date}) - 1) % {plen})
