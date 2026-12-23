CREATE TABLE prompts (
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    team_id      BIGINT NOT NULL REFERENCES teams (id) ON DELETE CASCADE,
    name         TEXT NOT NULL,
    live_version INTEGER,             -- what callers get when they do not ask for a version
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (team_id, name)
);

-- A version never changes once saved. An edit is a new version, so old results stay true.
CREATE TABLE prompt_versions (
    prompt_id  BIGINT NOT NULL REFERENCES prompts (id) ON DELETE CASCADE,
    version    INTEGER NOT NULL,
    messages   JSONB NOT NULL,
    note       TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (prompt_id, version)
);
ALTER TABLE prompts ADD FOREIGN KEY (id, live_version) REFERENCES prompt_versions (prompt_id, version);

CREATE TABLE datasets (
    id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    team_id    BIGINT NOT NULL REFERENCES teams (id) ON DELETE CASCADE,
    name       TEXT NOT NULL,
    grader     TEXT NOT NULL CHECK (grader IN ('exact', 'contains', 'json')),
    items      JSONB NOT NULL,        -- [{"variables": {...}, "expected": "..."}]
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (team_id, name)
);

CREATE TABLE eval_runs (
    id          BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    prompt_id   BIGINT NOT NULL REFERENCES prompts (id) ON DELETE CASCADE,
    dataset_id  BIGINT NOT NULL REFERENCES datasets (id) ON DELETE CASCADE,
    versions    INTEGER[] NOT NULL,
    models      TEXT[] NOT NULL,
    status      TEXT NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'done', 'failed')),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ
);

CREATE TABLE eval_results (
    run_id     BIGINT NOT NULL REFERENCES eval_runs (id) ON DELETE CASCADE,
    version    INTEGER NOT NULL,
    model      TEXT NOT NULL,
    item       INTEGER NOT NULL,      -- position in the dataset
    output     TEXT,                  -- NULL when the call failed
    passed     BOOLEAN NOT NULL,
    latency_ms DOUBLE PRECISION,
    cost_inr   NUMERIC(14, 8) NOT NULL,
    error      TEXT,
    PRIMARY KEY (run_id, version, model, item)
);

ALTER TABLE traces ADD COLUMN prompt_name TEXT, ADD COLUMN prompt_version INTEGER;
