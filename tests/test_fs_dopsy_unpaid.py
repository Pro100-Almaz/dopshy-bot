# ruff: noqa: F811  (pytest fixtures imported from test_consent)
"""ТЗ v1.1 item 2 (FS Dopsy internal bookings, 0 ₸) and item 4 (an unpaid
avans releases the slot after 15 minutes; no payment row before a payment).

No real WhatsApp/ApiPay: the `apipay` and `outbox` fixtures of test_consent
stub both, conftest blocks every other HTTP call.
"""
from decimal import Decimal
from pathlib import Path

import psycopg2.extras
import pytest

import config
from handlers.whatsapp_client import send_template_message as _real_send_template
from handlers.whatsapp_client import send_text_message as _real_send_text
from integrations import apipay_service, client_notify, sweeper
from integrations.repo import booking_repo
from integrations.repo.postgres import _conn
from tests.test_consent import (  # noqa: F401 — fixtures
    _HDR, _WA, _confirm, _row, _say, _slot, api, apipay, outbox,
)

_FS = "70000000000"


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    """Sheets off; client messages and admin alerts collected, not sent."""
    from integrations.sheets import booking_sheets
    monkeypatch.setattr(booking_sheets, "refresh_all_bookings", lambda *a, **k: None)
    monkeypatch.setattr(booking_sheets, "refresh_week_sheet", lambda *a, **k: None)
    monkeypatch.setattr(config, "FS_DOPSY_PHONE", _FS)
    monkeypatch.setattr(config, "PAYMENT_TTL_SECONDS", 900)


@pytest.fixture
def sent(monkeypatch):
    calls = {"client": [], "admin": []}
    monkeypatch.setattr(client_notify, "send",
                        lambda to, key, *a, **k: calls["client"].append((to, key, k)))
    monkeypatch.setattr(client_notify, "alert_admin",
                        lambda *a, **k: calls["admin"].append((a, k)) or "text")
    return calls


def _q(sql, *params):
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(sql, params)
            return [dict(r) for r in cur.fetchall()] if cur.description else []


def _hold_secs(bid):
    (r,) = _q("SELECT EXTRACT(EPOCH FROM reserved_until - NOW()) AS s FROM bookings WHERE id = %s", bid)
    return float(r["s"])


def _age(bid, secs_from_now):
    _q("UPDATE bookings SET reserved_until = NOW() + make_interval(secs => %s) WHERE id = %s",
       secs_from_now, bid)


def _history(bid):
    return [r["description"] for r in
            _q("SELECT description FROM booking_history WHERE booking_id = %s ORDER BY id", bid)]


def _invoice_id(bid):
    (r,) = _q("SELECT invoice_id FROM apipay_invoices WHERE %s = ANY(booking_ids)", bid)
    return r["invoice_id"]


def _chat_invoice(monkeypatch, date):
    """A bot-chat booking with its ApiPay avans invoice out."""
    bid, _ = _confirm(monkeypatch, date)
    _say("✅ Согласен")
    _say("✅ Да")
    return bid


def _admin_batch(api, date, **extra):
    r = api.post("/api/manager/bookings/batch",
                 json={"phone": _WA, "customer": "Иван", "slots": [_slot(1, date)], **extra},
                 headers=_HDR)
    assert r.status_code == 200, r.get_json()
    return r.get_json()["booking_ids"][0]


def _pay(bid):
    """ApiPay reports the invoice paid, exactly as the webhook would."""
    res = apipay_service.apply_webhook_status(_invoice_id(bid), "paid")
    apipay_service.after_transition(res["invoice"], res["changed"], res["released"],
                                    res["paid"], res["status"])
    return res


# ---------------------------------------------------------------------------
# Item 4 — TTL knobs
# ---------------------------------------------------------------------------

@pytest.mark.no_db
def test_env_example_ships_the_15_minute_bot_hold():
    text = (Path(__file__).parent.parent / ".env.example").read_text()
    assert "PAYMENT_TTL_SECONDS=900" in text.splitlines()
    # Owner answer 3: one 15-minute hold everywhere; the admin knob is gone.
    assert not any(line.startswith("ADMIN_PAYMENT_TTL_SECONDS") for line in text.splitlines())


def test_bot_chat_invoice_holds_15_minutes(apipay, monkeypatch):
    bid = _chat_invoice(monkeypatch, "2027-11-01")
    row = _row(bid)
    assert row["state"] == "awaiting_payment" and row["payment_method"] == "kaspi_invoice"
    assert 870 < _hold_secs(bid) <= 900


def test_admin_batch_holds_15_minutes_and_says_so(api, apipay, outbox):
    bid = _admin_batch(api, "2027-11-02")
    assert 870 < _hold_secs(bid) <= 900
    assert "через 15 мин" in outbox[-1][2]


