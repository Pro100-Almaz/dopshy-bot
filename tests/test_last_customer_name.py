"""booking_repo.get_last_customer_name: the name prefilled on the website link."""

import uuid

from integrations.repo import booking_repo
from integrations.repo.postgres import _conn

_P = "77011234567"


def _booking(phone, name, created_at, is_test=False):
    with _conn() as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO bookings (phone, customer_name, date, time_start, time_end, field, format, "
            "players, state, source, client_token, created_at, is_test) "
            "VALUES (%s, %s, '2030-01-01', '18:00', '19:00', 1, '5x5', 8, 'draft', 'whatsapp', %s, %s, %s)",
            (phone, name, str(uuid.uuid4()), created_at, is_test))


def _unnamed_customer():
    # the bookings trigger copies the FIRST booking's name into customers; clear it
    # so the booking-history fallback is what is under test
    with _conn() as conn, conn.cursor() as cur:
        cur.execute("UPDATE customers SET name = NULL WHERE phone = %s", (_P,))


def test_name_from_latest_booking():
    _booking(_P, "Аян", "2030-01-01 10:00+00")
    _booking(_P, "Ерсултан", "2030-01-02 10:00+00")
    _unnamed_customer()
    assert booking_repo.get_last_customer_name(_P) == "Ерсултан"


def test_registered_customer_name_wins():
    with _conn() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO customers (name, phone) VALUES ('Арман', %s)", (_P,))
    _booking(_P, "Ерсултан", "2030-01-02 10:00+00")
    assert booking_repo.get_last_customer_name(_P) == "Арман"


def test_phone_spelling_variants():
    _booking("+" + _P, "Ерсултан", "2030-01-02 10:00+00")
    assert booking_repo.get_last_customer_name(_P) == "Ерсултан"


def test_test_bookings_ignored():
    _booking(_P, "Тест", "2030-01-02 10:00+00", is_test=True)
    _unnamed_customer()
    assert booking_repo.get_last_customer_name(_P) is None


def test_unknown_phone_is_none():
    assert booking_repo.get_last_customer_name("77000000000") is None
