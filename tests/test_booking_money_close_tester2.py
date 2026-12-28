# ruff: noqa: F811  (pytest fixtures imported from test_consent)
"""Tester round 2 — break attempts on the round-2 fixes (day-crossing lock,
series avans, migration clause (b), FS Dopsy countdown). Real routes, no
network (the round-1 no_network guard is reused). Defects are strict xfail.
"""

from tests.test_booking_money_close import (  # noqa: F401 — helpers + fixtures
    _batch, _fs, _get, _post, _q, _quiet, _run_migration, _seed, _to_past, cancelled_invoices,
)
from tests.test_booking_money_close_tester import no_network  # noqa: F401 — autouse guard
from tests.test_consent import _HDR, _WA, _row, _slot, api, apipay, outbox  # noqa: F401


def _crossing(api, date, field=1):
    r = api.post("/api/manager/bookings/batch",
                 json={"phone": _WA, "slots": [_slot(field, date, ts="23:00", te="01:00")]},
                 headers=_HDR)
    assert r.status_code == 200, r.get_json()
    first, second = sorted(r.get_json()["booking_ids"])
    _q("UPDATE bookings SET date = date - 800 WHERE id = ANY(%s)", [first, second])
    return first, second


def test_open_half_edit_modal_resend_records_cash(api, apipay, cancelled_invoices):
    first, second = _crossing(api, "2028-03-01")
    assert _post(api, first, "close", paid_cash=0, paid_kaspi_qr=0).status_code == 200
    cur = _row(second)
    # What BookingPage inline edit sends: buckets + the unchanged status.
    r = api.patch(f"/api/manager/bookings/{second}",
                  json={"paid_cash": 4000, "paid_kaspi_qr": 0, "paid_avans": float(cur["paid_avans"]),
                        "status": cur["state"]}, headers=_HDR)
    assert r.status_code == 200, r.get_json()
    assert _get(api, second)["paid_cash"] == 4000


def test_delete_open_half_leaves_closed_half_alone(api, apipay, cancelled_invoices):
    first, second = _crossing(api, "2028-03-02", field=2)
    assert _post(api, first, "close", paid_cash=5000, paid_kaspi_qr=0).status_code == 200
    r = api.delete(f"/api/manager/bookings/{second}", headers=_HDR)
    assert r.status_code == 409 and r.get_json()["code"] == "BOOKING_CLOSED", r.get_json()
    assert _row(first)["state"] == "confirmed" and _row(second)["state"] != "cancelled"


def test_series_delete_does_not_cancel_closed_rows(api, apipay, cancelled_invoices):
    r = api.post("/api/manager/bookings/batch",
                 json={"phone": _WA, "slots": [{**_slot(3, "2028-03-06"), "repeat_mode": "weekly",
                                                "repeat_until": "2028-03-20"}]}, headers=_HDR)
    assert r.status_code == 200, r.get_json()
    ids = sorted(r.get_json()["booking_ids"])
    _q("UPDATE bookings SET date = date - 800 WHERE id = %s", ids[0])
    assert _post(api, ids[0], "close", paid_cash=8000, paid_kaspi_qr=0).status_code == 200
    r = api.delete(f"/api/manager/bookings/all/{ids[0]}", headers=_HDR)
    assert r.status_code == 409 and r.get_json()["code"] == "BOOKING_CLOSED"
    assert _row(ids[0])["state"] == "confirmed"
    # From an open row: a closed later row is skipped, the open ones go.
    _q("UPDATE bookings SET closed_at = NOW() WHERE id = %s", ids[2])
    before = _row(ids[2])["state"]
    r = api.delete(f"/api/manager/bookings/all/{ids[1]}", headers=_HDR)
    assert r.status_code == 200, r.get_json()
    assert [_row(i)["state"] for i in ids] == ["confirmed", "cancelled", before]


def test_reopened_open_half_patch_works_again(api, apipay, cancelled_invoices):
    first, second = _crossing(api, "2028-03-03", field=3)
    _post(api, first, "close", paid_cash=0, paid_kaspi_qr=0)
    assert _post(api, first, "reopen").status_code == 200
    r = api.patch(f"/api/manager/bookings/{second}", json={"status": "cancelled"}, headers=_HDR)
    assert r.status_code == 200, r.get_json()


def test_series_row_marked_with_amount_counts_once(api, apipay, cancelled_invoices):
    r = api.post("/api/manager/bookings/batch",
                 json={"phone": _WA, "slots": [{**_slot(4, "2028-03-07"), "repeat_mode": "weekly",
                                                "repeat_until": "2028-03-21"}]}, headers=_HDR)
    sid = sorted(r.get_json()["booking_ids"])[0]
    assert _row(sid)["paid_avans"] == 0
    assert _post(api, sid, "avans-received").get_json()["code"] == "AMOUNT_REQUIRED"
    data = _post(api, sid, "avans-received", amount=6000).get_json()["data"]
    assert data["paid_received"] == 6000 and data["remaining"] == data["price_total"] - 6000
    assert _post(api, sid, "avans-received", amount=6000).get_json()["data"]["paid_received"] == 6000


def test_fs_dopsy_with_hold_flag_still_no_countdown(api, apipay):
    r = api.post("/api/manager/bookings/batch",
                 json={"fs_dopsy": True, "hold_without_payment": True, "slots": [_slot(5, "2028-03-08")]},
                 headers=_HDR)
    if r.status_code != 200:
        return  # refusing the combination is also fine
    bid = r.get_json()["booking_ids"][0]
    row = _get(api, bid)
    assert row["reserved_until"] in (None, "") and row["state"] == "confirmed"


def test_clause_b_with_no_invoices_at_all_marks_legacy_rows():
    _q("DELETE FROM apipay_invoices")
    legacy = _seed(paid_avans=5000, date="2025-06-01")
    _q("UPDATE bookings SET first_paid_at = NOW() - interval '400 days', "
       "created_at = NOW() - interval '400 days' WHERE id = %s", legacy)
    _run_migration()
    assert _row(legacy)["avans_received_by"] == "system:migration-077"


def test_open_half_real_status_change_still_refused(api, apipay, cancelled_invoices):
    first, second = _crossing(api, "2028-03-04", field=4)
    assert _post(api, first, "close", paid_cash=0, paid_kaspi_qr=0).status_code == 200
    r = api.patch(f"/api/manager/bookings/{second}", json={"status": "cancelled"}, headers=_HDR)
    assert r.status_code == 409 and r.get_json()["code"] == "BOOKING_CLOSED"
    assert _row(first)["state"] == "confirmed"