def test_client_reserved_until_is_ignored(api, apipay, outbox):
    """The server owns the hold: the panel and landing still send 60."""
    bid = _admin_batch(api, "2027-11-03", reserved_until=60)
    assert 870 < _hold_secs(bid) <= 900
    assert "через 15 мин" in outbox[-1][2]


def test_billed_24h_hold_gets_the_admin_hold(api, apipay, outbox):
    r = api.post("/api/manager/bookings/batch",
                 json={"hold_without_payment": True, "phone": _WA, "slots": [_slot(1, "2027-11-04")]},
                 headers=_HDR)
    bid = r.get_json()["booking_ids"][0]
    assert api.post(f"/api/manager/bookings/{bid}/request-payment", json={}, headers=_HDR).status_code == 200
    assert 870 < _hold_secs(bid) <= 900
    assert "через 15 мин" in outbox[-1][2]


def test_link_payment_keeps_its_own_hold(api, apipay):
    apipay["no_kaspi"].add(_WA)
    r = api.post("/api/manager/bookings/batch",
                 json={"phone": _WA, "consent": {"accepted": True}, "slots": [_slot(1, "2027-11-05")]},
                 headers=_HDR)
    assert r.get_json()["payment"]["method"] == "link"
    assert 870 < _hold_secs(r.get_json()["booking_ids"][0]) <= 900


# ---------------------------------------------------------------------------
# Item 4 — the sweep
# ---------------------------------------------------------------------------

def test_unpaid_avans_is_released_after_the_hold_with_audit(apipay, monkeypatch, sent):
    cancelled = []
    from integrations import apipay_client
    monkeypatch.setattr(apipay_client, "cancel_invoice", cancelled.append)
    bid = _chat_invoice(monkeypatch, "2027-11-06")

    _age(bid, 60)                       # minute 14: still held
    sweeper.sweep_expired_bookings()
    assert _row(bid)["state"] == "awaiting_payment" and not sent["client"]

    _age(bid, -1)
    sweeper.sweep_expired_bookings()

    assert _row(bid)["state"] == "unpaid"
    assert cancelled == [_invoice_id(bid)]
    ev = _q("SELECT note FROM booking_events WHERE booking_id = %s AND event = 'unpaid'", bid)
    assert [e["note"] for e in ev] == ["ttl_expired"]
    hist = " | ".join(_history(bid))
    assert "НЕ ОПЛАЧЕНО" in hist
    assert [k for _, k, _ in sent["client"]] == ["ttl_unpaid"]
    assert not any(b["id"] == bid for b in booking_repo.get_booked_slots("2027-11-06", "2027-11-06"))

    sweeper.sweep_expired_bookings()
    assert len(sent["client"]) == 1, "a second pass sends nothing"


def test_booking_paid_between_select_and_release_stays_confirmed(api, apipay, monkeypatch, sent):
    bid = _admin_batch(api, "2027-11-07")
    _age(bid, -1)
    stale = booking_repo.get_expired_bookings(config.BOOKING_SESSION_TTL)
    assert [b["id"] for b in stale] == [bid]
    _pay(bid)                                   # the webhook wins the race
    sent["client"].clear()
    monkeypatch.setattr(booking_repo, "get_expired_bookings", lambda _ttl: stale)

    sweeper.sweep_expired_bookings()

    assert _row(bid)["state"] == "confirmed"
    assert sent["client"] == [], "no «бронь снята» for a paid booking"


def test_contract_booking_is_never_swept():
    from integrations import booking_service
    res = booking_service.create_contract(
        "ТОО Ромашка", "2027-11-08", "2027-11-08", 10000, phone="77001112233",
        status="awaiting_payment", slots=[_slot(1, "2027-11-08")])
    assert res["ok"], res
    _q("UPDATE bookings SET reserved_until = NOW() - interval '1 minute'")
    assert booking_repo.get_expired_bookings(config.BOOKING_SESSION_TTL) == []


def test_fs_dopsy_row_is_never_swept(api):
    bid = api.post("/api/manager/bookings/batch",
                   json={"fs_dopsy": True, "slots": [_slot(1, "2027-11-09")]},
                   headers=_HDR).get_json()["booking_ids"][0]
    _q("UPDATE bookings SET state = 'awaiting_payment', "
       "reserved_until = NOW() - interval '1 minute' WHERE id = %s", bid)
    assert booking_repo.get_expired_bookings(config.BOOKING_SESSION_TTL) == []


