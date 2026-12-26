-- Cash/terminal payment entry by the manager (owner rule 2026-12-27): the 'payment_confirmed'
-- event records how much was taken and how, for the admin's end-of-day cash check.
ALTER TABLE academy_subscription_events ADD COLUMN IF NOT EXISTS amount INTEGER;
ALTER TABLE academy_subscription_events ADD COLUMN IF NOT EXISTS payment_method TEXT;
