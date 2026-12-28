# ruff: noqa: F811  (pytest fixtures imported from test_consent / test_fs_dopsy_unpaid)
"""Tester round 1 — ТЗ v1.1 items 2 (FS Dopsy) and 4 (unpaid avans), end to end
through real code. Senders and ApiPay are the stubs of test_consent; conftest
blocks every other HTTP call, and a few tests also patch `requests` to record.
"""
import pytest

import config
from integrations import sweeper
from integrations.repo import booking_repo
from tests.test_consent import _HDR, _WA, _row, _slot, api, apipay, outbox  # noqa: F401
from tests.test_fs_dopsy_unpaid import (  # noqa: F401 — fixtures + helpers
    _FS, _admin_batch, _age, _chat_invoice, _fs, _history, _pay, _q, _quiet, sent,
)


def _listed(api, bid):
    rows = {b["id"]: b for b in api.get("/api/manager/bookings/all", headers=_HDR).get_json()["data"]}
    return rows[bid]


def _held(bid, date):
    return any(b["id"] == bid for b in booking_repo.get_booked_slots(date, date))


# ---------------------------------------------------------------------------
# Item 4
# ---------------------------------------------------------------------------

def test_bot_chat_unpaid_at_minute_14_is_held_and_not_a_payment(api, apipay, monkeypatch, sent):
    bid = _chat_invoice(monkeypatch, "2027-10-11")
    _age(bid, 60)
    sweeper.sweep_expired_bookings()
    assert _row(bid)["state"] == "awaiting_payment"
    assert _held(bid, "2027-10-11")
    row = _listed(api, bid)
    assert row["state"] == "awaiting_payment"
    assert float(row["paid_received"]) == 0, "no payment exists yet"
    assert not sent["client"]


def test_bot_chat_paid_at_minute_14_stays_confirmed_past_deadline(api, apipay, monkeypatch, sent):
    bid = _chat_invoice(monkeypatch, "2027-10-12")
    _age(bid, 60)
    _pay(bid)
    assert _row(bid)["state"] == "confirmed"
    _age(bid, -600)
    sweeper.sweep_expired_bookings()
    assert _row(bid)["state"] == "confirmed"
    assert "ttl_unpaid" not in [k for _, k, _ in sent["client"]]
    assert float(_listed(api, bid)["paid_received"]) == config.APIPAY_AVANS_PER_BOOKING


def test_bot_chat_released_after_15_then_late_webhook_reinstates_once(api, apipay, monkeypatch, sent):
    bid = _chat_invoice(monkeypatch, "2027-10-13")
    _age(bid, -1)
    sweeper.sweep_expired_bookings()
    assert _row(bid)["state"] == "unpaid" and not _held(bid, "2027-10-13")
    assert any("НЕ ОПЛАЧЕНО" in h for h in _history(bid))
    sent["client"].clear()

    _pay(bid)
    assert _row(bid)["state"] == "confirmed" and _held(bid, "2027-10-13")
    assert [k for _, k, _ in sent["client"]] == ["apipay_paid"]

    # ApiPay redelivers the same webhook: no second payment, no alert.
    from integrations import apipay_service
    from tests.test_fs_dopsy_unpaid import _invoice_id
    assert apipay_service.apply_webhook_status(_invoice_id(bid), "paid") is None
    assert len(_q("SELECT 1 FROM payments WHERE booking_id = %s", bid)) == 1
    assert sent["admin"] == []
    assert float(_listed(api, bid)["paid_received"]) == config.APIPAY_AVANS_PER_BOOKING


def test_midnight_crossing_hold_released_and_reinstated_as_a_pair(api, apipay, sent):
    r = api.post("/api/manager/bookings/batch",
                 json={"phone": _WA, "customer": "Иван",
                       "slots": [_slot(1, "2027-10-14", ts="23:00", te="01:00")]}, headers=_HDR)
    assert r.status_code == 200, r.get_json()
    first, second = r.get_json()["booking_ids"]
    _age(first, -1)
    sweeper.sweep_expired_bookings()
    assert _row(first)["state"] == "unpaid" and _row(second)["state"] == "unpaid"
    assert not _held(second, "2027-10-15"), "second half must not hold the slot forever"

    _pay(first)
    assert _row(first)["state"] == "confirmed" and _row(second)["state"] == "confirmed"