@pytest.mark.no_db
@pytest.mark.parametrize("res,expected", [
    ({"ok": True, "data": {"cancelled": True}}, True),
    ({"ok": True, "data": {"cancelled": False}}, False),
    (None, False),
])
def test_cancel_expired_row_reports_whether_it_cancelled(monkeypatch, res, expected):
    seen = {}
    monkeypatch.setattr(sweeper.postgres, "cancel_booking_trial",
                        lambda *a, **k: seen.update(k) or res)
    monkeypatch.setattr(sweeper, "clear_history", lambda _k: None)
    assert sweeper.cancel_expired_row({"id": 1, "phone": "77001112233",
                                       "state": "awaiting_payment"}) is expected
    assert seen["only_expired"] is True


# ---------------------------------------------------------------------------
# Item 4 — a payment after the release
# ---------------------------------------------------------------------------

def _released(api, sent, date):
    bid = _admin_batch(api, date)
    _age(bid, -1)
    sweeper.sweep_expired_bookings()
    assert _row(bid)["state"] == "unpaid"
    sent["client"].clear()
    return bid


def test_late_payment_on_a_free_slot_reinstates_the_booking(api, apipay, sent):
    bid = _released(api, sent, "2027-11-10")

    res = _pay(bid)

    assert res["changed"] == [bid]
    assert _row(bid)["state"] == "confirmed"
    assert _q("SELECT 1 FROM payments WHERE booking_id = %s", bid)
    assert any("бронь восстановлена" in h for h in _history(bid))
    assert [k for _, k, _ in sent["client"]] == ["apipay_paid"]
    assert sent["admin"] == []


def test_late_payment_on_a_rebooked_slot_alerts_the_admin(api, apipay, sent):
    bid = _released(api, sent, "2027-11-11")
    other = _admin_batch(api, "2027-11-11", phone="77012223344")
    sent["client"].clear()

    res = _pay(bid)

    assert res["changed"] == []
    assert _row(bid)["state"] == "unpaid" and _row(other)["state"] == "awaiting_payment"
    (inv,) = _q("SELECT error_code FROM apipay_invoices WHERE %s = ANY(booking_ids)", bid)
    assert inv["error_code"] == "paid_after_cancellation"
    assert len(sent["admin"]) == 1 and "ApiPay" in sent["admin"][0][1]["action"]
    assert sent["client"] == []


def test_late_payment_on_a_cancelled_booking_is_not_reinstated(api, apipay, sent):
    bid = _admin_batch(api, "2027-11-12")
    assert api.delete(f"/api/manager/bookings/{bid}", headers=_HDR).status_code == 200
    _q("UPDATE apipay_invoices SET status = 'processing'")   # the cancel at ApiPay lost the race

    res = _pay(bid)

    assert res["changed"] == [] and _row(bid)["state"] == "cancelled"
    assert len(sent["admin"]) == 1


# ---------------------------------------------------------------------------
# Item 4 — "a payment exists"
# ---------------------------------------------------------------------------

@pytest.mark.no_db
@pytest.mark.parametrize("booking,payments,expected", [
    ({"state": "awaiting_payment", "paid_avans": 5000, "avans_received_at": None}, [], 0),
    ({"state": "confirmed", "paid_avans": 5000, "avans_received_at": "x"}, [5000], 5000),
    ({"state": "confirmed", "paid_avans": 0, "paid_cash": 3000, "avans_received_at": None}, [], 3000),
    ({"state": "unpaid", "paid_avans": 10000, "avans_received_at": None}, [], 0),
    # the overcount: expected 10000 never marked, 7000 cash → 7000, not 17000
    ({"state": "confirmed", "paid_avans": 10000, "paid_cash": 7000, "first_paid_at": "x",
      "avans_received_at": None}, [], 7000),
])
def test_paid_received_counts_only_money_that_arrived(booking, payments, expected):
    from blueprints.manager_api import _combine_bookings_payments
    rows = _combine_bookings_payments([{"id": 1, **booking}],
                                      [{"booking_id": 1, "amount": a} for a in payments])
    assert rows[0]["paid_received"] == Decimal(expected)


# ---------------------------------------------------------------------------
# Item 2 — FS Dopsy
# ---------------------------------------------------------------------------

def _fs(api, *slots, **extra):
    return api.post("/api/manager/bookings/batch",
                    json={"fs_dopsy": True, "slots": list(slots), **extra}, headers=_HDR)


def test_fs_dopsy_booking_is_free_confirmed_and_silent(api, apipay, outbox):
    r = _fs(api, _slot(1, "2027-12-01", discount_id=1),
            customer="Иван", phone="77001234567", customer_id=99, price_total=50000,
            prepayment=10000, kaspi_phone="77071112233", notes="тренировка U-12")

    assert r.status_code == 200, r.get_json()
    data = r.get_json()
    assert data["payment"] is None and data["fs_dopsy"] is True
    row = _row(data["booking_ids"][0])
    assert row["state"] == "confirmed" and row["is_fs_dopsy"] is True
    assert row["price_total"] == 0 and row["paid_avans"] == 0
    assert row["customer_name"] == "FS Dopsy" and row["phone"] == _FS
    assert row["notes"] == "тренировка U-12"
    (cust,) = _q("SELECT name FROM customers WHERE id = %s", row["customer_id"])
    assert cust["name"] == "FS Dopsy"
    assert _q("SELECT 1 FROM apipay_invoices") == [] and _q("SELECT 1 FROM consent_requests") == []
    assert apipay["checked"] == [] and apipay["created"] == []
    assert outbox == []
    assert any("FS Dopsy" in h for h in _history(row["id"]))


