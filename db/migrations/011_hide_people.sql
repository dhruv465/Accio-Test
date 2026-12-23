-- Also hide names and postal addresses. Off by default: many chat apps need the customer's name.
ALTER TABLE teams ADD COLUMN hide_people BOOLEAN NOT NULL DEFAULT FALSE;
UPDATE teams SET hide_people = TRUE WHERE name = 'refund-agent';
