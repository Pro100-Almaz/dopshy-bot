-- ТЗ item 2: «FS Dopsy» internal bookings — the football school using its own
-- field. Flag set once at creation (manager API); such a booking is free,
-- confirmed at once, never auto-released and never billed. The price is held
-- at 0 here so every writer (manager edits, reschedules, manual SQL) obeys it.
ALTER TABLE bookings ADD COLUMN IF NOT EXISTS is_fs_dopsy BOOLEAN NOT NULL DEFAULT FALSE;

CREATE OR REPLACE FUNCTION bookings_fs_dopsy_zero_price() RETURNS trigger AS $$
BEGIN
    IF NEW.is_fs_dopsy THEN
        NEW.price_total := 0;
        NEW.price_before_discount := NULL;
        NEW.discount_amount := 0;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- Name sorts after bookings_compute_fields_trg: BEFORE triggers fire in name
-- order, so this runs after the price is computed and has the last word.
DROP TRIGGER IF EXISTS bookings_fs_dopsy_zero_price_trg ON bookings;
CREATE TRIGGER bookings_fs_dopsy_zero_price_trg
    BEFORE INSERT OR UPDATE ON bookings
    FOR EACH ROW EXECUTE FUNCTION bookings_fs_dopsy_zero_price();