def test_fs_dopsy_slot_is_busy_everywhere(api, apipay):
    bid = _fs(api, _slot(1, "2027-12-02")).get_json()["booking_ids"][0]
    assert any(b["id"] == bid for b in booking_repo.get_booked_slots("2027-12-02", "2027-12-02"))
    r = api.post("/api/manager/bookings/batch",
                 json={"phone": _WA, "slots": [_slot(1, "2027-12-02")]}, headers=_HDR)
    assert r.status_code == 409
    rows = {b["id"]: b for b in api.get("/api/manager/bookings/all", headers=_HDR).get_json()["data"]}
    assert rows[bid]["is_fs_dopsy"] is True and rows[bid]["paid_received"] == 0


def test_fs_dopsy_weekly_repeat_flags_every_row(api):
    r = _fs(api, _slot(1, "2027-12-06", repeat_mode="weekly", repeat_until="2027-12-20"))
    ids = r.get_json()["booking_ids"]
    assert len(ids) == 3
    for bid in ids:
        row = _row(bid)
        assert row["is_fs_dopsy"] and row["state"] == "confirmed" and row["price_total"] == 0


def test_fs_dopsy_price_stays_zero_and_flag_is_not_patchable(api):
    from integrations import booking_service
    bid = _fs(api, _slot(1, "2027-12-03")).get_json()["booking_ids"][0]
    booking_service.manager_update_booking(bid, time_end="11:30")
    booking_service.manager_update_booking(bid, price_total=30000, is_fs_dopsy=False)
    row = _row(bid)
    assert row["price_total"] == 0 and row["is_fs_dopsy"] is True


def test_cancelling_fs_dopsy_sends_no_whatsapp(api, monkeypatch):
    from handlers import whatsapp_client
    monkeypatch.setattr(whatsapp_client, "send_text_message", _real_send_text)
    monkeypatch.setattr(whatsapp_client, "send_template_message", _real_send_template)
    posts = []
    import requests
    monkeypatch.setattr(requests, "post", lambda *a, **k: posts.append(a))
    bid = _fs(api, _slot(1, "2027-12-04")).get_json()["booking_ids"][0]
    assert api.delete(f"/api/manager/bookings/{bid}", headers=_HDR).status_code == 200
    assert posts == []


@pytest.mark.no_db
@pytest.mark.parametrize("to", ["70000000000", "+70000000000", "+7 000 000 00 00", "80000000000"])
def test_whatsapp_never_messages_the_fs_dopsy_number(monkeypatch, to):
    monkeypatch.setattr(config, "FS_DOPSY_PHONE", _FS)
    monkeypatch.setattr(config, "BOT_ONLY_NUMBERS", frozenset())
    assert _real_send_text(None, to, "x") == {"messages": [{"id": "refused-fs-dopsy"}]}
    assert _real_send_template(None, to, "t", "ru", []) == {"messages": [{"id": "refused-fs-dopsy"}]}


@pytest.mark.parametrize("extra", [
    {"fs_dopsy": "yes"},
    {"fs_dopsy": True, "hold_without_payment": True},
    {"fs_dopsy": True, "consent": {"accepted": True}},
    {"fs_dopsy": True, "channel": "site"},
])
def test_fs_dopsy_validation(api, extra):
    r = api.post("/api/manager/bookings/batch",
                 json={"phone": _WA, "slots": [_slot(1, "2027-12-05")], **extra}, headers=_HDR)
    assert r.status_code == 400, r.get_json()
    assert _q("SELECT 1 FROM bookings") == []


def test_single_booking_endpoint_refuses_fs_dopsy(api):
    r = api.post("/api/manager/bookings",
                 json={"fs_dopsy": True, **_slot(1, "2027-12-05")}, headers=_HDR)
    assert r.status_code == 400


def test_fs_dopsy_customer_is_not_listed_as_a_client(api, apipay):
    _fs(api, _slot(1, "2027-12-07"))
    other = api.post("/api/manager/bookings/batch",
                                 json={"phone": "77001112233", "customer": "Асет",
                                       "slots": [_slot(2, "2027-12-07")]}, headers=_HDR)
    assert other.status_code == 200
    names = [c["name"] for c in api.get("/api/manager/customers", headers=_HDR).get_json()["data"]]
    assert "FS Dopsy" not in names and "Асет" in names
