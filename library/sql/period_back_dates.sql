--! period_back: the dates in view (the date table, with the visual's filters on it) moved {months} months by DATEADD's
--! month-end rule: a date moves to the same day of the moved month (its last day when that month is shorter), and the
--! last day of a month reaches to the last day of the moved month. One range [shift_from, shift_to] per date.
SELECT ADD_MONTHS({date}, {months}) AS shift_from,
       CASE WHEN {date} = LAST_DAY({date}) THEN LAST_DAY(ADD_MONTHS({date}, {months}))
            ELSE ADD_MONTHS({date}, {months}) END AS shift_to
FROM {date_table}{where}
