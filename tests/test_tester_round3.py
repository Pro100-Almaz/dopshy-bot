"""Tester round 3 — trying to break ТЗ items 5 and 6 through the real handler.

Reuses round 1's harness: every sender is stubbed and `no_sockets` fails the
test on any non-local connection attempt. xfail(strict) = a defect found in
round 3; it turns into an XPASS failure once fixed (then drop the marker).
"""

import json

import pytest

from handlers import message_handler
from integrations import consent_flow, sweeper
from integrations.providers.payload import WhatsAppMedia
from integrations.repo import booking_repo
from integrations.repo.postgres import _conn
from tests.test_consent import _confirm, _row, apipay, outbox  # noqa: F401 — fixtures
from tests.test_receipt_alert import _booking, _col, _seen_ago, alerts  # noqa: F401
from tests.test_tester_kaspi_receipts import (  # noqa: F401 — fixtures
    _SENDER, _client_texts, _msg, _say, _tap, bot, no_sockets)


def _set_state(bid, state):
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE bookings SET state = %s WHERE id = %s", (state, bid))


# ---------------------------------------------------------------------------
# Item 6
# ---------------------------------------------------------------------------

@pytest.mark.xfail(strict=True, reason="round-3 defect: a second tap of the offer button "
                   "('✅ Согласен' / '✅ Келісемін') is read as 'yes' to the number question "
                   "and bills the offered number without the client confirming it")
@pytest.mark.parametrize("lang,agree", [("ru", "✅ Согласен"), ("kk", "✅ Келісемін")])
def test_double_tap_on_offer_button_does_not_confirm_the_number(bot, apipay, monkeypatch, lang, agree):  # noqa: F811
    bid, _ = _confirm(monkeypatch, "2027-12-01", lang=lang)
    _tap(agree)
    _tap(agree)  # the same button tapped twice (WhatsApp keeps it tappable)
    assert apipay["created"] == [], "the number was never confirmed"
    assert _row(bid)["state"] == "awaiting_consent"


def test_whitespace_answer_at_number_question_re_asks(bot, apipay, monkeypatch):  # noqa: F811
    _confirm(monkeypatch, "2027-12-02")
    _tap("✅ Согласен")
    _say("   ")
    assert apipay["created"] == [] and apipay["checked"] == []


def test_voice_style_free_text_with_other_number_bills_typed(bot, apipay, monkeypatch):  # noqa: F811
    """«Нет, на 8-701-555-44-33 пожалуйста» → the typed number, never the offered one."""
    bid, _ = _confirm(monkeypatch, "2027-12-03")
    _tap("✅ Согласен")
    _say("Нет, на 8-701-555-44-33 пожалуйста")
    assert apipay["created"] == [{"phone": "87015554433", "amount": 10000}]
    assert _row(bid)["phone"] != "87015554433"


def test_question_text_matches_tz_wording(bot, apipay, monkeypatch):  # noqa: F811
    _confirm(monkeypatch, "2027-12-04", lang="kk")
    _tap("✅ Келісемін")
    body = json.loads(_client_texts(bot["out"])[-1])["body"]["text"]
    assert body == ("Kaspi шотын осы нөмірге жіберейік пе: +7 700 123 45 67? "
                    "Kaspi нөміріңіз басқа болса, соны жазыңыз.")


# ---------------------------------------------------------------------------
# Item 5
# ---------------------------------------------------------------------------

def test_whitespace_caption_is_silent(bot, alerts):  # noqa: F811
    _booking("2027-12-10")
    message_handler.handle_incoming_message(
        _msg("image", text="  \n ", media=WhatsAppMedia(id="m", mime_type="image/jpeg")))
    assert bot["out"] == [] and bot["llm"] == []


@pytest.mark.xfail(strict=True, reason="round-3 defect: a receipt sent in the last 3 min before "
                   "the invoice TTL expires is never alerted — the expiry sweeper moves the booking "
                   "to 'unpaid' and claim_receipt_alerts only claims state='awaiting_payment'")
def test_receipt_just_before_invoice_expiry_still_alerts(bot, alerts):  # noqa: F811
    bid = _booking("2027-12-11")
    message_handler.handle_incoming_message(
        _msg("document", media=WhatsAppMedia(id="m", mime_type="application/pdf")))
    assert _col(bid, "receipt_seen_at") is not None
    _set_state(bid, "unpaid")  # TTL sweeper: no ApiPay payment → unpaid
    _seen_ago(bid, 4)
    sweeper.alert_unpaid_receipts()
    assert len(alerts) == 1, "a receipt came, payment never confirmed → admin must be signalled"


def test_second_booking_after_alert_is_stamped_again(bot, alerts):  # noqa: F811
    """Booking A alerted; a new invoiced booking B gets its own stamp + alert."""
    a = _booking("2027-12-12")
    booking_repo.mark_receipt_seen(_SENDER)
    _seen_ago(a, 4)
    sweeper.alert_unpaid_receipts()
    _set_state(a, "unpaid")
    b = _booking("2027-12-13")
    message_handler.handle_incoming_message(
        _msg("image", media=WhatsAppMedia(id="m", mime_type="image/jpeg")))
    assert _col(b, "receipt_seen_at") is not None
    _seen_ago(b, 4)
    sweeper.alert_unpaid_receipts()
    assert len(alerts) == 2 and bot["out"] == []


def test_captioned_file_in_consent_dialog_answers_dialog_not_llm(bot, apipay, monkeypatch):  # noqa: F811
    _confirm(monkeypatch, "2027-12-14")
    message_handler.handle_incoming_message(
        _msg("image", text="Согласен", media=WhatsAppMedia(id="m", mime_type="image/jpeg")))
    assert consent_flow.get_active_request(_SENDER)["step"] == "same_number"
    assert bot["llm"] == [] and apipay["created"] == []
