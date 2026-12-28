# ruff: noqa: F811  (pytest fixtures imported from test_consent)
"""Tester round 4 — break attempts on the round-4 fixes (series delete, sweeper,
bill_hold) and leftovers. Real code, no network (round-1 guard).
Defects are strict xfail."""
import threading
import time

import pytest

from tests.test_booking_money_close import (  # noqa: F401 — helpers + fixtures
    _batch, _get, _post, _q, _quiet, _run_migration, _to_past, cancelled_invoices,
)
from tests.test_booking_money_close_tester import no_network  # noqa: F401 — autouse guard
from tests.test_booking_money_close_tester2 import _crossing
from tests.test_consent import _HDR, _row, api, apipay, outbox  # noqa: F401


@pytest.mark.xfail(strict=True, reason="DEFECT: cancel_all_bookings locks only rows already closed; "
                   "a partner closed inside the window is cancelled by the 026 trigger")
def test_series_delete_racing_a_close_of_the_partner_keeps_it(api, apipay, cancelled_invoices):
    """Another session closes the day-crossing partner between the closed-check
    and the UPDATE (simulated by holding the partner's row lock, then closing)."""
    from integrations import booking_service
    from integrations.repo.postgres import _conn
    first, second = _crossing(api, "2028-05-04", field=4)
    _q("UPDATE bookings SET state = 'confirmed' WHERE id IN (%s, %s)", first, second)
    res = {}
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM bookings WHERE id = %s FOR UPDATE", (second,))
            t = threading.Thread(target=lambda: res.update(
                r=booking_service.cancel_all_bookings(first, actor_type="manager")))
            t.start()
            time.sleep(1.0)
            cur.execute("UPDATE bookings SET closed_at = NOW(), closed_by = 'race' WHERE id = %s", (second,))
    t.join(10)
    assert res, "cancel_all_bookings did not finish"
    assert _row(second)["closed_at"] is not None
    assert _row(second)["state"] == "confirmed", "a closed booking was cancelled"


@pytest.mark.xfail(strict=True, reason="DEFECT (bot-direct only; backend caps at 99,999,999): "
                   "amounts above NUMERIC(12,2) give 500 instead of 400")
def test_huge_amounts_are_a_400_not_a_500(api, apipay, cancelled_invoices):
    bid = _batch(api, "2028-05-02")
    _to_past(bid)
    assert _post(api, bid, "close", paid_cash=1e11, paid_kaspi_qr=0).status_code == 400
    bid2 = _batch(api, "2028-05-03")
    assert _post(api, bid2, "avans-received", amount=1e11).status_code == 400


def test_bad_amount_types_are_refused(api, apipay):
    bid = _batch(api, "2028-05-05")
    for amount in ("abc", True, -5, 0, "NaN", "Infinity"):
        r = _post(api, bid, "avans-received", amount=amount)
        assert r.status_code == 400, (amount, r.get_json())
    assert _row(bid)["avans_received_at"] is None and float(_row(bid)["paid_avans"]) == 10000
    _to_past(bid)
    for cash in ("Infinity", "NaN", -1, None, "x"):
        r = _post(api, bid, "close", paid_cash=cash, paid_kaspi_qr=0)
        assert r.status_code == 400, (cash, r.get_json())
    assert _row(bid)["closed_at"] is None


def test_auto_close_splits_a_day_crossing_game_across_deploy_midnight(api, apipay, cancelled_invoices):
    """Game 23:00-01:00 started yesterday: the first half (ends 23:59:59) is auto-closed,
    the second half (ends 01:00 today) shows red. Documented behaviour: the
    manager can still close the red half and nothing else moves."""
    first, second = _crossing(api, "2028-05-01", field=4)
    _q("UPDATE bookings SET state = 'confirmed' WHERE id IN (%s, %s)", first, second)
    _q("UPDATE bookings SET date = (NOW() AT TIME ZONE 'Asia/Almaty')::date - 1 WHERE id = %s", first)
    _q("UPDATE bookings SET date = (NOW() AT TIME ZONE 'Asia/Almaty')::date WHERE id = %s", second)
    _run_migration()
    assert _row(first)["closed_by"] == "system:migration-077"
    assert _get(api, second)["needs_close"] is True
    r = _post(api, second, "close", paid_cash=0, paid_kaspi_qr=0)
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["data"]["close_status"] == "closed"
    assert _row(first)["state"] == "confirmed" and _row(first)["closed_by"] == "system:migration-077"


def test_sweeper_still_releases_and_wipes_chat_for_an_open_expired_row(monkeypatch, api, apipay):
    """Round-4 sweeper change must not stop the normal release + chat wipe."""
    from integrations import apipay_service, consent_flow, sweeper
    bid = _batch(api, "2028-05-06")
    _q("UPDATE bookings SET reserved_until = NOW() - interval '1 minute' WHERE id = %s", bid)
    cleared = []
    monkeypatch.setattr(sweeper, "clear_history", lambda key: cleared.append(key))
    monkeypatch.setattr(consent_flow, "expire_stale", lambda: None)
    monkeypatch.setattr(apipay_service, "cancel_invoices_for_bookings", lambda *a, **k: None)
    monkeypatch.setattr(apipay_service, "on_bookings_cancelled", lambda *a, **k: None)
    sweeper.sweep_expired_bookings()
    assert _row(bid)["state"] in ("unpaid", "cancelled")
    assert cleared, "chat history not cleared on a real release"
    n = len(cleared)
    sweeper.sweep_expired_bookings()
    assert len(cleared) == n, "second sweep wiped the chat again"


def test_bill_hold_route_answers_409_for_closed_hold(api, apipay):
    from tests.test_booking_money_close import _seed
    bid = _seed(phone="77005550009", state="awaiting_payment", payment_method="hold_without_payment",
                paid_avans=0)
    _to_past(bid)
    _q("UPDATE bookings SET reserved_until = NOW() + interval '5 hours' WHERE id = %s", bid)
    _run_migration()
    r = api.post(f"/api/manager/bookings/{bid}/request-payment", json={"kaspi_phone": "77005550009"},
                 headers=_HDR)
    assert r.status_code == 409 and r.get_json()["code"] == "BOOKING_CLOSED", r.get_json()
    assert apipay["created"] == []
