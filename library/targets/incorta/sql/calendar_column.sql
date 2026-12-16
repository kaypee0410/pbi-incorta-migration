--! calendar_period_count: one column of the date table's MV, the count (or sum) of the date rows in the row's period
--! (through the row's date when {order} is set). {value}: 1 or the summed expression; {condition}: the attributes or TRUE.
SUM(CASE WHEN {condition} THEN {value} END) OVER (PARTITION BY {partition}{order}) AS {column}
