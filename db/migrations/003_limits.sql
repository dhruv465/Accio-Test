ALTER TABLE teams ADD COLUMN token_budget BIGINT CHECK (token_budget >= 0); -- NULL means no limit

-- True when the provider reported no usage (say the client left early) and we had to estimate.
ALTER TABLE traces ADD COLUMN usage_estimated BOOLEAN NOT NULL DEFAULT FALSE;
