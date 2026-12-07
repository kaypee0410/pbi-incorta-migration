--! period_to_date, FISCAL YEAR: the day after the last year-end ({month}/{day}, the DAX year-end argument) on or before
--! the anchor (month_day = month * 100 + day)
DATE_ADD(MAKE_DATE(YEAR({anchor}) - CASE WHEN MONTH({anchor}) * 100 + DAY({anchor}) > {month_day} THEN 0 ELSE 1 END, {month}, {day}), 1)
