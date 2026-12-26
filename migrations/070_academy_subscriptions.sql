-- Academy subscriptions: catalogs, subscriptions + events, student comments,
-- client change log, trainers. See backend spec 2026-12-26-academy-subscriptions.

CREATE TABLE IF NOT EXISTS academy_trainers (
    id SERIAL PRIMARY KEY,
    full_name TEXT NOT NULL,
    sport TEXT CHECK (sport IS NULL OR sport IN ('football', 'boxing')),
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS academy_subscription_types (
    id SERIAL PRIMARY KEY,
    sport TEXT NOT NULL CHECK (sport IN ('football', 'boxing')),
    name TEXT NOT NULL,
    audience TEXT NOT NULL DEFAULT 'child' CHECK (audience IN ('child', 'adult')),
    duration_months INTEGER NOT NULL CHECK (duration_months >= 1),
    price INTEGER NOT NULL CHECK (price >= 0),
    perks TEXT,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS academy_discount_types (
    id SERIAL PRIMARY KEY,
    sport TEXT CHECK (sport IS NULL OR sport IN ('football', 'boxing')),
    name TEXT NOT NULL,
    amount INTEGER NOT NULL CHECK (amount > 0),
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    sort_order INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS academy_subscriptions (
    id SERIAL PRIMARY KEY,
    sport TEXT NOT NULL CHECK (sport IN ('football', 'boxing')),
    user_id INTEGER NOT NULL REFERENCES academy_users(id) ON DELETE CASCADE,
    group_id INTEGER REFERENCES academy_groups(id) ON DELETE SET NULL,
    type_id INTEGER REFERENCES academy_subscription_types(id) ON DELETE SET NULL,
    type_name TEXT NOT NULL,
    duration_months INTEGER NOT NULL,
    start_date DATE NOT NULL,
    end_date DATE NOT NULL,
    base_price INTEGER NOT NULL CHECK (base_price >= 0),
    discount_amount INTEGER NOT NULL DEFAULT 0 CHECK (discount_amount >= 0),
    final_price INTEGER NOT NULL CHECK (final_price >= 0),
    discount_name TEXT,
    custom_discount_reason TEXT,
    payment_method TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending_payment',
    frozen_since DATE,
    created_by_email TEXT,
    created_by_name TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    payment_confirmed_by_email TEXT,
    payment_confirmed_at TIMESTAMPTZ,
    CHECK (end_date >= start_date),
    CHECK (status IN ('pending_payment', 'active', 'frozen', 'cancelled')),
    CHECK (payment_method IN ('kaspi_terminal', 'kaspi_remote', 'cash'))
);

CREATE INDEX IF NOT EXISTS idx_academy_subscriptions_user_status
    ON academy_subscriptions (user_id, status);

CREATE TABLE IF NOT EXISTS academy_subscription_events (
    id SERIAL PRIMARY KEY,
    subscription_id INTEGER NOT NULL REFERENCES academy_subscriptions(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN (
        'created', 'payment_confirmed', 'extended', 'frozen', 'unfrozen', 'dates_edited', 'cancelled'
    )),
    days INTEGER,
    reason TEXT,
    old_end_date DATE,
    new_end_date DATE,
    actor_email TEXT,
    actor_name TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_academy_subscription_events_sub
    ON academy_subscription_events (subscription_id);

CREATE TABLE IF NOT EXISTS academy_student_comments (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES academy_users(id) ON DELETE CASCADE,
    text TEXT NOT NULL CHECK (char_length(text) BETWEEN 1 AND 2000),
    attachment_path TEXT,
    attachment_mime TEXT,
    attachment_name TEXT,
    author_email TEXT,
    author_name TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_academy_student_comments_user
    ON academy_student_comments (user_id);

CREATE TABLE IF NOT EXISTS academy_client_changes (
    id SERIAL PRIMARY KEY,
    entity TEXT NOT NULL CHECK (entity IN ('student', 'customer')),
    entity_id TEXT NOT NULL,
    field TEXT NOT NULL,
    old_value TEXT,
    new_value TEXT,
    actor_email TEXT,
    actor_name TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE academy_users ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ;
ALTER TABLE academy_users ADD COLUMN IF NOT EXISTS archived_by_email TEXT;
ALTER TABLE academy_users ADD COLUMN IF NOT EXISTS parent_name TEXT;
-- 018 created child_birth_date but 040 dropped it; the client edit needs it back.
ALTER TABLE academy_users ADD COLUMN IF NOT EXISTS child_birth_date DATE;

ALTER TABLE academy_groups ADD COLUMN IF NOT EXISTS trainer_id INTEGER REFERENCES academy_trainers(id);
ALTER TABLE academy_groups ADD COLUMN IF NOT EXISTS assistant_trainer_id INTEGER REFERENCES academy_trainers(id);

-- Seed catalogs (idempotent by sport + audience + name).
INSERT INTO academy_subscription_types (sport, name, audience, duration_months, price, perks, sort_order)
SELECT v.sport, v.name, v.audience, v.duration_months, v.price, v.perks, v.sort_order
FROM (VALUES
    ('football', '1 месяц',          'child', 1, 28000, NULL,               1),
    ('football', '2 раза в неделю',  'child', 1, 23000, NULL,               2),
    ('football', '3 месяца',         'child', 3, 75000, 'форма в подарок',  3),
    ('boxing',   'Топтық',           'child', 1, 30000, NULL,               1),
    ('boxing',   'Шағын топ',        'child', 1, 40000, NULL,               2),
    ('boxing',   'Жеке',             'child', 1, 50000, NULL,               3),
    ('boxing',   'Топтық',           'adult', 1, 40000, NULL,               4),
    ('boxing',   'Шағын топ',        'adult', 1, 50000, NULL,               5),
    ('boxing',   'Жеке',             'adult', 1, 60000, NULL,               6)
) AS v(sport, name, audience, duration_months, price, perks, sort_order)
WHERE NOT EXISTS (
    SELECT 1 FROM academy_subscription_types t
    WHERE t.sport = v.sport AND t.audience = v.audience AND t.name = v.name
);

INSERT INTO academy_discount_types (sport, name, amount, sort_order)
SELECT v.sport, v.name, v.amount, v.sort_order
FROM (VALUES
    ('football', 'Второй ребёнок',    5000, 1),
    ('football', 'Многодетная семья', 3000, 2)
) AS v(sport, name, amount, sort_order)
WHERE NOT EXISTS (
    SELECT 1 FROM academy_discount_types d
    WHERE d.sport = v.sport AND d.name = v.name
);
