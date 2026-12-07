--! period_back (Generic SQL of a measure): one aggregate of a shifted measure (DATEADD, SAMEPERIODLASTYEAR,
--! PARALLELPERIOD, PREVIOUSxxx, NEXTxxx by month, quarter or year). shifted = the dates in view moved by the shift
--! (period_back_dates), a derived table (a WITH inside a scalar subquery does not survive every dialect); the aggregate
--! reads the fact rows whose date is in one of its ranges. The fact joins the date table on the relationship's columns
--! (LEFT JOIN from the many side). The outer DAX logic wraps it as written.
(SELECT {agg}
FROM {fact}{joins}
WHERE EXISTS (SELECT 1 FROM ({dates}) AS shifted WHERE {date} BETWEEN shifted.shift_from AND shifted.shift_to))
