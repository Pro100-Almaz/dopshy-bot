"""Tester round 4 — trying to break ТЗ items 5 and 6 through the real handler.

Reuses round 1's harness: every sender is stubbed and `no_sockets` fails the
test on any non-local connection attempt. xfail(strict) = a defect found in
round 4; it turns into an XPASS failure once fixed (then drop the marker).
"""

import threading

import pytest

from handlers import message_handler
from integrations import consent_flow, sweeper
from integrations.providers.payload import WhatsAppMedia
from integrations.repo.postgres import _conn
from tests.test_consent import _WA, _confirm, _customer_kaspi, _row, apipay, outbox  # noqa: F401 — fixtures
from tests.test_receipt_alert import _booking, _col, _seen_ago, alerts  # noqa: F401
from tests.test_tester_kaspi_receipts import (  # noqa: F401 — fixtures
    _SENDER, _client_texts, _msg, _say, _tap, bot, no_sockets)


def _set_state(bid, state):
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE bookings SET state = %s WHERE id = %s", (state, bid))


def _file(msg_type="document", caption=None):
    mime = "application/pdf" if msg_type == "document" else "image/jpeg"
    message_handler.handle_incoming_message(
        _msg(msg_type, text=caption, media=WhatsAppMedia(id=f"m-{msg_type}-{caption}", mime_type=mime)))


# ---------------------------------------------------------------------------
# Item 6
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("typed", ["7015554433", "+7(701)5554433", "8 701 555 4433"])
def test_other_number_more_formats_bills_it_and_keeps_whatsapp(bot, apipay, monkeypatch, typed):  # noqa: F811
    bid, _ = _confirm(monkeypatch, "2028-01-02")
    _tap("✅ Согласен")
    _say(typed)
    assert apipay["created"] == [{"phone": "87015554433", "amount": 10000}]
    row = _row(bid)
    assert row["kaspi_phone"] == "87015554433" and row["phone"] != "87015554433"
    assert _customer_kaspi(row["phone"]) == "87015554433"


def test_retry_step_yes_word_does_not_spend_the_retry(bot, apipay, monkeypatch):  # noqa: F811
    """After 'Kaspi не найден' a stray «да» is re-asked, not counted as the 2nd reject."""
    apipay["no_kaspi"].add(_WA)
    bid, _ = _confirm(monkeypatch, "2028-01-03")
    _tap("✅ Согласен")
    _say("да")
    _say("да")
    assert consent_flow.get_active_request(_SENDER)["step"] == "new_number"
    assert _row(bid)["payment_method"] != "link"


@pytest.mark.parametrize("text", ["Да, только не на этот", "Иә, бірақ бұл нөмір емес"])
def test_yes_but_not_this_number_is_not_billed(bot, apipay, monkeypatch, text):  # noqa: F811
    _confirm(monkeypatch, "2028-01-04", lang="kk" if "Иә" in text else "ru")
    _tap("✅ Келісемін" if "Иә" in text else "✅ Согласен")
    _say(text)
    assert apipay["created"] == [], "the client refused this number"


def test_concurrent_double_yes_one_invoice(bot, apipay, monkeypatch):  # noqa: F811
    """«✅ Да» delivered twice at once (button messages run in parallel threads)."""
    bid, _ = _confirm(monkeypatch, "2028-01-05")
    _tap("✅ Согласен")
    ts = [threading.Thread(target=_tap, args=("✅ Да",)) for _ in range(2)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(apipay["created"]) == 1
    assert _row(bid)["state"] == "awaiting_payment"
    assert not any("не активна" in t for t in _client_texts(bot["out"])), _client_texts(bot["out"])


# ---------------------------------------------------------------------------
# Item 5
# ---------------------------------------------------------------------------

def test_second_file_after_invoice_expiry_alerts_once(bot, alerts):  # noqa: F811
    """File 1 while invoiced; the invoice expires; file 2 → no-booking alert now,
    then the 3-min sweep alerts the same booking again."""
    bid = _booking("2028-01-10")
    _file("document")
    _set_state(bid, "unpaid")
    _file("image")
    _seen_ago(bid, 4)
    sweeper.alert_unpaid_receipts()
    assert bot["out"] == []
    assert len(alerts) == 1, alerts


def test_caption_when_does_it_start_answered_with_pending_booking_and_alert_later(bot, alerts):  # noqa: F811
    bid = _booking("2028-01-11")
    _file("image", caption="когда начало?")
    assert bot["llm"] == ["когда начало?"] and len(_client_texts(bot["out"])) == 1
    _seen_ago(bid, 4)
    sweeper.alert_unpaid_receipts()
    sweeper.alert_unpaid_receipts()
    assert len(alerts) == 1 and str(bid) in alerts[0]["booking"]


def test_paid_after_file_but_then_cancelled_by_manager_no_alert_when_confirmed(bot, alerts):  # noqa: F811
    """Confirmed before the sweep → never alerted, whatever happens after the window."""
    bid = _booking("2028-01-12")
    _file("document")
    _set_state(bid, "confirmed")
    _seen_ago(bid, 4)
    assert sweeper.alert_unpaid_receipts() == 0 and alerts == []
    assert _col(bid, "receipt_alerted_at") is None


@pytest.mark.parametrize("text", ["Да, только не на этот", "да не тот", "иә, бірақ бұл нөмір емес", "дұрыс емес"])
def test_refusal_with_yes_word_is_no(text):
    from integrations.consent_flow import parse_answer
    assert parse_answer(text, same_number=True) == "no"


@pytest.mark.parametrize("text", ["да", "Иә", "дұрыс", "ок, да"])
def test_plain_yes_still_yes(text):
    from integrations.consent_flow import parse_answer
    assert parse_answer(text, same_number=True) == "yes"
