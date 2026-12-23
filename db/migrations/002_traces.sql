-- One row per chat request, written by the trace worker. No prompt or reply text is stored.
CREATE TABLE traces (
    id                UUID PRIMARY KEY,
    created_at        TIMESTAMPTZ NOT NULL,
    team_id           BIGINT NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    requested_model   TEXT NOT NULL,
    policy            TEXT NOT NULL,
    provider          TEXT,            -- NULL when nobody answered
    model             TEXT,
    streamed          BOOLEAN NOT NULL,
    status            TEXT NOT NULL CHECK (status IN ('ok', 'error', 'interrupted', 'client_left')),
    error_code        TEXT,
    prompt_tokens     INTEGER,         -- NULL when the provider reported no usage
    completion_tokens INTEGER,
    cost_inr          NUMERIC(14, 8),
    latency_ms        DOUBLE PRECISION NOT NULL,
    first_token_ms    DOUBLE PRECISION, -- streams only
    fell_back         BOOLEAN NOT NULL,
    cache_hit         BOOLEAN NOT NULL,
    calls             JSONB NOT NULL   -- every provider call: provider, model, ms, error
);

CREATE INDEX traces_created_at_idx ON traces (created_at);
CREATE INDEX traces_team_created_at_idx ON traces (team_id, created_at);
