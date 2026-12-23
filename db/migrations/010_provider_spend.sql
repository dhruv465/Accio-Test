-- What the gateway has spent with each provider that has a spending cap, over all time.
-- It includes money held for calls that are still running.
CREATE TABLE provider_spend (
    provider  TEXT PRIMARY KEY,
    micro_usd BIGINT NOT NULL
);
