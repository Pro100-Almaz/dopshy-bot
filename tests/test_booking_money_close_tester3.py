# ruff: noqa: F811  (pytest fixtures imported from test_consent)
"""Tester round 3 — break attempts on the round-3 fixes (open-half edits,
cancel paths) and on rows migration 077 auto-closes while still awaiting_*.
Real code, no network (round-1 guard). Round-4 fixes turned the four defects into passing tests.
"""
from integrations import consent_flow, sweeper
from integrations.repo import booking_repo
from tests.test_booking_money_close import (  # noqa: F401 — helpers + fixtures
    _get, _post, _q, _quiet, _run_migration, _seed, _to_past, cancelled_invoices,
)
from tests.test_booking_money_close_tester import no_network  # noqa: F401 — autouse guard
from tests.test_booking_money_close_tester2 import _crossing
from tests.test_consent import _HDR, _row, api, apipay, outbox  # noqa: F401


def _auto_closed_hold(phone="77005550001", reserved="NOW() + interval '5 hours'"):
    """A 24h hold whose game ended yesterday but whose hold has not run out at
    deploy: migration 077 closes it and leaves it awaiting_payment."""
    bid = _seed(phone=phone, state="awaiting_payment", payment_method="hold_without_payment",
                paid_avans=0)
    _to_past(bid)
    _q(f"UPDATE bookings SET reserved_until = {reserved} WHERE id = %s", bid)
    _run_migration()
    row = _row(bid)
    assert row["closed_by"] == "system:migration-077" and row["state"] == "awaiting_payment"
    return bid


def test_open_half_full_edit_modal_resend_with_slot_fields(api, apipay, cancelled_invoices):
    """The edit modal resends date/time/field/price/status: unchanged → 200."""
    first, second = _crossing(api, "2028-04-01", field=1)
    assert _post(api, first, "close", paid_cash=0, paid_kaspi_qr=0).status_code == 200
    cur = _row(second)
    body = {"date": str(cur["date"]), "time_start": str(cur["time_start"])[:5],
            "time_end": str(cur["time_end"])[:5], "field": cur["field"],
            "price_total": float(cur["price_total"]), "status": cur["state"],
            "paid_avans": float(cur["paid_avans"]), "paid_cash": 2500, "paid_kaspi_qr": 0,
            "notes": "n", "customer_name": cur["customer_name"]}
    r = api.patch(f"/api/manager/bookings/{second}", json=body, headers=_HDR)
    assert r.status_code == 200, r.get_json()
    assert _get(api, second)["paid_cash"] == 2500
    assert _row(first)["closed_at"] is not None and _row(first)["state"] == "confirmed"


def test_late_apipay_payment_after_close_counted_once(api, apipay, cancelled_invoices):
    """Close cancels the invoice; a webhook that still lands must not double count."""
    from tests.test_booking_money_close import _batch, _pay
    bid = _batch(api, "2028-04-02")
    _to_past(bid)
    data = _post(api, bid, "close", paid_cash=4000, paid_kaspi_qr=0).get_json()["data"]
    assert data["paid_received"] == 4000
    _pay(bid)
    after = _get(api, bid)
    assert after["close_status"] == "closed"
    assert after["paid_received"] in (4000, 4000 + after["paid_api"])
    assert after["paid_received"] == after["paid_api"] + after["paid_cash"] + after["paid_kaspi_qr"]


def test_series_delete_from_open_half_with_closed_partner(api, apipay, cancelled_invoices):
    first, second = _crossing(api, "2028-04-03", field=2)
    assert _post(api, first, "close", paid_cash=0, paid_kaspi_qr=0).status_code == 200
    r = api.delete(f"/api/manager/bookings/all/{second}", headers=_HDR)
    assert _row(second)["state"] == "confirmed"          # nothing cancelled either way
    assert r.status_code == 409 and r.get_json()["code"] == "BOOKING_CLOSED", r.get_json()


def test_sweeper_leaves_auto_closed_expired_hold_alone(monkeypatch):
    bid = _auto_closed_hold()
    _q("UPDATE bookings SET reserved_until = NOW() - interval '1 minute' WHERE id = %s", bid)
    cleared = []
    monkeypatch.setattr(sweeper, "clear_history", lambda key: cleared.append(key))
    monkeypatch.setattr(consent_flow, "expire_stale", lambda: None)
    from integrations import apipay_service
    monkeypatch.setattr(apipay_service, "cancel_invoices_for_bookings", lambda *a, **k: None)
    for _ in range(3):
        sweeper.sweep_expired_bookings()
    assert _row(bid)["state"] == "awaiting_payment"      # the guard holds: money kept
    assert cleared == [], f"history cleared {len(cleared)}x in 3 sweeps"
    assert bid not in [b["id"] for b in booking_repo.get_expired_bookings(3600)]


def test_bill_hold_refuses_closed_hold(apipay):
    bid = _auto_closed_hold(phone="77005550002")
    res = consent_flow.bill_hold(bid, kaspi_phone="77005550002", link_reason="tester: no kaspi")
    assert res["ok"] is False, res
    assert _row(bid)["payment_method"] == "hold_without_payment"


def test_bot_chat_cancel_skips_closed_awaiting_row():
    bid = _seed(phone="77005550003", state="awaiting_payment", paid_avans=0)
    _to_past(bid)
    _run_migration()
    assert _row(bid)["closed_at"] is not None
    booking_repo.cancel_draft_awaiting_payment("77005550003")
    assert _row(bid)["state"] == "awaiting_payment"


def test_series_delete_on_target_already_cancelled_audits_cancelled_row(api, apipay, cancelled_invoices):
    """Event/history go on a row this call really cancelled, never on the skipped target."""
    from integrations import booking_service
    first, second = _crossing(api, "2028-04-04", field=3)
    _q("UPDATE bookings SET group_transition = NULL WHERE id IN (%s, %s)", first, second)
    _q("UPDATE bookings SET group_repetition = (SELECT gen_random_uuid()) WHERE id IN (%s, %s)", first, second)
    _q("UPDATE bookings SET state = 'cancelled' WHERE id = %s", first)
    before = _q("SELECT count(*) AS n FROM booking_events WHERE booking_id = %s AND event = 'cancelled'",
                first)[0]["n"]
    res = booking_service.cancel_all_bookings(first, actor_type="manager")
    assert res["ok"] and res["data"]["cancelled_ids"] == [second], res
    assert _q("SELECT count(*) AS n FROM booking_events WHERE booking_id = %s AND event = 'cancelled'",
              first)[0]["n"] == before
    assert _q("SELECT count(*) AS n FROM booking_events WHERE booking_id = %s AND event = 'cancelled'",
              second)[0]["n"] >= 1
