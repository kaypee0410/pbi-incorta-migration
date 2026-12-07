--! period_back (Insight SQL of a visual not grouped by date): the first or last day of the moved dates in view
--! ({func} MIN of shift_from, MAX of shift_to), a filter on each shifted aggregate; exact when the dates in view are one
--! run of days (no filter on the date table)
(SELECT {func}({bound}) FROM ({dates}) AS shifted)
