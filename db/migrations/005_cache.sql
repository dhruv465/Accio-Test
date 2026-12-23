CREATE EXTENSION IF NOT EXISTS vector;

ALTER TABLE teams
    ADD COLUMN cache_threshold   REAL NOT NULL DEFAULT 0.88 CHECK (cache_threshold BETWEEN 0 AND 1),
    ADD COLUMN cache_ttl_seconds INTEGER NOT NULL DEFAULT 3600 CHECK (cache_ttl_seconds >= 0); -- 0 is off

CREATE TABLE cache_entries (
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    team_id      BIGINT NOT NULL REFERENCES teams (id) ON DELETE CASCADE,
    context_hash TEXT NOT NULL,        -- everything in the request except the last question
    question     TEXT NOT NULL,        -- personal details are already hidden
    embedding    VECTOR(384) NOT NULL,
    reply        JSONB NOT NULL,
    provider     TEXT NOT NULL,
    model        TEXT NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX ON cache_entries (team_id, context_hash);
CREATE INDEX ON cache_entries (created_at);

-- NULL means the cache was not used for this request, so it does not count in the hit rate.
ALTER TABLE traces ALTER COLUMN cache_hit DROP NOT NULL;
UPDATE traces SET cache_hit = NULL;
