-- Freeze is a date range decided up front (owner decision 2026-12-27): the 'frozen' event
-- carries [from_date, to_date]; end_date moves by its length and the status stays 'active'.
ALTER TABLE academy_subscription_events ADD COLUMN IF NOT EXISTS from_date DATE;
ALTER TABLE academy_subscription_events ADD COLUMN IF NOT EXISTS to_date DATE;
