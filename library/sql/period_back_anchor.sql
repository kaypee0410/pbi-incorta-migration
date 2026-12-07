--! period_back: a period to date over shifted dates (DATESYTD(SAMEPERIODLASTYEAR(d)), CALCULATE([YTD], DATEADD(...))):
--! the anchor, the latest date in view, moved {months} months by DATEADD's month-end rule (period_back_dates)
CASE WHEN {anchor} = LAST_DAY({anchor}) THEN LAST_DAY(ADD_MONTHS({anchor}, {months}))
     ELSE ADD_MONTHS({anchor}, {months}) END
