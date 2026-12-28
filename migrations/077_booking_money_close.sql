-- Money a booking really received, and closing a booking after the game.
--
-- Owner answer 1 (avans, option A): bookings.paid_avans is the EXPECTED avans.
-- It is money only when it came through ApiPay (a `payments` row) or a manager
-- explicitly marked it received («алдым»):
--   avans_received_at / avans_received_by   the mark (NULL = only expected)
-- Owner answer 2: after the game the manager records what was collected and
-- CLOSES the booking:
--   closed_at / closed_by                   NULL = not closed
--
-- Idempotent: every statement can run again and change nothing.

ALTER TABLE bookings ADD COLUMN IF NOT EXISTS avans_received_at TIMESTAMPTZ;
ALTER TABLE bookings ADD COLUMN IF NOT EXISTS avans_received_by TEXT;
ALTER TABLE bookings ADD COLUMN IF NOT EXISTS closed_at TIMESTAMPTZ;
ALTER TABLE bookings ADD COLUMN IF NOT EXISTS closed_by TEXT;

-- first_paid_at (066) no longer moves on paid_avans: raising the EXPECTED avans
-- is not a payment. It is stamped by a cash / Kaspi QR raise, or by the avans
-- being marked received (at the mark's time).
CREATE OR REPLACE FUNCTION bookings_stamp_first_paid() RETURNS trigger AS $$
BEGIN
    IF NEW.first_paid_at IS NULL AND (
        COALESCE(NEW.paid_kaspi_qr, 0) + COALESCE(NEW.paid_cash, 0)
          > COALESCE(OLD.paid_kaspi_qr, 0) + COALESCE(OLD.paid_cash, 0)
        OR (OLD.avans_received_at IS NULL AND NEW.avans_received_at IS NOT NULL)
    ) THEN
        NEW.first_paid_at := COALESCE(NEW.avans_received_at, NOW());
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS bookings_stamp_first_paid_trg ON bookings;
CREATE TRIGGER bookings_stamp_first_paid_trg
    BEFORE UPDATE OF paid_kaspi_qr, paid_cash, avans_received_at ON bookings
    FOR EACH ROW EXECUTE FUNCTION bookings_stamp_first_paid();

-- Avans backfill. Only bookings that were paid at all, are not waiting for a
-- payment, and expect more avans than ApiPay brought in.
--   (a) a manager typed the received avans («Изменен сумма полученного аванса …»)
--   (b) legacy bookings with no ApiPay invoice and no payment method, created
--       before the first ApiPay invoice: their avans was typed at creation as
--       money already taken. (ApiPay-era rows without an invoice — repeating
--       series, holds — never had their avans taken.)
-- DRY RUN before deploy: run the two SELECTs with COUNT(*) instead of UPDATE.
UPDATE bookings b
   SET avans_received_at = src.at, avans_received_by = 'system:migration-077'
  FROM (SELECT booking_id, MIN(created_at) AS at FROM booking_history
         WHERE description LIKE 'Изменен сумма полученного аванса%' AND booking_id IS NOT NULL
         GROUP BY booking_id) src
 WHERE b.id = src.booking_id
   AND b.avans_received_at IS NULL
   AND b.first_paid_at IS NOT NULL
   AND b.state NOT IN ('draft', 'awaiting_consent', 'awaiting_payment', 'unpaid')
   AND b.paid_avans > COALESCE((SELECT SUM(p.amount) FROM payments p
                                 WHERE p.booking_id = b.id AND p.status = 'accepted'), 0);

UPDATE bookings b
   SET avans_received_at = b.first_paid_at, avans_received_by = 'system:migration-077'
 WHERE b.avans_received_at IS NULL
   AND b.first_paid_at IS NOT NULL
   AND b.payment_method IS NULL
   AND NOT EXISTS (SELECT 1 FROM apipay_invoices ai WHERE b.id = ANY(ai.booking_ids))
   AND b.created_at < COALESCE((SELECT MIN(ai.created_at) FROM apipay_invoices ai), 'infinity')
   AND b.state NOT IN ('draft', 'awaiting_consent', 'awaiting_payment', 'unpaid')
   AND b.paid_avans > COALESCE((SELECT SUM(p.amount) FROM payments p
                                 WHERE p.booking_id = b.id AND p.status = 'accepted'), 0);

-- Auto-close the past: every active booking whose game ended before today
-- (Asia/Almaty) is closed by the system, so only games from deploy day on can
-- show red «Не закрыта». The state is NOT changed (a past awaiting_* row stays
-- what it was — it must not become confirmed revenue). FS Dopsy and contract
-- bookings are never closed. DRY RUN: SELECT state, COUNT(*) … GROUP BY state.
UPDATE bookings b
   SET closed_at = NOW(), closed_by = 'system:migration-077'
 WHERE b.closed_at IS NULL
   AND b.state IN ('confirmed', 'awaiting_payment', 'awaiting_consent')
   AND NOT b.is_fs_dopsy
   AND NOT EXISTS (SELECT 1 FROM contract_bookings cb WHERE cb.booking_id = b.id)
   AND b.end_at < (date_trunc('day', NOW() AT TIME ZONE 'Asia/Almaty') AT TIME ZONE 'Asia/Almaty');

-- A closed half of a day-crossing game keeps its state: the 026 sync trigger
-- never rewrites it, whichever cancel path moves the open partner.
CREATE OR REPLACE FUNCTION bookings_sync_group_transition() RETURNS trigger AS $$
BEGIN
    IF current_setting('app.syncing_group_transition', true) = 'true' THEN
        RETURN NEW;
    END IF;

    IF NEW.group_transition IS NOT NULL AND (
        OLD.state IS DISTINCT FROM NEW.state OR
        OLD.source IS DISTINCT FROM NEW.source OR
        OLD.customer_name IS DISTINCT FROM NEW.customer_name OR
        OLD.field IS DISTINCT FROM NEW.field
    ) THEN
        PERFORM set_config('app.syncing_group_transition', 'true', true);
        UPDATE bookings SET
            state         = NEW.state,
            source        = NEW.source,
            customer_name = NEW.customer_name,
            field         = NEW.field,
            updated_at    = NOW()
        WHERE group_transition = NEW.group_transition
          AND id != NEW.id
          AND closed_at IS NULL;
        PERFORM set_config('app.syncing_group_transition', 'false', true);
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
