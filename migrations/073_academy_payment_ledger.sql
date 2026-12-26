-- Immutable cash ledger (owner rule 2026-12-27): one row per confirmed payment, a snapshot that
-- survives student/subscription deletion (no FKs on purpose). payments-log reads this table.
CREATE TABLE IF NOT EXISTS academy_payment_ledger (
    id SERIAL PRIMARY KEY,
    sport TEXT NOT NULL,
    subscription_id INTEGER,
    student_id INTEGER,
    student_name TEXT,
    parent_phone TEXT,
    group_name TEXT,
    type_name TEXT,
    amount INTEGER NOT NULL,
    payment_method TEXT NOT NULL,
    confirmed_by_email TEXT,
    confirmed_by_name TEXT,
    confirmed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_academy_payment_ledger_sport_at ON academy_payment_ledger (sport, confirmed_at);

INSERT INTO academy_payment_ledger (sport, subscription_id, student_id, student_name, parent_phone, group_name,
                                    type_name, amount, payment_method, confirmed_by_email, confirmed_by_name,
                                    confirmed_at)
SELECT s.sport, s.id, s.user_id, u.child_name, u.parent_phone, g.group_name, s.type_name,
       COALESCE(e.amount, s.final_price), COALESCE(e.payment_method, s.payment_method),
       s.payment_confirmed_by_email, e.actor_name, s.payment_confirmed_at
FROM academy_subscriptions s
JOIN academy_users u ON u.id = s.user_id
LEFT JOIN academy_groups g ON g.id = s.group_id
LEFT JOIN LATERAL (
    SELECT amount, payment_method, actor_name FROM academy_subscription_events
    WHERE subscription_id = s.id AND kind = 'payment_confirmed'
    ORDER BY id DESC LIMIT 1
) e ON TRUE
WHERE s.payment_confirmed_at IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM academy_payment_ledger l WHERE l.subscription_id = s.id);
