# ruff: noqa: F811  (pytest fixtures imported from test_consent)
"""Tester round 1 — owner answers 1-4 through the real routes, with every
outbound channel recorded: no request may leave the process.

xfail(strict=True) marks a defect found by the tester (see the reason).
"""
import pytest

import config
from integrations import booking_refunds, document_service, sweeper
from tests.test_booking_money_close import (  # noqa: F401 — helpers + fixtures
    _FS, _batch, _contract, _fs, _get, _history, _pay, _post, _q, _quiet, _run_migration, _seed,
    _to_past, cancelled_invoices,
)
from tests.test_consent import _HDR, _WA, _row, _slot, api, apipay, outbox  # noqa: F401


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Record (and refuse) every HTTP attempt; the test fails if any happened."""
    import httpx
    import requests

    from integrations.sheets import booking_sheets

    # The ApiPay webhook path syncs the sheet (Google OAuth): a view, stubbed.
    for name in ("upsert_booking_row", "_single_table_write"):
        monkeypatch.setattr(booking_sheets, name, lambda *a, **k: None)
    attempts = []

    def rec(*a, **k):
        attempts.append((a[1:3], k.get("url")))
        raise requests.ConnectionError("tester: network refused")

    for name in ("get", "post", "put", "patch", "delete", "request"):
        monkeypatch.setattr(requests, name, rec)
    monkeypatch.setattr(requests.Session, "request", rec)
    monkeypatch.setattr(httpx.Client, "send", rec)
    monkeypatch.setattr(httpx.AsyncClient, "send", rec)
    yield attempts
    assert attempts == [], f"network traffic attempted: {attempts}"


def _secs_left(bid):
    (r,) = _q("SELECT EXTRACT(EPOCH FROM reserved_until - NOW()) AS s FROM bookings WHERE id = %s", bid)
    return None if r["s"] is None else float(r["s"])


def _report(day):
    return document_service.build_arena_extract_data(
        {"bot_type": "arena", "start_date": day, "end_date": day})


def _hold(api, date, field=1):
    r = api.post("/api/manager/bookings/batch",
                 json={"hold_without_payment": True, "phone": _WA, "slots": [_slot(field, date)]},
                 headers=_HDR)
    assert r.status_code == 200, r.get_json()
    return r.get_json()["booking_ids"][0]


# ---------------------------------------------------------------------------
# Money: expected vs received
# ---------------------------------------------------------------------------

def test_expected_10000_plus_7000_cash_is_7000_everywhere(api, apipay, cancelled_invoices):
    bid = _batch(api, "2028-01-03")
    api.patch(f"/api/manager/bookings/{bid}", json={"paid_cash": 7000, "status": "confirmed"}, headers=_HDR)
    row = _get(api, bid)
    assert row["paid_received"] == 7000 and row["remaining"] == row["price_total"] - 7000
    assert booking_refunds.get_summary(bid)["data"]["paid_total"] == 7000
    # The arena report row agrees with the list.
    (rep,) = [r for r in _report("2028-01-03")["bookings"] if r["id"] == bid]
    assert rep["total_paid_amount"] == 7000 and rep["prepayment"] == 0
    assert rep["remaining"] == row["remaining"]


def test_mark_received_counts_avans_once_then_close_adds_cash(api, apipay, cancelled_invoices):
    bid = _batch(api, "2028-01-04")
    r = _post(api, bid, "avans-received")
    assert r.status_code == 200 and r.get_json()["data"]["paid_received"] == 10000
    assert _post(api, bid, "avans-received").get_json()["data"]["paid_received"] == 10000  # repeat no-op
    _to_past(bid)
    r = _post(api, bid, "close", paid_cash=3000, paid_kaspi_qr=0)
    data = r.get_json()["data"]
    assert data["paid_received"] == 13000 and data["remaining"] == data["price_total"] - 13000


def test_apipay_paid_then_mark_received_counts_once(api, apipay, cancelled_invoices):
    bid = _batch(api, "2028-01-05")
    _pay(bid)
    assert _get(api, bid)["paid_received"] == 10000
    r = _post(api, bid, "avans-received")
    assert r.status_code == 409 and r.get_json()["code"] == "ALREADY_PAID_ONLINE"
    _to_past(bid)
    r = _post(api, bid, "close", paid_cash=0, paid_kaspi_qr=0, avans_received=True)
    assert r.get_json()["code"] == "ALREADY_PAID_ONLINE"
    r = _post(api, bid, "close", paid_cash=0, paid_kaspi_qr=0)
    assert r.get_json()["data"]["paid_received"] == 10000


def test_unpaid_awaiting_booking_has_no_money(api, apipay):
    bid = _batch(api, "2028-01-06")
    row = _get(api, bid)
    assert row["state"] == "awaiting_payment" and row["paid_avans"] == 10000
    assert row["paid_received"] == 0 and row["avans_received"] is False
    assert row["remaining"] == row["price_total"] and row["close_status"] == "open"
    assert booking_refunds.get_summary(bid)["data"]["paid_total"] == 0


def test_bot_chat_style_row_mark_needs_amount(api, apipay, cancelled_invoices):
    """A row with no expected avans (paid_avans 0) and no ApiPay: amount required."""
    bid = _batch(api, "2028-01-07")
    _q("UPDATE bookings SET paid_avans = 0 WHERE id = %s", bid)
    assert _post(api, bid, "avans-received").get_json()["code"] == "AMOUNT_REQUIRED"
    r = _post(api, bid, "avans-received", amount="abc")
    assert r.status_code == 400 and r.get_json()["code"] == "INVALID"
    r = _post(api, bid, "avans-received", amount="NaN")
    assert r.status_code == 400


# ---------------------------------------------------------------------------
# 15-minute hold, server-enforced
# ---------------------------------------------------------------------------

def test_admin_booking_reserved_until_60_is_held_15_min_and_released(api, apipay):
    admin = _batch(api, "2028-01-08", reserved_until=60)
    site = _batch(api, "2028-01-08", reserved_until=600, consent={"accepted": True},
                  slots=[_slot(2, "2028-01-08")])
    for bid in (admin, site):
        assert 870 < _secs_left(bid) <= 900
    _q("UPDATE bookings SET reserved_until = NOW() - interval '1 second' WHERE id = ANY(%s)", [admin, site])
    sweeper.sweep_expired_bookings()
    assert _row(admin)["state"] in ("cancelled", "unpaid") and _row(site)["state"] in ("cancelled", "unpaid")
    for bid in (admin, site):
        row = _get(api, bid)
        assert row["close_status"] == "not_applicable" and row["remaining"] in (None, "")  # bot: "" = null


def test_admin_booking_without_apipay_is_also_15_min(api, monkeypatch):
    monkeypatch.setattr(config, "APIPAY_ENABLED", False)
    bid = _batch(api, "2028-01-09", reserved_until=60)
    assert 870 < _secs_left(bid) <= 900


def test_24h_hold_is_kept_by_the_sweeper(api, apipay):
    bid = _hold(api, "2028-01-10")
    assert 24 * 3600 - 60 < _secs_left(bid) <= 24 * 3600
    sweeper.sweep_expired_bookings()
    assert _row(bid)["state"] == "awaiting_payment"


def test_billed_hold_and_link_are_15_min(api, apipay):
    billed = _hold(api, "2028-01-11")
    r = api.post(f"/api/manager/bookings/{billed}/request-payment", json={}, headers=_HDR)
    assert r.status_code == 200, r.get_json()
    assert 870 < _secs_left(billed) <= 900

    apipay["no_kaspi"].add("87001234567")
    link = _hold(api, "2028-01-11", field=2)
    r = api.post(f"/api/manager/bookings/{link}/request-payment", json={}, headers=_HDR)
    assert r.status_code == 200 and r.get_json()["payment"]["method"] == "link"
    assert 870 < _secs_left(link) <= 900


def test_contract_booking_never_released_never_red(api, apipay):
    bid = _batch(api, "2028-01-12")
    _contract(bid)
    _q("UPDATE bookings SET reserved_until = NOW() - interval '1 minute' WHERE id = %s", bid)
    sweeper.sweep_expired_bookings()
    assert _row(bid)["state"] == "awaiting_payment"
    _to_past(bid)
    row = _get(api, bid)
    assert row["close_status"] == "contract" and row["needs_close"] is False and row["remaining"] in (None, "")
    assert _post(api, bid, "close", paid_cash=0, paid_kaspi_qr=0).get_json()["code"] == "NOT_CLOSABLE"


def test_fs_dopsy_never_red_and_phone_hidden(api, apipay):
    bid = _fs(api, "2028-01-13")
    _to_past(bid)
    row = _get(api, bid)
    assert row["close_status"] == "fs_dopsy" and row["needs_close"] is False and row["remaining"] == 0
    assert row["phone"] in (None, "") and _FS not in str(row)
    listed = api.get("/api/manager/bookings", headers=_HDR).get_json()
    assert _FS not in str(listed)


@pytest.mark.xfail(strict=True, reason="DEFECT: FS Dopsy rows now get reserved_until = NOW()+15 min "
                   "(the batch no longer passes reserved_until 0 for fs_dopsy); a confirmed, never-swept "
                   "row shows a payment countdown to any UI that follows the contract's 'use reserved_until'.")
def test_fs_dopsy_has_no_payment_countdown(api, apipay):
    bid = _fs(api, "2028-01-14")
    left = _secs_left(bid)
    assert left is None or left <= 5


# ---------------------------------------------------------------------------
# Closing
# ---------------------------------------------------------------------------

def test_ended_unclosed_is_red_close_reopen_cycle(api, apipay, cancelled_invoices):
    bid = _batch(api, "2028-01-15")
    _post(api, bid, "avans-received")
    _to_past(bid)
    assert _get(api, bid)["needs_close"] is True
    r = _post(api, bid, "close", paid_cash=5000, paid_kaspi_qr=2000, comment="ок", source="mgr@x.kz")
    data = r.get_json()["data"]
    assert data["close_status"] == "closed" and data["closed_by"] == "mgr@x.kz"
    assert data["paid_received"] == 17000
    assert any(h.startswith("Бронь закрыта") for h in _history(bid))
    for body in ({"status": "cancelled"}, {"paid_kaspi_qr": 1}, {"price_total": 1},
                 {"paid_avans": 1}, {"field_id": 2}, {"time_end": "12:00"}, {"date": "2028-02-01"}):
        r = api.patch(f"/api/manager/bookings/{bid}", json=body, headers=_HDR)
        assert r.status_code == 409 and r.get_json()["code"] == "BOOKING_CLOSED", body
    assert api.patch(f"/api/manager/bookings/{bid}", json={"notes": "x"}, headers=_HDR).status_code == 200
    assert _post(api, bid, "avans-received", received=False).get_json()["code"] == "BOOKING_CLOSED"
    assert _post(api, bid, "reopen").status_code == 200
    assert _get(api, bid)["needs_close"] is True                    # red again after reopen
    assert api.patch(f"/api/manager/bookings/{bid}", json={"paid_kaspi_qr": 0}, headers=_HDR).status_code == 200


def test_close_validation(api, apipay):
    bid = _batch(api, "2028-01-16")
    _to_past(bid)
    for body in ({}, {"paid_cash": 1}, {"paid_cash": "x", "paid_kaspi_qr": 0},
                 {"paid_cash": "Infinity", "paid_kaspi_qr": 0}, {"paid_cash": 0, "paid_kaspi_qr": 0, "comment": 5},
                 {"paid_cash": 0, "paid_kaspi_qr": 0, "avans_received": "yes"},
                 {"paid_cash": 0, "paid_kaspi_qr": 0, "comment": "x" * 501}):
        r = _post(api, bid, "close", **body)
        assert r.status_code == 400 and r.get_json()["code"] == "INVALID", body
    assert _row(bid)["closed_at"] is None


def test_refund_after_close_keeps_sums(api, apipay, cancelled_invoices):
    bid = _batch(api, "2028-01-17")
    _pay(bid)
    _to_past(bid)
    _post(api, bid, "close", paid_cash=20000, paid_kaspi_qr=0)
    before = _get(api, bid)
    _q("INSERT INTO booking_refunds (booking_id, amount, created_by, method, state) "
       "VALUES (%s, 3000, 't', 'manual', 'recorded')", bid)
    after = _get(api, bid)
    assert after["paid_received"] == before["paid_received"] == 30000
    assert after["remaining"] == before["remaining"] + 3000 and after["close_status"] == "closed"
    assert booking_refunds.get_summary(bid)["data"]["paid_total"] == 30000


@pytest.mark.xfail(strict=True, reason="DEFECT: the arena report's remaining ignores refunds "
                   "(get_report_bookings_in_range has no refunded_total; money(row, paid_api) gets 0), "
                   "so the report and the bookings list disagree after a refund.")
def test_report_remaining_matches_list_after_refund(api, apipay, cancelled_invoices):
    bid = _batch(api, "2028-01-20")
    _pay(bid)
    _q("INSERT INTO booking_refunds (booking_id, amount, created_by, method, state) "
       "VALUES (%s, 3000, 't', 'manual', 'recorded')", bid)
    (rep,) = [r for r in _report("2028-01-20")["bookings"] if r["id"] == bid]
    assert rep["remaining"] == _get(api, bid)["remaining"]


@pytest.mark.xfail(strict=True, reason="DEFECT: closed lock bypass on day-crossing bookings — PATCH "
                   "status on the open half syncs state to the CLOSED half via the 026 "
                   "group_transition trigger (closed row becomes cancelled, money unchanged).")
def test_closed_half_of_day_crossing_booking_keeps_its_state(api, apipay, cancelled_invoices):
    r = api.post("/api/manager/bookings/batch",
                 json={"phone": _WA, "slots": [_slot(1, "2028-01-18", ts="23:00", te="01:00")]},
                 headers=_HDR)
    assert r.status_code == 200, r.get_json()
    first, second = sorted(r.get_json()["booking_ids"])
    _q("UPDATE bookings SET date = date - 400 WHERE id = ANY(%s)", [first, second])
    assert _post(api, first, "close", paid_cash=0, paid_kaspi_qr=0).status_code == 200
    api.patch(f"/api/manager/bookings/{second}", json={"status": "cancelled"}, headers=_HDR)
    assert _row(first)["state"] == "confirmed"


# ---------------------------------------------------------------------------
# Migration 077 on prod-like rows
# ---------------------------------------------------------------------------

def test_backfill_does_not_mark_apipay_era_or_unpaid_rows():
    # ApiPay-era admin row, avans never paid, cash raised → first_paid_at.
    a = _seed(paid_avans=10000, payment_method="kaspi_invoice")
    _q("UPDATE bookings SET paid_cash = 7000 WHERE id = %s", a)
    # Link-paid row (payment_method link): not legacy.
    b = _seed(paid_avans=10000, payment_method="link", date="2026-01-02")
    _q("UPDATE bookings SET first_paid_at = NOW() - interval '3 days' WHERE id = %s", b)
    # Released (unpaid) legacy row.
    c = _seed(paid_avans=5000, state="unpaid", date="2026-01-03")
    _q("UPDATE bookings SET first_paid_at = NOW() - interval '3 days' WHERE id = %s", c)
    _run_migration()
    for bid in (a, b, c):
        assert _row(bid)["avans_received_at"] is None, bid
    assert _row(c)["closed_at"] is None                    # unpaid is never closed


@pytest.mark.xfail(strict=True, reason="DEFECT (backfill): in a mixed admin batch the first row of a "
                   "repeating series gets paid_avans = the typed prepayment (it is not charged), and has "
                   "no invoice and payment_method NULL; once cash is entered, clause (b) marks that "
                   "never-billed avans received → invented money on current-era rows.")
def test_backfill_does_not_invent_avans_on_series_rows(api, apipay):
    r = api.post("/api/manager/bookings/batch",
                 json={"phone": _WA, "prepayment": 10000,
                       "slots": [_slot(1, "2028-01-19"),
                                 {**_slot(2, "2028-01-19"), "repeat_mode": "weekly",
                                  "repeat_until": "2028-02-02"}]}, headers=_HDR)
    assert r.status_code == 200, r.get_json()
    series_first = sorted(r.get_json()["booking_ids"])[1]
    assert _row(series_first)["paid_avans"] == 10000
    api.patch(f"/api/manager/bookings/{series_first}", json={"paid_cash": 5000, "status": "confirmed"},
              headers=_HDR)
    _q("UPDATE bookings SET avans_received_at = NULL WHERE id = %s", series_first)
    _run_migration()
    assert _get(api, series_first)["paid_received"] == 5000


def test_backfill_no_red_flood(api, apipay):
    old = [_seed(date=f"2026-02-0{i}") for i in range(1, 6)]
    _run_migration()
    for bid in old:
        assert _get(api, bid)["needs_close"] is False
