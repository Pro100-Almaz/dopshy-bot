"""Bot 1 routing: button taps skip the intent LLM; question_slots enters the booking flow."""
import pytest

from handlers import message_handler
from integrations.providers.payload import (
    IncomingWhatsAppMessage, WhatsAppBusiness, WhatsAppCustomer,
)

pytestmark = pytest.mark.no_db

SENDER = "+77001112233"


def _setup(monkeypatch, text, intent="other", draft=None):
    calls = []
    monkeypatch.setattr(message_handler.config, "BOT_CONFIGS",
                        {"pid": {"name": "dopsy_bot", "phone_number_id": "pid"}})
    monkeypatch.setattr(message_handler, "is_bot_paused", lambda p: False)
    monkeypatch.setattr(message_handler, "is_existing_academy_client", lambda p: False)
    monkeypatch.setattr(message_handler, "mark_as_read", lambda *a: None)
    monkeypatch.setattr(message_handler, "send_text_message",
                        lambda ch, to, t: calls.append(("send", t)))
    monkeypatch.setattr(message_handler, "_send_text_message", lambda ch, to, t: None)
    monkeypatch.setattr(message_handler, "append_message", lambda *a: None)
    monkeypatch.setattr(message_handler, "retrieve_context", lambda *a, **k: "")
    monkeypatch.setattr(message_handler.consent_flow, "handle_message", lambda *a: None)
    monkeypatch.setattr(message_handler._pg, "get_active_session", lambda *a: None)
    monkeypatch.setattr(message_handler, "get_existing_draft", lambda *a: draft)
    monkeypatch.setattr(message_handler, "has_awaiting_payments", lambda *a: False)
    monkeypatch.setattr(message_handler.booking, "get_free_windows", lambda: [])
    monkeypatch.setattr(message_handler, "extract_booking_details", lambda h, t: {"date": "2026-12-16"})
    monkeypatch.setattr(message_handler, "route_incoming_message",
                        lambda h, t, **k: (calls.append(("route", t)) or (intent, "ru")))

    class FakeFlow:
        pending_link = None
        helper = message_handler.LlmBookingFlowHandler.helper

        def handle(self, data, chat_id, user_text, phone, lang="ru", provider="ycloud"):
            calls.append(("flow", data, user_text, lang))
            return "FLOW"

    monkeypatch.setattr(message_handler, "LlmBookingFlowHandler", FakeFlow)
    return calls


def _msg(text):
    return IncomingWhatsAppMessage(
        provider="meta", provider_message_id=None, whatsapp_message_id="wa-1",
        message_type="text", text=text,
        customer=WhatsAppCustomer(phone=SENDER), business=WhatsAppBusiness(phone_number_id="pid"),
    )


def test_tap_with_draft_goes_to_flow_without_intent_llm(monkeypatch):
    calls = _setup(monkeypatch, "Вечер", draft={"id": 1})
    message_handler.handle_incoming_message(_msg("Кешке"))
    assert ("flow", {}, "Кешке", "kk") in calls
    assert not any(c[0] == "route" for c in calls)
    assert ("send", "FLOW") in calls


def test_question_slots_enters_flow(monkeypatch):
    calls = _setup(monkeypatch, "какое время свободно завтра", intent="question_slots")
    message_handler.handle_incoming_message(_msg("какое время свободно завтра"))
    assert any(c[0] == "flow" and c[1] == {"date": "2026-12-16"} for c in calls)
    assert ("send", "FLOW") in calls
