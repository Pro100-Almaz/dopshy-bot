# ruff: noqa: F811  (pytest fixtures imported from test_consent / test_fs_dopsy_unpaid)
"""Tester round 2 — ТЗ v1.1 items 2 and 4: attempts to break the round-2 fixes.
Senders and ApiPay are the stubs of test_consent; conftest blocks other HTTP.
"""
import pytest

import config
from integrations import sweeper
from integrations.repo import booking_repo
from tests.test_consent import _HDR, _WA, _row, _slot, api, apipay, outbox  # noqa: F401
from tests.test_fs_dopsy_unpaid import (  # noqa: F401 — fixtures + helpers
    _FS, _admin_batch, _age, _fs, _history, _pay, _q, _quiet, sent,
)


def _held(bid, date):
    return any(b["id"] == bid for b in booking_repo.get_booked_slots(date, date))


def _no_http(monkeypatch):
    import requests
    for name in ("get", "post", "put", "patch", "delete", "request"):
        monkeypatch.setattr(requests, name, lambda *a, _n=name, **k: pytest.fail(f"HTTP {_n}"))


def _report(date):
    from integrations import document_service
    return document_service.build_arena_extract_data(
        {"bot_type": "arena", "start_date": date, "end_date": date})["summary"]


# ---------------------------------------------------------------------------
# Item 4
# ---------------------------------------------------------------------------

def test_reinstated_booking_counts_its_avans_once_in_panel_and_report(api, apipay, sent):
    bid = _admin_batch(api, "2028-01-10")
    _age(bid, -1)
    sweeper.sweep_expired_bookings()
    assert _row(bid)["state"] == "unpaid"
    _pay(bid)
    assert _row(bid)["state"] == "confirmed"
    rows = api.get("/api/manager/bookings/range/2028-01-10/2028-01-10", headers=_HDR).get_json()["data"]
    row = next(r for r in rows if r["id"] == bid)
    assert float(row["paid_received"]) == config.APIPAY_AVANS_PER_BOOKING
    assert float(_report("2028-01-10")["total_paid_amount"]) == config.APIPAY_AVANS_PER_BOOKING


def test_late_payment_on_slot_taken_by_fs_dopsy_alerts_and_leaves_fs_alone(api, apipay, sent):
    bid = _admin_batch(api, "2028-01-11")
    _age(bid, -1)
    sweeper.sweep_expired_bookings()
    fs = _fs(api, _slot(1, "2028-01-11")).get_json()["booking_ids"][0]
    sent["client"].clear()

    res = _pay(bid)

    assert res["changed"] == [] and _row(bid)["state"] == "unpaid"
    assert _row(fs)["state"] == "confirmed" and _row(fs)["is_fs_dopsy"]
    assert len(sent["admin"]) == 1 and sent["client"] == []


def test_mixed_sweep_releases_only_the_hold_and_notifies_once(api, apipay, sent):
    hold = _admin_batch(api, "2028-01-12")
    fs = _fs(api, _slot(2, "2028-01-12")).get_json()["booking_ids"][0]
    _q("UPDATE bookings SET reserved_until = NOW() - interval '1 hour'")
    sent["client"].clear()
    sweeper.sweep_expired_bookings()
    sweeper.sweep_expired_bookings()           # the other gunicorn worker
    assert _row(hold)["state"] == "unpaid" and _row(fs)["state"] == "confirmed"
    assert [k for _, k, _ in sent["client"]] == ["ttl_unpaid"]
    events = _q("SELECT event FROM booking_events WHERE booking_id = %s AND event = 'unpaid'", hold)
    assert len(events) == 1, "one auto-release, one audit row"


def test_stale_sweep_list_never_releases_twice(api, apipay, sent):
    bid = _admin_batch(api, "2028-01-13")
    _age(bid, -1)
    row = {"id": bid, "phone": _WA, "state": "awaiting_payment"}
    assert sweeper.cancel_expired_row(row) is True
    assert sweeper.cancel_expired_row(row) is False