def test_link_booking_is_released_after_15_min(api, apipay, sent):
    apipay["no_kaspi"].add(_WA)
    r = api.post("/api/manager/bookings/batch",
                 json={"phone": _WA, "consent": {"accepted": True}, "slots": [_slot(1, "2027-10-16")]},
                 headers=_HDR)
    bid = r.get_json()["booking_ids"][0]
    # Owner answer 3: a link payment gets the same 15 minutes.
    _age(bid, 60)
    sweeper.sweep_expired_bookings()
    assert _row(bid)["state"] == "awaiting_payment" and _held(bid, "2027-10-16")
    _age(bid, -1)
    sweeper.sweep_expired_bookings()
    assert _row(bid)["state"] in ("cancelled", "unpaid") and not _held(bid, "2027-10-16")


def test_admin_24h_hold_untouched_by_15_min_rule(api, apipay, sent):
    r = api.post("/api/manager/bookings/batch",
                 json={"hold_without_payment": True, "phone": _WA, "slots": [_slot(1, "2027-10-17")]},
                 headers=_HDR)
    bid = r.get_json()["booking_ids"][0]
    _age(bid, 24 * 3600 - 20 * 60)          # 20 minutes in
    sweeper.sweep_expired_bookings()
    assert _row(bid)["state"] == "awaiting_payment"
    assert float(_listed(api, bid)["paid_received"]) == 0


def test_contract_booking_survives_the_full_sweep(sent):
    from integrations import booking_service
    res = booking_service.create_contract(
        "ТОО Ромашка", "2027-10-18", "2027-10-18", 10000, phone="77001112233",
        status="awaiting_payment", slots=[_slot(1, "2027-10-18")])
    assert res["ok"], res
    _q("UPDATE bookings SET reserved_until = NOW() - interval '1 hour'")
    sweeper.sweep_expired_bookings()
    states = {r["state"] for r in _q("SELECT state FROM bookings")}
    assert states == {"awaiting_payment"}
    assert not sent["client"]


def test_admin_batch_with_avans_is_not_a_payment_until_paid(api, apipay, outbox):
    bid = _admin_batch(api, "2027-10-19")
    assert float(_row(bid)["paid_avans"]) > 0, "paid_avans holds the EXPECTED avans"
    assert float(_listed(api, bid)["paid_received"]) == 0
    _pay(bid)
    assert float(_listed(api, bid)["paid_received"]) == config.APIPAY_AVANS_PER_BOOKING


# ---------------------------------------------------------------------------
# Item 2
# ---------------------------------------------------------------------------

def test_fs_dopsy_midnight_crossing_flags_both_halves(api, apipay, outbox):
    r = _fs(api, _slot(1, "2027-10-20", ts="22:00", te="02:00"))
    assert r.status_code == 200, r.get_json()
    ids = r.get_json()["booking_ids"]
    assert len(ids) == 2
    for bid in ids:
        row = _row(bid)
        assert row["is_fs_dopsy"] and row["state"] == "confirmed"
        assert row["price_total"] == 0 and row["phone"] == _FS
    assert outbox == [] and apipay["created"] == []


def test_fs_dopsy_ignores_per_slot_junk(api, apipay, outbox):
    r = _fs(api, _slot(1, "2027-10-21", price_total=40000, prepayment=5000,
                       phone="77005556677", customer="Чужой"))
    assert r.status_code == 200, r.get_json()
    row = _row(r.get_json()["booking_ids"][0])
    assert row["price_total"] == 0 and row["paid_avans"] == 0
    assert row["phone"] == _FS and row["customer_name"] == "FS Dopsy"


