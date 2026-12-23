-- One team that the public dashboard login may change, so visitors can try prompts and evals.
INSERT INTO teams (name, rpm, budget_inr) VALUES ('playground', 60, 100) ON CONFLICT DO NOTHING;

INSERT INTO prompts (team_id, name) SELECT id, 'is-refund' FROM teams WHERE name = 'playground'
ON CONFLICT DO NOTHING;
INSERT INTO prompt_versions (prompt_id, version, messages, note)
SELECT p.id, v.version, v.messages::jsonb, v.note
FROM prompts p JOIN teams t ON t.id = p.team_id AND t.name = 'playground', (VALUES
    (1, '[{"role": "user", "content": "Is this about a refund? {{text}}"}]', 'First try'),
    (2, '[{"role": "system", "content": "You sort customer messages for a food delivery app. Reply with one word: yes if the customer wants money back, no if not."}, {"role": "user", "content": "{{text}}"}]', 'Asks for one word')
) AS v (version, messages, note)
WHERE p.name = 'is-refund' ON CONFLICT DO NOTHING;
UPDATE prompts SET live_version = 1
WHERE name = 'is-refund' AND live_version IS NULL
  AND team_id = (SELECT id FROM teams WHERE name = 'playground');

INSERT INTO datasets (team_id, name, grader, items)
SELECT id, 'refund-messages', 'exact', '[
    {"variables": {"text": "My biryani came cold, I want my money back"}, "expected": "yes"},
    {"variables": {"text": "Where is my order?"}, "expected": "no"},
    {"variables": {"text": "Paisa wapas karo, khana kharab tha"}, "expected": "yes"},
    {"variables": {"text": "Can I add extra raita?"}, "expected": "no"},
    {"variables": {"text": "You charged me twice, please return one payment"}, "expected": "yes"},
    {"variables": {"text": "Thanks, the refund arrived today!"}, "expected": "no"}
]'::jsonb FROM teams WHERE name = 'playground' ON CONFLICT DO NOTHING;
