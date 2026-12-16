--! scope_flag / key_flag: the MV's SQL with its flag columns added ({cases} joined by a comma and a new line).
SELECT b.*,
       {cases}
FROM (
{body}
) b