def test_hold_extended_after_select_is_not_released(api, apipay, sent):
    bid = _admin_batch(api, "2028-01-14")
    _age(bid, 600)                            # still 10 minutes to go
    assert sweeper.cancel_expired_row({"id": bid, "phone": _WA, "state": "awaiting_payment"}) is False
    assert _row(bid)["state"] == "awaiting_payment" and _held(bid, "2028-01-14")


# ---------------------------------------------------------------------------
# Item 2
# ---------------------------------------------------------------------------

def test_fs_dopsy_cancel_then_restore_stays_free_flagged_and_silent(api, monkeypatch):
    _no_http(monkeypatch)
    bid = _fs(api, _slot(1, "2028-01-15")).get_json()["booking_ids"][0]
    assert api.delete(f"/api/manager/bookings/{bid}", headers=_HDR).status_code == 200
    assert not _held(bid, "2028-01-15")
    r = api.patch(f"/api/manager/bookings/{bid}", json={"status": "confirmed"}, headers=_HDR)
    assert r.status_code == 200, r.get_json()
    row = _row(bid)
    assert row["state"] == "confirmed" and row["is_fs_dopsy"] and row["price_total"] == 0
    assert _held(bid, "2028-01-15")


def test_fs_dopsy_series_delete_sends_no_whatsapp(api, monkeypatch):
    _no_http(monkeypatch)
    monkeypatch.setattr(config, "BOT_ONLY_NUMBERS", frozenset())
    r = _fs(api, _slot(1, "2028-01-17", repeat_mode="weekly", repeat_until="2028-01-31"))
    ids = r.get_json()["booking_ids"]
    assert len(ids) == 3
    assert api.delete(f"/api/manager/bookings/all/{ids[0]}", headers=_HDR).status_code == 200
    assert {_row(b)["state"] for b in ids} == {"cancelled"}


def test_fs_dopsy_reschedule_sends_no_whatsapp_and_stays_free(api, monkeypatch):
    _no_http(monkeypatch)
    monkeypatch.setattr(config, "BOT_ONLY_NUMBERS", frozenset())
    bid = _fs(api, _slot(1, "2028-01-18", ts="10:00", te="11:00")).get_json()["booking_ids"][0]
    r = api.patch(f"/api/manager/bookings/{bid}", json={"date": "2028-01-19", "time_end": "13:00"},
                  headers=_HDR)
    assert r.status_code == 200, r.get_json()
    row = _row(bid)
    assert str(row["date"]) == "2028-01-19" and row["price_total"] == 0 and row["is_fs_dopsy"]


def test_fs_dopsy_refund_is_refused(api, apipay):
    bid = _fs(api, _slot(1, "2028-01-20")).get_json()["booking_ids"][0]
    r = api.post(f"/api/manager/bookings/{bid}/refunds", json={"amount": 1000}, headers=_HDR)
    assert r.status_code >= 400, r.get_json()


def test_fs_dopsy_listed_in_range_with_flag_and_no_money(api):
    bid = _fs(api, _slot(1, "2028-01-21")).get_json()["booking_ids"][0]
    rows = api.get("/api/manager/bookings/range/2028-01-21/2028-01-21", headers=_HDR).get_json()["data"]
    row = next(r for r in rows if r["id"] == bid)
    assert row["is_fs_dopsy"] is True and float(row["paid_received"]) == 0
    assert float(row["price_total"]) == 0


@pytest.mark.xfail(strict=True, reason="DEFECT R2-1: FS Dopsy system number listed in /api/manager/contacts")
def test_fs_dopsy_not_listed_in_contacts(api):
    _fs(api, _slot(1, "2028-01-22"))
    data = api.get("/api/manager/contacts?filter=booking", headers=_HDR).get_json()
    rows = data if isinstance(data, list) else data.get("data") or data.get("items") or []
    assert not any(str(c.get("phone", "")).lstrip("+") == _FS for c in rows), rows
