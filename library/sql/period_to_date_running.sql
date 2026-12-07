--! period_to_date (Insight SQL of a visual grouped by date at the period's grain or finer): the running {func} of the
--! aggregate over the rows of the date table's grouping, restarted at each period start; {anchor} is the row's
--! latest date (rows with no fact rows still appear: the date table drives the rows)
{func}({value}) OVER (PARTITION BY {start} ORDER BY {anchor} ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)
