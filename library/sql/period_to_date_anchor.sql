--! period_to_date: the anchor, the latest date of the date table in view (with the visual's filters on the date table)
(SELECT MAX({date}) FROM {date_table}{where})
