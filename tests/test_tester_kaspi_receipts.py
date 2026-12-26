"""Tester round 1 — ТЗ items 5 and 6 driven through the REAL message handler.

Every sender and HTTP client is stubbed, and a socket-level guard fails the
test on any non-local connection attempt (the conftest `requests` block does
not cover httpx/OpenAI or gspread's requests.Session).
"""

import json
import socket
import threading

import pytest

import config
from handlers import message_handler
from integrations import client_notify, consent_flow, sweeper
from integrations.providers.payload import (
    IncomingWhatsAppMessage, WhatsAppBusiness, WhatsAppButtonReply, WhatsAppCustomer,
    WhatsAppInteractive, WhatsAppMedia)
from integrations.repo import booking_repo
from tests.test_consent import (  # noqa: F401 — fixtures
    _ADMIN, _WA, _confirm, _customer, _customer_kaspi, _row, _to, apipay, outbox)
from tests.test_receipt_alert import _booking, _col, _seen_ago, alerts  # noqa: F401

_SENDER = "77001234567"            # how WhatsApp gives the client of _WA
_KASPI2 = "87015554433"


@pytest.fixture(autouse=True)
def no_sockets(monkeypatch):
    """Any non-local connection = test failure (recorded, then raised)."""
    attempts = []
    orig = socket.socket.connect

    def guard(self, addr):
        if isinstance(addr, tuple) and addr[0] not in ("127.0.0.1", "::1", "localhost"):
            attempts.append(addr)
            raise OSError("real network attempted in a tester test")
        return orig(self, addr)

    monkeypatch.setattr(socket.socket, "connect", guard)
    yield attempts
    assert attempts == [], f"real network attempted: {attempts}"


@pytest.fixture
def bot(monkeypatch, outbox):  # noqa: F811
    """The arena bot's real handler; WhatsApp sends land in `outbox`."""
    monkeypatch.setattr(config, "BOT_CONFIGS", {"pid": {"name": "dopsy_bot", "phone_number_id": "pid"}})
    monkeypatch.setattr(message_handler, "is_bot_paused", lambda phone: False)
    reads = []
    monkeypatch.setattr(message_handler, "mark_as_read", lambda ch, mid: reads.append(mid))
    monkeypatch.setattr(message_handler, "send_text_message",
                        lambda ch, to, text: outbox.append((to, "text", text, None)))
    llm = []
    monkeypatch.setattr(message_handler, "retrieve_context", lambda *a, **k: "")
    monkeypatch.setattr(message_handler, "route_incoming_message",
                        lambda history, text, **kw: llm.append(text) or ("question_location", "ru"))
    monkeypatch.setattr(message_handler, "get_ai_response",
                        lambda **kw: llm.append("llm") or ("Начало в 18:00", None))
    monkeypatch.setattr(message_handler._pg, "get_active_session", lambda *a: None)
    monkeypatch.setattr(message_handler, "get_existing_draft", lambda *a: None)
    monkeypatch.setattr(message_handler.booking, "get_free_windows", lambda: [])
    return {"reads": reads, "llm": llm, "out": outbox}


def _msg(msg_type="text", text=None, button=None, media=None, bot_pid="pid"):
    return IncomingWhatsAppMessage(
        provider="meta", provider_message_id=None, whatsapp_message_id=f"wa-{id(text)}-{msg_type}",
        message_type=msg_type, text=text,
        customer=WhatsAppCustomer(phone=_SENDER), business=WhatsAppBusiness(phone_number_id=bot_pid),
        media=media,
        interactive=WhatsAppInteractive("button_reply", WhatsAppButtonReply("b", button)) if button else None)


def _say(text):
    message_handler.handle_incoming_message(_msg(text=text))


def _tap(title):
    message_handler.handle_incoming_message(_msg("interactive", button=title))


def _client_texts(out):
    return [m[2] for m in out if m[0] in (_SENDER, "+" + _SENDER, _WA)]


