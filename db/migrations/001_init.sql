CREATE TABLE teams (
    id             BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name           TEXT NOT NULL UNIQUE,
    routing_policy TEXT NOT NULL DEFAULT 'cheapest'
                   CHECK (routing_policy IN ('cheapest', 'fastest', 'best_quality')),
    rpm            INTEGER CHECK (rpm > 0),              -- NULL means no limit
    budget_inr     NUMERIC(12, 4) CHECK (budget_inr >= 0), -- NULL means no limit
    blocked_topics TEXT[] NOT NULL DEFAULT '{}',
    is_eval        BOOLEAN NOT NULL DEFAULT FALSE,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Only a hash of each key is stored, so a leaked database does not leak keys.
CREATE TABLE api_keys (
    id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    team_id    BIGINT NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    key_hash   TEXT NOT NULL UNIQUE,
    key_prefix TEXT NOT NULL,
    revoked_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX api_keys_team_id_idx ON api_keys (team_id);
