-- ТЗ item 5, acceptance 2: a file (possibly a receipt) from a number with no
-- unpaid booking → the bot stays silent and the admin gets one signal per
-- number per day. A row is the claim; both workers dedup on the primary key.
CREATE TABLE IF NOT EXISTS receipt_no_booking_alerts (
    phone      TEXT PRIMARY KEY,
    alerted_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
