"""ТЗ item 5: a file (photo/PDF — maybe a receipt) is never answered; payment is
confirmed only by the ApiPay webhook; an unpaid booking whose file got no
payment within ~3 minutes alerts the admin once.

The database is real (see conftest); WhatsApp and ApiPay are stubbed.
"""

import threading

import pytest

from integrations import client_notify, sweeper
from integrations.repo import booking_repo
from integrations.repo.postgres import _conn
from tests.test_apipay import _bot_hook, _draft, _post_webhook, apipay_on, hook_client  # noqa: F401

_WA = "77001234567"           # the sender id as WhatsApp gives it
_STORED = "87001234567"       # the same client, as the booking stores it


@pytest.fixture
def alerts(monkeypatch):
    sent = []
    monkeypatch.setattr(client_notify, "alert_admin",
                        lambda reason, client, booking, details="", **kw:
                        sent.append({"reason": reason, "client": client,
                                     "booking": booking, **kw}) or "text")
    return sent


def _booking(date, state="awaiting_payment", phone=_STORED, field=1, **cols):
    bid, _ = _draft(date=date, phone=phone, field=field)
    sets = ", ".join(["state = %s"] + [f"{c} = %s" for c in cols])
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(f"UPDATE bookings SET {sets} WHERE id = %s",
                        [state, *cols.values(), bid])
    return bid


def _col(bid, col):
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(f"SELECT {col} FROM bookings WHERE id = %s", (bid,))
            return cur.fetchone()[0]


def _seen_ago(bid, minutes):
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE bookings SET receipt_seen_at = NOW() - make_interval(mins => %s) "
                        " WHERE id = %s", (minutes, bid))


@pytest.mark.parametrize("sender", [_WA, "+" + _WA])
def test_mark_receipt_seen_only_invoiced_bookings(sender):
    paying = _booking("2027-08-01")
    consent = _booking("2027-08-02", state="awaiting_consent")
    paid = _booking("2027-08-03", state="confirmed")
    other = _booking("2027-08-04", phone="87071112233")

    assert booking_repo.mark_receipt_seen(sender) == [paying]
    assert _col(consent, "receipt_seen_at") is None, "no invoice yet in the consent dialog"
    assert booking_repo.has_unpaid_booking(sender)

    assert _col(paid, "receipt_seen_at") is None and _col(other, "receipt_seen_at") is None
    first = _col(paying, "receipt_seen_at")
    assert booking_repo.mark_receipt_seen(sender) == []
    assert _col(paying, "receipt_seen_at") == first, "the first file counts"


def test_receipt_alert_after_three_minutes_once(alerts):
    bid = _booking("2027-08-05")
    _seen_ago(bid, 4)

    sweeper.alert_unpaid_receipts()

    assert len(alerts) == 1
    assert "+7 700 123 45 67" in alerts[0]["client"]
    assert f"#{bid}" in alerts[0]["booking"]
    assert "ApiPay" in alerts[0]["reason"]
    assert _col(bid, "receipt_alerted_at") is not None
    sweeper.alert_unpaid_receipts()
    assert len(alerts) == 1, "never twice for the same booking"


def test_no_receipt_alert_before_three_minutes(alerts):
    bid = _booking("2027-08-06")
    _seen_ago(bid, 1)
    sweeper.alert_unpaid_receipts()
    assert alerts == []


def test_link_booking_alert_wording(alerts):
    bid = _booking("2027-08-07", payment_method="link")
    _seen_ago(bid, 4)
    sweeper.alert_unpaid_receipts()
    assert "оплате ссылкой" in alerts[0]["reason"]


def test_one_alert_per_client(alerts):
    a = _booking("2027-08-08")
    b = _booking("2027-08-09")
    _seen_ago(a, 4)
    _seen_ago(b, 4)
    sweeper.alert_unpaid_receipts()
    assert len(alerts) == 1
    assert f"#{a}" in alerts[0]["booking"] and f"#{b}" in alerts[0]["booking"]


def test_receipt_alert_ignores_stale_and_test_rows(alerts):
    stale = _booking("2027-08-10")
    _seen_ago(stale, 120)
    sandbox = _booking("2027-08-11", is_test=True)
    _seen_ago(sandbox, 4)
    sweeper.alert_unpaid_receipts()
    assert alerts == []


def test_no_receipt_alert_when_apipay_paid(alerts, apipay_on, hook_client, monkeypatch):  # noqa: F811
    from integrations import apipay_service, booking_service
    monkeypatch.setattr(client_notify, "send", lambda *a, **k: True)
    monkeypatch.setattr(client_notify, "send_async", lambda *a, **k: None)

    bid, token = _draft(date="2027-08-12")
    res = booking_service.request_payment(bid, token, on_reserved=_bot_hook())
    invoice = apipay_service.send_invoice(res["data"]["invoice"])
    assert booking_repo.mark_receipt_seen(_WA) == [bid]

    assert _post_webhook(hook_client, invoice["id"], "paid").status_code == 200
    assert _col(bid, "state") == "confirmed"
    _seen_ago(bid, 4)

    sweeper.alert_unpaid_receipts()
    assert alerts == []


def test_receipt_alert_claim_is_exclusive():
    ids = [_booking(f"2027-08-{d}") for d in (13, 14, 15, 16)]
    for bid in ids:
        _seen_ago(bid, 4)
    got = []
    threads = [threading.Thread(target=lambda: got.extend(
        r["id"] for r in booking_repo.claim_receipt_alerts())) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(got) == sorted(ids)


def test_receipt_then_no_payment_alerts_admin(alerts, monkeypatch):
    """End to end: a caption-less PDF from a client with an unpaid invoice →
    nothing sent to the client; after 3 minutes, one admin alert."""
    from handlers import message_handler
    from integrations.providers.payload import (
        IncomingWhatsAppMessage, WhatsAppBusiness, WhatsAppCustomer, WhatsAppMedia)

    bid = _booking("2027-08-17")
    sends = []
    monkeypatch.setattr(message_handler.config, "BOT_CONFIGS",
                        {"pid": {"name": "dopsy_bot", "phone_number_id": "pid"}})
    monkeypatch.setattr(message_handler, "is_bot_paused", lambda phone: False)
    monkeypatch.setattr(message_handler, "mark_as_read", lambda *a: sends.append("read"))
    monkeypatch.setattr(message_handler, "send_text_message", lambda *a: sends.append(a))

    message_handler.handle_incoming_message(IncomingWhatsAppMessage(
        provider="meta", provider_message_id=None, whatsapp_message_id="wa-9",
        message_type="document", text=None,
        customer=WhatsAppCustomer(phone=_WA), business=WhatsAppBusiness(phone_number_id="pid"),
        media=WhatsAppMedia(id="m9", mime_type="application/pdf", filename="чек.pdf")))

    assert sends == []
    _seen_ago(bid, 4)
    sweeper.alert_unpaid_receipts()
    assert len(alerts) == 1 and f"#{bid}" in alerts[0]["booking"]
