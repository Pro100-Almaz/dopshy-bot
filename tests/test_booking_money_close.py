# ruff: noqa: F811  (pytest fixtures imported from test_consent)
"""Owner answers 1-4: the received avans («алдым»), three sums on every
booking, closing a booking after the game, and the 15-minute hold.

No real WhatsApp/ApiPay: the `apipay`/`outbox` fixtures of test_consent stub
both, conftest blocks every other HTTP call.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import psycopg2.extras
import pytest

import config
from integrations import apipay_service, booking_refunds, sweeper
from integrations.repo.postgres import _conn
from tests.test_consent import (  # noqa: F401 — fixtures
    _HDR, _WA, _row, _slot, api, apipay, outbox,
)

_FS = "70000000000"
_MIGRATION = Path(__file__).parent.parent / "migrations" / "077_booking_money_close.sql"


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    from integrations.sheets import booking_sheets
    monkeypatch.setattr(booking_sheets, "refresh_all_bookings", lambda *a, **k: None)
    monkeypatch.setattr(booking_sheets, "refresh_week_sheet", lambda *a, **k: None)
    monkeypatch.setattr(config, "FS_DOPSY_PHONE", _FS)
    monkeypatch.setattr(config, "PAYMENT_TTL_SECONDS", 900)


@pytest.fixture
def cancelled_invoices(monkeypatch):
    calls = []
    monkeypatch.setattr(apipay_service, "cancel_invoices_for_bookings",
                        lambda ids, reason: calls.append((list(ids), reason)))
    return calls


def _q(sql, *params):
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(sql, params)
            return [dict(r) for r in cur.fetchall()] if cur.description else []


def _history(bid):
    return [r["description"] for r in
            _q("SELECT description FROM booking_history WHERE booking_id = %s ORDER BY id", bid)]


def _batch(api, date, **extra):
    r = api.post("/api/manager/bookings/batch",
                 json={"phone": _WA, "customer": "Иван", "slots": [_slot(1, date)], **extra},
                 headers=_HDR)
    assert r.status_code == 200, r.get_json()
    return r.get_json()["booking_ids"][0]


def _get(api, bid):
    r = api.get(f"/api/manager/bookings/{bid}", headers=_HDR)
    assert r.status_code == 200
    return r.get_json()["data"]


def _pay(bid):
    (inv,) = _q("SELECT invoice_id FROM apipay_invoices WHERE %s = ANY(booking_ids)", bid)
    res = apipay_service.apply_webhook_status(inv["invoice_id"], "paid")
    apipay_service.after_transition(res["invoice"], res["changed"], res["released"],
                                    res["paid"], res["status"])


def _to_past(bid, days_ago=1):
    """Move the game into the past (creation refuses past slots); the
    compute-fields trigger derives start_at/end_at from the date."""
    _q("UPDATE bookings SET date = (NOW() AT TIME ZONE 'Asia/Almaty')::date - %s WHERE id = %s",
       days_ago, bid)


def _post(api, bid, action, **body):
    return api.post(f"/api/manager/bookings/{bid}/{action}", json=body, headers=_HDR)


def _contract(bid):
    (c,) = _q("INSERT INTO contracts (customer_name, start_date, end_date, price) "
              "VALUES ('ТОО', '2027-01-01', '2027-12-31', 100000) RETURNING id")
    _q("INSERT INTO contract_bookings (contract_id, booking_id) VALUES (%s, %s)", c["id"], bid)


def _fs(api, date, field=1):
    r = api.post("/api/manager/bookings/batch",
                 json={"fs_dopsy": True, "slots": [_slot(field, date)]}, headers=_HDR)
    assert r.status_code == 200, r.get_json()
    return r.get_json()["booking_ids"][0]


# ---------------------------------------------------------------------------
# Owner answer 1 — the avans counts only when received
# ---------------------------------------------------------------------------

def test_cash_on_top_of_an_unpaid_expected_avans_is_not_17000(api, apipay):
    bid = _batch(api, "2027-12-01")
    assert _row(bid)["paid_avans"] == 10000
    r = api.patch(f"/api/manager/bookings/{bid}", json={"paid_cash": 7000, "status": "confirmed"},
                  headers=_HDR)
    assert r.status_code == 200, r.get_json()
    data = _get(api, bid)
    assert data["paid_received"] == 7000
    assert data["remaining"] == data["price_total"] - 7000
    assert data["avans_received"] is False


def test_typed_prepayment_is_the_expected_avans_and_counted_once(api, apipay):
    bid = _batch(api, "2027-12-02", prepayment=5000)
    assert _row(bid)["paid_avans"] == 5000
    _pay(bid)
    assert _get(api, bid)["paid_received"] == 5000


def test_typed_prepayment_is_split_over_the_charged_slots(api, apipay):
    r = api.post("/api/manager/bookings/batch",
                 json={"phone": _WA, "prepayment": 9000,
                       "slots": [_slot(1, "2027-12-03"), _slot(2, "2027-12-03")]}, headers=_HDR)
    ids = r.get_json()["booking_ids"]
    assert [_row(b)["paid_avans"] for b in ids] == [4500, 4500]


def test_raising_the_expected_avans_is_not_a_payment(api, apipay, cancelled_invoices):
    bid = _batch(api, "2027-12-04")
    api.patch(f"/api/manager/bookings/{bid}", json={"paid_avans": 12000}, headers=_HDR)
    assert _row(bid)["first_paid_at"] is None and _get(api, bid)["paid_received"] == 0

    assert _post(api, bid, "avans-received").status_code == 200
    stamped = _row(bid)["first_paid_at"]
    assert stamped is not None and _row(bid)["avans_received_at"] == stamped
    api.patch(f"/api/manager/bookings/{bid}", json={"paid_cash": 3000}, headers=_HDR)
    assert _row(bid)["first_paid_at"] == stamped
    assert _get(api, bid)["paid_received"] == 15000


# ---------------------------------------------------------------------------
# «Аванс алдым»
# ---------------------------------------------------------------------------

def test_avans_received_confirms_once(api, apipay, outbox, cancelled_invoices):
    bid = _batch(api, "2027-12-05")
    before = len(outbox)
    r = _post(api, bid, "avans-received", source="m@x.kz")
    assert r.status_code == 200, r.get_json()
    data = r.get_json()["data"]
    assert data["state"] == "confirmed" and data["avans_received"] is True
    assert data["avans_received_by"] == "m@x.kz" and data["paid_received"] == 10000
    assert cancelled_invoices == [([bid], "confirmed_by_admin")]
    assert any("получен" in h for h in _history(bid))
    assert _q("SELECT 1 FROM booking_events WHERE booking_id = %s AND event = 'avans_received'", bid)
    assert len(outbox) == before + 1          # the client's «подтверждена»

    again = _post(api, bid, "avans-received")
    assert again.status_code == 200 and len(outbox) == before + 1
    assert len(cancelled_invoices) == 1


def test_avans_received_needs_an_amount_when_none_expected(api, apipay, cancelled_invoices):
    r = api.post("/api/manager/bookings/batch",
                 json={"hold_without_payment": True, "phone": _WA, "slots": [_slot(1, "2027-12-06")]},
                 headers=_HDR)
    bid = r.get_json()["booking_ids"][0]
    r = _post(api, bid, "avans-received")
    assert r.status_code == 400 and r.get_json()["code"] == "AMOUNT_REQUIRED"
    r = _post(api, bid, "avans-received", amount=8000)
    assert r.status_code == 200 and r.get_json()["data"]["paid_received"] == 8000
    assert _post(api, bid, "avans-received", amount=-1).get_json()["code"] == "INVALID"


def test_avans_received_refused_for_fs_dopsy_and_contract(api, apipay):
    assert _post(api, _fs(api, "2027-12-07"), "avans-received", amount=1).get_json()["code"] \
        == "NOT_APPLICABLE"
    bid = _batch(api, "2027-12-08")
    _contract(bid)
    r = _post(api, bid, "avans-received")
    assert r.status_code == 409 and r.get_json()["code"] == "NOT_APPLICABLE"


def test_avans_received_after_any_apipay_payment_is_refused(api, apipay):
    bid = _batch(api, "2027-12-09", prepayment=5000)
    _q("UPDATE bookings SET paid_avans = 10000 WHERE id = %s", bid)   # an old mismatch
    _pay(bid)
    r = _post(api, bid, "avans-received")
    assert r.status_code == 409 and r.get_json()["code"] == "ALREADY_PAID_ONLINE"
    assert _get(api, bid)["paid_received"] == 5000


def test_avans_received_reinstates_an_unpaid_row_or_reports_the_slot(api, apipay, cancelled_invoices):
    bid = _batch(api, "2027-12-10")
    _q("UPDATE bookings SET state = 'unpaid' WHERE id = %s", bid)
    other = _batch(api, "2027-12-10")
    r = _post(api, bid, "avans-received")
    assert r.status_code == 409 and r.get_json()["code"] == "SLOT_TAKEN"
    assert _row(bid)["avans_received_at"] is None

    _q("UPDATE bookings SET state = 'cancelled' WHERE id = %s", other)
    r = _post(api, bid, "avans-received")
    assert r.status_code == 200 and _row(bid)["state"] == "confirmed"


def test_avans_received_wrong_state(api, apipay):
    bid = _batch(api, "2027-12-11")
    _q("UPDATE bookings SET state = 'cancelled' WHERE id = %s", bid)
    assert _post(api, bid, "avans-received").get_json()["code"] == "BOOKING_WRONG_STATE"
    assert _post(api, 999999, "avans-received").status_code == 404


def test_undo_clears_first_paid_at_only_without_other_money(api, apipay, cancelled_invoices):
    bid = _batch(api, "2027-12-12")
    _post(api, bid, "avans-received")
    r = _post(api, bid, "avans-received", received=False)
    assert r.status_code == 200 and r.get_json()["data"]["avans_received"] is False
    assert _row(bid)["first_paid_at"] is None
    assert any("снята" in h for h in _history(bid))

    _post(api, bid, "avans-received")
    api.patch(f"/api/manager/bookings/{bid}", json={"paid_cash": 1000}, headers=_HDR)
    _post(api, bid, "avans-received", received=False)
    assert _row(bid)["first_paid_at"] is not None


# ---------------------------------------------------------------------------
# Owner answer 2 — closing
# ---------------------------------------------------------------------------

def test_close_records_money_and_locks(api, apipay, cancelled_invoices):
    bid = _batch(api, "2027-12-13")
    api.patch(f"/api/manager/bookings/{bid}", json={"status": "confirmed"}, headers=_HDR)
    _to_past(bid)
    assert _get(api, bid)["close_status"] == "not_closed" and _get(api, bid)["needs_close"] is True

    r = _post(api, bid, "close", paid_cash=20000, paid_kaspi_qr=5000, comment="всё", source="m@x.kz")
    assert r.status_code == 200, r.get_json()
    data = r.get_json()["data"]
    assert data["close_status"] == "closed" and data["needs_close"] is False
    assert data["closed_by"] == "m@x.kz" and data["closed_at"]
    assert data["paid_cash"] == 20000 and data["paid_kaspi_qr"] == 5000
    assert data["paid_received"] == 25000                 # the expected avans was never marked
    assert data["remaining"] == data["price_total"] - 25000
    assert any(h.startswith("Бронь закрыта") and "всё" in h for h in _history(bid))

    again = _post(api, bid, "close", paid_cash=0, paid_kaspi_qr=0)
    assert again.status_code == 409 and again.get_json()["code"] == "ALREADY_CLOSED"


def test_close_marks_the_avans_and_confirms_an_awaiting_row(api, apipay, cancelled_invoices):
    bid = _batch(api, "2027-12-14")
    _to_past(bid)
    r = _post(api, bid, "close", paid_cash=0, paid_kaspi_qr=0, avans_received=True)
    assert r.status_code == 200, r.get_json()
    data = r.get_json()["data"]
    assert data["state"] == "confirmed" and data["avans_received"] is True
    assert data["paid_received"] == 10000
    assert cancelled_invoices == [([bid], "confirmed_by_admin")]


def test_close_refusals(api, apipay):
    future = _batch(api, "2027-12-15")
    assert _post(api, future, "close", paid_cash=0, paid_kaspi_qr=0).get_json()["code"] \
        == "GAME_NOT_STARTED"
    fs = _fs(api, "2027-12-15", field=2)
    _to_past(fs)
    assert _post(api, fs, "close", paid_cash=0, paid_kaspi_qr=0).get_json()["code"] == "NOT_CLOSABLE"
    gone = _batch(api, "2027-12-16")
    _to_past(gone)
    _q("UPDATE bookings SET state = 'cancelled' WHERE id = %s", gone)
    r = _post(api, gone, "close", paid_cash=0, paid_kaspi_qr=0)
    assert r.status_code == 409 and r.get_json()["code"] == "BOOKING_WRONG_STATE"
    r = _post(api, gone, "close", paid_cash=-5, paid_kaspi_qr=0)
    assert r.status_code == 400 and r.get_json()["code"] == "INVALID"
    paid = _batch(api, "2027-12-17", prepayment=5000)
    _pay(paid)
    _to_past(paid, days_ago=2)
    r = _post(api, paid, "close", paid_cash=0, paid_kaspi_qr=0, avans_received=True)
    assert r.get_json()["code"] == "ALREADY_PAID_ONLINE" and _row(paid)["closed_at"] is None


def test_closed_booking_refuses_money_edits_until_reopened(api, apipay, cancelled_invoices):
    bid = _batch(api, "2027-12-18")
    _to_past(bid)
    _post(api, bid, "close", paid_cash=1000, paid_kaspi_qr=0)
    row = _row(bid)

    r = api.patch(f"/api/manager/bookings/{bid}", json={"paid_cash": 2000}, headers=_HDR)
    assert r.status_code == 409 and r.get_json()["code"] == "BOOKING_CLOSED"
    resend = {"paid_cash": 1000, "paid_kaspi_qr": 0, "paid_avans": 10000,
              "price_total": float(row["price_total"]), "status": "confirmed", "field_id": 1,
              "date": str(row["date"]), "time_start": "10:00", "time_end": "11:00",
              "notes": "без изменений денег", "customer": "Иван"}
    r = api.patch(f"/api/manager/bookings/{bid}", json=resend, headers=_HDR)
    assert r.status_code == 200, r.get_json()
    assert _row(bid)["notes"] == "без изменений денег"
    assert api.delete(f"/api/manager/bookings/{bid}", headers=_HDR).status_code == 409
    assert _post(api, bid, "avans-received").get_json()["code"] == "BOOKING_CLOSED"

    r = _post(api, bid, "reopen", reason="ошибка")
    assert r.status_code == 200 and r.get_json()["data"]["closed_at"] == ""
    assert r.get_json()["data"]["paid_cash"] == 1000
    assert any("открыта снова" in h for h in _history(bid))
    assert api.patch(f"/api/manager/bookings/{bid}", json={"paid_cash": 2000},
                     headers=_HDR).status_code == 200
    r = _post(api, bid, "reopen")
    assert r.status_code == 409 and r.get_json()["code"] == "NOT_CLOSED"


def test_refund_on_a_closed_booking_raises_remaining(api, apipay, cancelled_invoices):
    bid = _batch(api, "2027-12-19")
    _to_past(bid)
    _post(api, bid, "close", paid_cash=0, paid_kaspi_qr=0, avans_received=True)
    before = _get(api, bid)["remaining"]
    _q("INSERT INTO booking_refunds (booking_id, amount, created_by, method, state) "
       "VALUES (%s, 2000, 't', 'manual', 'recorded')", bid)
    after = _get(api, bid)
    assert after["remaining"] == before + 2000 and after["close_status"] == "closed"
    summary = booking_refunds.get_summary(bid)["data"]
    assert summary["paid_total"] == Decimal(10000)


# ---------------------------------------------------------------------------
# close_status / remaining table (no DB)
# ---------------------------------------------------------------------------

_NOW = datetime(2027, 1, 1, 12, tzinfo=timezone.utc)


@pytest.mark.no_db
@pytest.mark.parametrize("row,status,remaining", [
    ({"is_fs_dopsy": True, "state": "confirmed"}, "fs_dopsy", 0),
    ({"has_contract": True, "state": "confirmed", "end_at": _NOW - timedelta(hours=1)}, "contract", None),
    ({"closed_at": _NOW, "state": "confirmed"}, "closed", 10000),
    ({"state": "cancelled", "end_at": _NOW - timedelta(hours=1)}, "not_applicable", None),
    ({"state": "confirmed", "end_at": _NOW - timedelta(hours=1)}, "not_closed", 10000),
    ({"state": "awaiting_payment", "end_at": _NOW + timedelta(hours=1)}, "open", 10000),
    ({"state": "confirmed", "end_at": None}, "open", 10000),
])
def test_close_status_table(row, status, remaining):
    m = booking_refunds.money({"price_total": 10000, **row}, 0, now=_NOW)
    assert m["close_status"] == status
    assert m["remaining"] == (None if remaining is None else Decimal(remaining))
    assert m["needs_close"] is (status == "not_closed")


@pytest.mark.no_db
def test_fs_dopsy_row_hides_the_system_phone():
    from blueprints.manager_api import _combine_bookings_payments
    (row,) = _combine_bookings_payments([{"id": 1, "is_fs_dopsy": True, "phone": _FS,
                                          "state": "confirmed"}], [])
    assert row["phone"] is None and row["remaining"] == 0 and row["needs_close"] is False


# ---------------------------------------------------------------------------
# Owner answer 3 — the server owns the 15-minute hold
# ---------------------------------------------------------------------------

def test_site_booking_released_after_15_min_hold_kept(api, apipay):
    site = _batch(api, "2027-12-20", consent={"accepted": True}, reserved_until=60)
    (r,) = _q("SELECT EXTRACT(EPOCH FROM reserved_until - NOW()) AS s FROM bookings WHERE id = %s", site)
    assert 870 < float(r["s"]) <= 900
    hold = api.post("/api/manager/bookings/batch",
                    json={"hold_without_payment": True, "phone": _WA,
                          "slots": [_slot(2, "2027-12-20")]}, headers=_HDR).get_json()["booking_ids"][0]
    _q("UPDATE bookings SET reserved_until = NOW() - interval '1 second' WHERE id = %s", site)
    sweeper.sweep_expired_bookings()
    assert _row(site)["state"] in ("cancelled", "unpaid")
    assert _row(hold)["state"] == "awaiting_payment"


# ---------------------------------------------------------------------------
# Migration 077
# ---------------------------------------------------------------------------

def _seed(**cols):
    base = {"phone": "77001234567", "customer_name": "x", "field": 1, "format": "5x5",
            "state": "confirmed", "price_total": 30000, "paid_avans": 0, "date": "2026-01-01",
            "time_start": "10:00", "time_end": "11:00"}
    base.update(cols)
    keys = ", ".join(base)
    marks = ", ".join(["%s"] * len(base))
    (r,) = _q(f"INSERT INTO bookings ({keys}, start_at, end_at) VALUES ({marks}, "
              "NOW() - interval '2 days', NOW() - interval '2 days' + interval '1 hour') RETURNING id",
              *base.values())
    return r["id"]


def _run_migration():
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(_MIGRATION.read_text())


def test_migration_077_backfill_and_auto_close():
    apipay_era = _seed(paid_avans=10000, payment_method="kaspi_invoice")
    _q("UPDATE bookings SET paid_cash = 7000 WHERE id = %s", apipay_era)
    _q("INSERT INTO apipay_invoices (external_order_id, phone, amount, booking_ids, status) "
       "VALUES ('o1', '77001234567', 10000, ARRAY[%s], 'expired')", apipay_era)
    typed = _seed(paid_avans=5000, date="2026-01-02", time_start="12:00", time_end="13:00")
    _q("UPDATE bookings SET first_paid_at = NOW() - interval '3 days' WHERE id = %s", typed)
    _q("INSERT INTO booking_history (booking_id, source, description) "
       "VALUES (%s, 'm', 'Изменен сумма полученного аванса с 0 на 5000')", typed)
    _q("UPDATE bookings SET payment_method = 'kaspi_invoice' WHERE id = %s", typed)
    legacy = _seed(paid_avans=4000, date="2026-01-03")
    _q("UPDATE bookings SET first_paid_at = NOW() - interval '3 days', "
       "created_at = NOW() - interval '1 year' WHERE id = %s", legacy)
    # Same shape, created in the ApiPay era (a repeating row nobody billed): not marked.
    series = _seed(paid_avans=4000, date="2026-01-05")
    _q("UPDATE bookings SET first_paid_at = NOW() - interval '3 days' WHERE id = %s", series)
    never = _seed(paid_avans=4000, date="2026-01-04")
    today = _seed(time_start="00:00", time_end="00:30")
    _q("UPDATE bookings SET date = (NOW() AT TIME ZONE 'Asia/Almaty')::date WHERE id = %s", today)
    fs = _seed(date="2026-01-06", is_fs_dopsy=True)

    _run_migration()

    assert _row(apipay_era)["avans_received_at"] is None
    assert booking_refunds.money(_row(apipay_era), 0)["paid_received"] == 7000
    assert _row(typed)["avans_received_at"] is not None
    assert _row(legacy)["avans_received_by"] == "system:migration-077"
    assert _row(never)["avans_received_at"] is None
    assert _row(series)["avans_received_at"] is None
    assert _row(apipay_era)["closed_by"] == "system:migration-077"
    assert _row(apipay_era)["state"] == "confirmed"
    assert _row(today)["closed_at"] is None and _row(fs)["closed_at"] is None

    snapshot = _q("SELECT id, avans_received_at, closed_at FROM bookings ORDER BY id")
    _run_migration()
    assert _q("SELECT id, avans_received_at, closed_at FROM bookings ORDER BY id") == snapshot
