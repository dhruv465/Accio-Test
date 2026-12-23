-- Mock data for the refund agent. Days are stored as a number, so the demo never goes out of date.
CREATE TABLE orders (
    id                 TEXT PRIMARY KEY,
    customer           TEXT NOT NULL,
    items              TEXT NOT NULL,
    amount_inr         INTEGER NOT NULL,
    status             TEXT NOT NULL CHECK (status IN ('preparing', 'delivered', 'cancelled')),
    delivered_days_ago INTEGER
);
INSERT INTO orders VALUES
    ('ORD-1001', 'Asha',   '1 paneer biryani, 1 raita',    349,  'delivered', 0),
    ('ORD-1002', 'Rohan',  '2 masala dosa',                240,  'delivered', 2),
    ('ORD-1003', 'Meera',  '1 veg thali',                  280,  'delivered', 12),
    ('ORD-1004', 'Kabir',  'Party order: 10 butter naan, 6 dal makhani', 2450, 'delivered', 1),
    ('ORD-1005', 'Fatima', '1 cold coffee',                160,  'preparing', NULL),
    ('ORD-1006', 'Joel',   '1 chicken roll',               190,  'cancelled', NULL);

CREATE TABLE agent_sessions (
    id         UUID PRIMARY KEY,
    messages   JSONB NOT NULL,        -- the conversation in OpenAI format, tool calls included
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Refunds belong to a session, so one visitor's demo does not use up the orders for the next.
CREATE TABLE refunds (
    session_id UUID NOT NULL REFERENCES agent_sessions (id) ON DELETE CASCADE,
    order_id   TEXT NOT NULL REFERENCES orders (id),
    amount_inr INTEGER NOT NULL,
    reason     TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (session_id, order_id)  -- an order is refunded once, even if the model asks twice
);