# ---------------------------------------------------------------------------
# Item 6 through the handler
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("lang,agree,yes,question", [
    ("ru", "✅ Согласен", "да", "Отправить счёт на этот номер +7 700 123 45 67?"),
    ("kk", "✅ Келісемін", "иә", "Kaspi шотын осы нөмірге жіберейік пе: +7 700 123 45 67?"),
])
def test_handler_asks_whatsapp_number_then_bills_it(bot, apipay, monkeypatch, lang, agree, yes, question):  # noqa: F811
    bid, _ = _confirm(monkeypatch, "2027-10-01", lang=lang)
    _tap(agree)
    assert question in json.loads(_client_texts(bot["out"])[-1])["body"]["text"]
    assert apipay["created"] == [] and apipay["checked"] == []

    _say(yes)
    assert apipay["created"] == [{"phone": _WA, "amount": 10000}]
    assert _row(bid)["state"] == "awaiting_payment"
    assert bot["llm"] == [], "consent answers never reach the LLM"


@pytest.mark.parametrize("typed", [
    "+7 701 555 44 33", "+7 701-555-44-33", "8 701 555 44 33", "8(701)555-44-33", "87015554433", "7015554433",
])
def test_handler_other_number_formats(bot, apipay, monkeypatch, typed):  # noqa: F811
    bid, _ = _confirm(monkeypatch, "2027-10-02")
    _tap("✅ Согласен")
    _say(typed)
    assert apipay["created"] == [{"phone": _KASPI2, "amount": 10000}]
    row = _row(bid)
    assert row["kaspi_phone"] == _KASPI2 and row["phone"] == _WA, "WhatsApp number unchanged"
    assert _customer_kaspi(_WA) == _KASPI2


@pytest.mark.parametrize("junk", ["8 701 555", "+1 202 555 0100", "123"])
def test_handler_invalid_number_is_re_asked(bot, apipay, monkeypatch, junk):  # noqa: F811
    _confirm(monkeypatch, "2027-10-03")
    _tap("✅ Согласен")
    _say(junk)
    assert apipay["created"] == [] and apipay["checked"] == []
    assert "Отправить счёт на этот номер" in _client_texts(bot["out"])[-1]


@pytest.mark.xfail(strict=True, reason="DEFECT: parse_phone accepts any 8XXXXXXXXXX, not only KZ mobile "
                                       "(87XX…); a landline/garbage number is sent to ApiPay and burns the "
                                       "one retry instead of being re-asked")
@pytest.mark.parametrize("not_mobile", ["87172123456", "81234567890"])
def test_non_mobile_number_is_re_asked_not_checked(bot, apipay, monkeypatch, not_mobile):  # noqa: F811
    _confirm(monkeypatch, "2027-10-04")
    _tap("✅ Согласен")
    _say(not_mobile)
    assert apipay["checked"] == [], "a non-mobile number must be re-asked, not sent to ApiPay"


def test_handler_reject_once_retry_then_admin(bot, apipay, monkeypatch):  # noqa: F811
    apipay["no_kaspi"].update({_WA, _KASPI2})
    bid, _ = _confirm(monkeypatch, "2027-10-05")
    _tap("✅ Согласен")
    _say("да")
    assert "Kaspi не найден" in _client_texts(bot["out"])[-1]
    _say("8 701 555 44 33")
    last = _client_texts(bot["out"])[-1]
    assert "Администратор" in last
    assert len(_to(bot["out"], _ADMIN)) == 1
    assert apipay["created"] == [] and apipay["checked"] == [_WA, _KASPI2]
    assert _row(bid)["payment_method"] == "link"
    assert consent_flow.get_active_request(_WA) is None


def test_handler_stored_kaspi_phone_offered(bot, apipay, monkeypatch):  # noqa: F811
    _customer(_WA, kaspi=_KASPI2)
    _confirm(monkeypatch, "2027-10-06")
    _tap("✅ Согласен")
    assert "+7 701 555 44 33" in _client_texts(bot["out"])[-1]
    _tap("✅ Да")
    assert apipay["created"] == [{"phone": _KASPI2, "amount": 10000}]