def test_fs_dopsy_create_and_sweeps_make_zero_network_calls(api, monkeypatch):
    """Real senders, ApiPay ON with NO stubs: any HTTP attempt is recorded."""
    import httpx
    import requests
    calls = []
    for name in ("get", "post", "put", "patch", "delete", "request"):
        monkeypatch.setattr(requests, name, lambda *a, _n=name, **k: calls.append((_n, a)))
    monkeypatch.setattr(requests.Session, "request", lambda *a, **k: calls.append(("session", a)))
    monkeypatch.setattr(httpx.Client, "send", lambda *a, **k: calls.append(("httpx", a)))
    monkeypatch.setattr(config, "APIPAY_ENABLED", True)
    monkeypatch.setattr(config, "BOT_ONLY_NUMBERS", frozenset())

    bid = _fs(api, _slot(1, "2027-10-22")).get_json()["booking_ids"][0]
    _q("UPDATE bookings SET reserved_until = NOW() - interval '1 day' WHERE id = %s", bid)
    sweeper.sweep_expired_bookings()
    assert _row(bid)["state"] == "confirmed"
    assert calls == []


def test_fs_dopsy_slot_busy_for_bot_and_site_states(api):
    bid = _fs(api, _slot(1, "2027-10-23", ts="18:00", te="19:00")).get_json()["booking_ids"][0]
    assert _held(bid, "2027-10-23")
    # Site availability (backend _SLOT_BLOCKING_STATES) keys on state.
    assert _row(bid)["state"] in ("awaiting_consent", "awaiting_payment", "confirmed")
    # The bot chat cannot hold the same hour either (EXCLUDE constraint).
    from tests.test_consent import _draft
    with pytest.raises(Exception):
        _draft("2027-10-23", ts="18:00", te="19:00", field=1)
        _q("UPDATE bookings SET state = 'awaiting_payment' WHERE state = 'draft'")


def test_normal_admin_booking_unchanged(api, apipay, outbox):
    bid = _admin_batch(api, "2027-10-24", fs_dopsy=False)
    row = _row(bid)
    assert row["is_fs_dopsy"] is False and row["state"] == "awaiting_payment"
    assert row["price_total"] > 0 and row["phone"] != _FS
    assert apipay["created"], "a normal booking still raises its avans invoice"


def test_fs_dopsy_row_refuses_manual_payment(api):
    bid = _fs(api, _slot(1, "2027-10-25")).get_json()["booking_ids"][0]
    api.patch(f"/api/manager/bookings/{bid}", json={"paid_cash": 5000}, headers=_HDR)
    assert float(_listed(api, bid)["paid_received"]) == 0


def test_fs_dopsy_state_cannot_be_patched_to_awaiting_payment(api):
    bid = _fs(api, _slot(1, "2027-10-26")).get_json()["booking_ids"][0]
    api.patch(f"/api/manager/bookings/{bid}", json={"status": "awaiting_payment"}, headers=_HDR)
    assert _row(bid)["state"] == "confirmed"


def test_fs_dopsy_edit_form_save_keeps_money_and_customer(api):
    """The edit modal resends every field: notes/time apply, money/customer are dropped."""
    bid = _fs(api, _slot(1, "2027-10-26", ts="10:00", te="11:00")).get_json()["booking_ids"][0]
    r = api.patch(f"/api/manager/bookings/{bid}", headers=_HDR, json={
        "customer_name": "Иван", "phone": _WA, "status": "confirmed", "notes": "турнир",
        "time_end": "12:00", "price_total": 30000, "paid_cash": 0, "paid_kaspi_qr": 0,
        "paid_avans": 7000, "discount_id": None})
    assert r.status_code == 200, r.get_json()
    row = _row(bid)
    assert row["notes"] == "турнир" and str(row["time_end"])[:5] == "12:00"
    assert row["phone"] == _FS and row["customer_name"] == config.FS_DOPSY_NAME
    assert row["price_total"] == 0 and row["paid_avans"] == 0 and row["state"] == "confirmed"


def test_fs_dopsy_patch_to_unpaid_is_400_and_cancel_works(api, monkeypatch):
    import requests
    monkeypatch.setattr(requests, "post", lambda *a, **k: pytest.fail("no WhatsApp for FS Dopsy"))
    bid = _fs(api, _slot(1, "2027-10-26", ts="14:00", te="15:00")).get_json()["booking_ids"][0]
    r = api.patch(f"/api/manager/bookings/{bid}", json={"status": "unpaid"}, headers=_HDR)
    assert r.status_code == 400 and r.get_json()["code"] == "FS_DOPSY_LOCKED"
    r = api.patch(f"/api/manager/bookings/{bid}", json={"status": "cancelled"}, headers=_HDR)
    assert r.status_code == 200, r.get_json()
    assert _row(bid)["state"] in ("cancelled", "unpaid") and not _held(bid, "2027-10-16")


