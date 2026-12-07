--! period_back (Insight SQL of a visual grouped by date at the shift's period): the period key moved {months} months,
--! the key of the row the measure per period is joined to (a LEFT JOIN of the measure per period to itself, not LAG)
ADD_MONTHS({period}, {months})