def test_handler_document_caption_answers_the_number_question(bot, apipay, monkeypatch):  # noqa: F811
    """The design's caption-answers-consent test the implementer skipped."""
    _confirm(monkeypatch, "2027-10-07")
    _tap("✅ Согласен")
    message_handler.handle_incoming_message(
        _msg("document", text="87015554433", media=WhatsAppMedia(id="m", mime_type="application/pdf")))
    assert apipay["created"] == [{"phone": _KASPI2, "amount": 10000}]


# ---------------------------------------------------------------------------
# Item 5 through the handler
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("msg_type,mime", [("image", "image/jpeg"), ("document", "application/pdf")])
@pytest.mark.parametrize("pending", [True, False])
def test_file_without_caption_is_silent(bot, alerts, msg_type, mime, pending):  # noqa: F811
    bid = _booking("2027-10-10") if pending else None
    message_handler.handle_incoming_message(_msg(msg_type, media=WhatsAppMedia(id="m", mime_type=mime)))
    assert bot["out"] == [] and bot["reads"] == [] and bot["llm"] == []
    if pending:
        assert _col(bid, "receipt_seen_at") is not None
        _seen_ago(bid, 4)
    sweeper.alert_unpaid_receipts()
    assert len(alerts) == (1 if pending else 0)


def test_caption_when_does_it_start_is_answered(bot, alerts):  # noqa: F811
    message_handler.handle_incoming_message(
        _msg("image", text="когда начало?", media=WhatsAppMedia(id="m", mime_type="image/jpeg")))
    assert "когда начало?" in bot["llm"]
    assert len(_client_texts(bot["out"])) == 1, "one normal answer to the caption"
    assert bot["reads"], "a captioned file is a normal message: marked read"


def test_two_files_two_workers_one_alert(bot, alerts):  # noqa: F811
    bid = _booking("2027-10-11")
    for _ in range(2):
        message_handler.handle_incoming_message(
            _msg("document", media=WhatsAppMedia(id="m", mime_type="application/pdf")))
    _seen_ago(bid, 4)
    workers = [threading.Thread(target=sweeper.alert_unpaid_receipts) for _ in range(2)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    sweeper.alert_unpaid_receipts()
    assert len(alerts) == 1 and bot["out"] == []


def test_webhook_within_three_minutes_no_alert(bot, alerts):  # noqa: F811
    bid = _booking("2027-10-12")
    message_handler.handle_incoming_message(_msg("image", media=WhatsAppMedia(id="m", mime_type="image/jpeg")))
    from integrations.repo.postgres import _conn
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE bookings SET state = 'confirmed' WHERE id = %s", (bid,))
    _seen_ago(bid, 4)
    sweeper.alert_unpaid_receipts()
    assert alerts == []


@pytest.mark.parametrize("bot_name", ["dopsy_fs_school", "dopsy_boxing"])
def test_academy_file_untouched_even_with_pending_arena_booking(bot, alerts, monkeypatch, bot_name):  # noqa: F811
    monkeypatch.setattr(config, "BOT_CONFIGS", {"pid": {"name": bot_name, "phone_number_id": "pid"}})
    monkeypatch.setattr(message_handler, "is_existing_academy_client", lambda phone: False)
    bid = _booking("2027-10-13")
    message_handler.handle_incoming_message(_msg("document", media=WhatsAppMedia(id="m", mime_type="application/pdf")))
    assert bot["out"] == [] and bot["reads"] == []
    assert _col(bid, "receipt_seen_at") is None


def test_lost_alert_when_delivery_fails(monkeypatch):
    """Claim-then-send: a failed admin delivery is never retried (documents a risk)."""
    calls = []
    monkeypatch.setattr(client_notify, "alert_admin", lambda *a, **k: calls.append(a) or "failed")
    bid = _booking("2027-10-14")
    booking_repo.mark_receipt_seen(_SENDER)
    _seen_ago(bid, 4)
    sweeper.alert_unpaid_receipts()
    sweeper.alert_unpaid_receipts()
    assert len(calls) == 1 and _col(bid, "receipt_alerted_at") is not None
