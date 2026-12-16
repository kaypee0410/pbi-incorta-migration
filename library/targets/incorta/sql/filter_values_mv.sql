--! filter_reach: <table>_<column>_Filter_MV, the list of values a dashboard filter points at.
SELECT DISTINCT {column}
FROM {source}
WHERE {where}
