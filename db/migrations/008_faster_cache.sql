-- The load test spent most of its time searching the cache, so make each search read less.

-- Vectors stay in the row. Postgres had moved each one to a side table, with an extra read each.
ALTER TABLE cache_entries ALTER COLUMN embedding SET STORAGE PLAIN;

-- A search reads only the newest answers, straight from this index.
CREATE INDEX cache_entries_newest_idx ON cache_entries (team_id, context_hash, created_at DESC);
DROP INDEX cache_entries_team_id_context_hash_idx;