def test_fs_dopsy_request_payment_refused_before_any_apipay_call(api, apipay, monkeypatch):
    from integrations import apipay_service
    monkeypatch.setattr(config, "APIPAY_ENABLED", True)
    monkeypatch.setattr(apipay_service, "ensure_kaspi_client",
                        lambda *a, **k: pytest.fail("no ApiPay call for FS Dopsy"))
    bid = _fs(api, _slot(1, "2027-10-26", ts="16:00", te="17:00")).get_json()["booking_ids"][0]
    r = api.post(f"/api/manager/bookings/{bid}/request-payment", json={}, headers=_HDR)
    assert r.status_code == 409 and r.get_json()["code"] == "NOT_A_HOLD"


def test_payment_on_an_already_confirmed_booking_alerts_double_payment(api, apipay, outbox, sent):
    r = api.post("/api/manager/bookings/batch",
                 json={"phone": _WA, "customer": "Иван", "slots": [_slot(2, "2027-10-26")]}, headers=_HDR)
    bid = r.get_json()["booking_ids"][0]
    assert api.patch(f"/api/manager/bookings/{bid}", json={"status": "confirmed", "paid_cash": 10000},
                     headers=_HDR).status_code == 200
    # Manager confirm cancels the invoice; the client pays it anyway (race).
    _q("UPDATE apipay_invoices SET status = 'pending' WHERE %s = ANY(booking_ids)", bid)
    _pay(bid)
    assert [a[0] for a, _ in sent["admin"]] == ["повторная оплата уже подтверждённой брони"]


# ---------------------------------------------------------------------------
# Arena report (bot document_service) — a "payment sum" the panel exports
# ---------------------------------------------------------------------------

def _report(date):
    from integrations import document_service
    return document_service.build_arena_extract_data(
        {"bot_type": "arena", "start_date": date, "end_date": date})["summary"]


def test_report_excludes_unpaid_hold_and_fs_dopsy_money(api, apipay, outbox):
    _admin_batch(api, "2027-10-27")                       # avans awaited, not paid
    _fs(api, _slot(2, "2027-10-27"))
    assert float(_report("2027-10-27")["total_paid_amount"]) == 0


def test_report_counts_an_apipay_avans_once(api, apipay, outbox):
    bid = _admin_batch(api, "2027-10-28")
    _pay(bid)
    assert float(_report("2027-10-28")["total_paid_amount"]) == config.APIPAY_AVANS_PER_BOOKING


def test_report_does_not_count_an_unpaid_confirmed_booking(api, apipay, outbox):
    bid = _admin_batch(api, "2027-10-29")
    r = api.patch(f"/api/manager/bookings/{bid}", json={"status": "confirmed"}, headers=_HDR)
    assert r.status_code == 200, r.get_json()
    assert _row(bid)["state"] == "confirmed"
    assert float(_report("2027-10-29")["total_paid_amount"]) == 0


def test_real_concurrent_payment_and_sweep_keep_the_booking(api, apipay, sent):
    """Webhook transaction holds the row (paid, not yet committed) while the
    sweeper tries to release it on another connection: the sweeper must wait,
    then leave the paid booking alone and message nobody."""
    import threading

    import psycopg2.extras

    from integrations import apipay_service
    from integrations.repo.postgres import _conn
    bid = _admin_batch(api, "2027-10-30")
    _age(bid, -1)
    (inv,) = _q("SELECT * FROM apipay_invoices WHERE %s = ANY(booking_ids)", bid)
    out = {}
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            assert apipay_service.apply_paid(cur, inv) == [bid]
            t = threading.Thread(target=lambda: out.update(
                r=sweeper.cancel_expired_row({"id": bid, "phone": _WA, "state": "awaiting_payment"})))
            t.start()
            t.join(1.0)
            assert t.is_alive(), "sweeper must block on the row lock"
    t.join(5.0)
    assert out["r"] is False
    assert _row(bid)["state"] == "confirmed"
