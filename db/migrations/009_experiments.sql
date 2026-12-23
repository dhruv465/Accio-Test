-- A team can compare two models on its real traffic. One experiment runs at a time.
CREATE TABLE experiments (
    id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    team_id    BIGINT NOT NULL REFERENCES teams (id) ON DELETE CASCADE,
    kind       TEXT NOT NULL CHECK (kind IN ('ab', 'shadow')),
    model_a    TEXT,              -- NULL for shadow, where the normal routing answers
    model_b    TEXT NOT NULL,
    percent    INTEGER NOT NULL CHECK (percent BETWEEN 1 AND 100),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    ended_at   TIMESTAMPTZ,
    CHECK (kind = 'shadow' OR model_a IS NOT NULL)
);
CREATE UNIQUE INDEX experiments_one_running_idx ON experiments (team_id) WHERE ended_at IS NULL;

ALTER TABLE traces
    ADD COLUMN experiment_id BIGINT,
    ADD COLUMN variant TEXT CHECK (variant IN ('a', 'b')),
    ADD COLUMN similarity DOUBLE PRECISION;  -- shadow answers only: how close to the real one
CREATE INDEX traces_experiment_idx ON traces (experiment_id) WHERE experiment_id IS NOT NULL;

-- Was the answer good? Sent by the team's own app. The trace may arrive a moment later.
CREATE TABLE feedback (
    trace_id   UUID NOT NULL,
    team_id    BIGINT NOT NULL REFERENCES teams (id) ON DELETE CASCADE,
    good       BOOLEAN NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (trace_id, team_id)
);
