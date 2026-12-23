-- How many of each kind of personal detail were hidden, such as {"phone": 1}. Never the details.
ALTER TABLE traces ADD COLUMN redactions JSONB NOT NULL DEFAULT '{}';
