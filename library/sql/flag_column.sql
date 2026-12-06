--! scope_flag / key_flag: one 0/1 column on Y's source MV, 1 when an X row matches (EXISTS). Lines that start with --! are notes, not SQL.
CASE WHEN EXISTS (SELECT 1 FROM {x_object} x WHERE {condition}) THEN 1 ELSE 0 END AS {column}
