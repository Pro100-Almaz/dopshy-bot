-- ТЗ item 5: a file (photo/PDF, possibly a receipt) from a client with an unpaid
-- booking is not answered; if no ApiPay payment follows within ~3 minutes the
-- admin is alerted once. seen = when the file came in, alerted = the one alert.
ALTER TABLE bookings
    ADD COLUMN IF NOT EXISTS receipt_seen_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS receipt_alerted_at TIMESTAMPTZ;
