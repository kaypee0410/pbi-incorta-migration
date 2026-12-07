--! period_to_date (Generic SQL of a measure): one aggregate of a period-to-date measure (TOTALYTD / TOTALQTD / TOTALMTD,
--! CALCULATE with DATESYTD / DATESQTD / DATESMTD), over the fact rows from the start of the period to the anchor (the
--! latest date of the date table in view). The fact joins the date table on the relationship's columns (LEFT JOIN
--! from the many side). The outer DAX logic wraps it as written.
(SELECT {agg}
FROM {fact}{joins}
WHERE {date} >= {start} AND {date} <= {anchor})
