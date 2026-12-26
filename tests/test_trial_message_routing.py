"""Academy branch of handle_incoming_message while a trial draft is in progress.

Same shape as the arena branch: no flow session — the draft row marks a signup
in progress; the router reads every message; signup, yes/no and small-talk
intents go to LlmTrialFlowHandler.handle; anything else is answered and the
flow's pending question is added after the answer.
"""
from datetime import datetime, timedelta, timezone

import pytest

from handlers import message_handler
from handlers.llm_trial_flow import LlmTrialFlowHandler
from handlers.sessions import trial_session
from integrations.providers.payload import (
    IncomingWhatsAppMessage,
    WhatsAppBusiness,
    WhatsAppCustomer,
)

pytestmark = pytest.mark.no_db

_DRAFT = {"id": 11, "language": "kk", "group_id": None}


@pytest.fixture
def academy(monkeypatch):
    state = {
        "sent": [], "draft": None, "intent": ("other", "kk"), "llm_reply": "LLM",
        "handled": [], "routed": [], "absorbed": [],
    }
    monkeypatch.setattr(message_handler.config, "BOT_CONFIGS", {
        "academy-phone-id": {"name": "dopsy_boxing", "phone_number_id": "academy-phone-id"},
    })
    monkeypatch.setattr(message_handler, "is_bot_paused", lambda phone: False)
    monkeypatch.setattr(message_handler, "is_existing_academy_client", lambda phone: False)
    monkeypatch.setattr(message_handler, "mark_as_read", lambda *a: None)
    monkeypatch.setattr(message_handler, "send_text_message",
                        lambda channel, to, text: state["sent"].append(text))
    monkeypatch.setattr(message_handler, "get_history", lambda chat_id: [])
    monkeypatch.setattr(message_handler, "append_message", lambda *a: None)
    monkeypatch.setattr(message_handler, "retrieve_context", lambda *a, **k: "")
    monkeypatch.setattr(message_handler._pg, "get_active_session", lambda *a: None)
    monkeypatch.setattr(message_handler.academy_repo, "get_existing_trial_draft",
                        lambda *a: state["draft"])
    monkeypatch.setattr(message_handler.trial, "get_trial_daytime", lambda *a: [])
    monkeypatch.setattr(message_handler.trial, "format_availability_context", lambda free: "")

    def route(history, text, pending=None, fallback="other"):
        state["routed"].append(pending)
        return state["intent"]

    monkeypatch.setattr(message_handler, "route_trial_message", route)
    monkeypatch.setattr(message_handler, "get_ai_response", lambda **k: (state["llm_reply"], None))
    monkeypatch.setattr(
        LlmTrialFlowHandler, "handle",
        lambda self, chat_id, phone, bot, text, history, lang, intent=None:
            state["handled"].append((text, lang)) or "FLOW",
    )
    monkeypatch.setattr(
        LlmTrialFlowHandler, "absorb",
        lambda self, chat_id, phone, bot, text, history, lang: state["absorbed"].append(text),
    )
    monkeypatch.setattr(LlmTrialFlowHandler, "pending_prompt",
                        lambda self, bot, draft, lang: "PENDING" if draft else None)
    monkeypatch.setattr(LlmTrialFlowHandler, "fitting_slots_context", lambda self, bot, draft: None)
    return state


def _text(text: str) -> IncomingWhatsAppMessage:
    return IncomingWhatsAppMessage(
        provider="meta",
        provider_message_id="provider-msg-1",
        whatsapp_message_id="wa-msg-1",
        message_type="text",
        text=text,
        customer=WhatsAppCustomer(phone="+77001112233"),
        business=WhatsAppBusiness(phone_number_id="academy-phone-id"),
    )


def test_yes_on_a_chosen_class_goes_through_the_router(academy):
    academy["draft"] = {**_DRAFT, "group_id": 7}
    academy["intent"] = ("confirm_yes", "ru")

    message_handler.handle_incoming_message(_text("да"))

    assert academy["routed"] == ["PENDING"]
    assert academy["handled"] == [("да", "kk")]
    assert academy["sent"] == ["FLOW"]


@pytest.mark.parametrize("intent, text, expected", [
    ("greeting", "сәлем", "Сәлеметсіз бе! Қалай көмектесе аламын?"),
    ("thanks", "рахмет", "Жақсы. Жаттығулар немесе сынақ сабағы бойынша сұрақ болса, жазыңыз."),
    ("bot_identity", "сен кімсің", "бот-ассистент академии"),
])
def test_small_talk_with_no_signup_gets_a_fixed_reply(academy, monkeypatch, intent, text, expected):
    academy["intent"] = (intent, "kk")
    monkeypatch.setattr(message_handler, "get_ai_response",
                        lambda **k: pytest.fail("LLM must not be called for small talk"))

    message_handler.handle_incoming_message(_text(text))

    assert expected in academy["sent"][0]
    if intent == "thanks":
        assert academy["sent"][0] == expected  # monolingual
    assert academy["handled"] == []


@pytest.fixture
def extractor_down(academy, monkeypatch):
    academy["draft"] = dict(_DRAFT)
    academy["intent"] = ("trial_continue", "ru")
    paused = []
    monkeypatch.setattr(message_handler, "set_bot_paused", lambda phone, value, **k: paused.append(phone))
    academy["paused"] = paused

    def handle(self, chat_id, phone, bot, text, history, lang, intent=None):
        self.extractor_failed = True
        return "FLOW"

    monkeypatch.setattr(LlmTrialFlowHandler, "handle", handle)
    return academy


def test_extractor_failure_asks_the_step_again(extractor_down):
    message_handler.handle_incoming_message(_text("Алихан"))

    assert extractor_down["sent"] == [f"{message_handler._ACADEMY_CLARIFY_LEAD['ru']}\n\nPENDING"]
    assert extractor_down["paused"] == []


def test_a_second_extractor_failure_goes_to_the_admin(extractor_down, monkeypatch):
    lead = message_handler._ACADEMY_CLARIFY_LEAD["ru"]
    monkeypatch.setattr(message_handler, "get_history",
                        lambda chat_id: [{"role": "assistant", "content": f"{lead}\n\nPENDING"}])

    message_handler.handle_incoming_message(_text("Алихан"))

    assert extractor_down["sent"] == [message_handler._ACADEMY_UNCLEAR_REPLY["ru"]]
    assert extractor_down["paused"] == ["+77001112233"]


def test_small_talk_mid_signup_goes_to_the_flow(academy):
    academy["draft"] = dict(_DRAFT)
    academy["intent"] = ("greeting", "ru")

    message_handler.handle_incoming_message(_text("привет"))

    assert academy["handled"] == [("привет", "kk")]


def test_list_choice_goes_to_the_flow_in_the_signup_language(academy):
    academy["draft"] = dict(_DRAFT)
    academy["intent"] = ("trial_continue", "ru")

    message_handler.handle_incoming_message(_text("2."))

    assert academy["routed"] == ["PENDING"]
    assert academy["handled"] == [("2.", "kk")]


def test_router_failure_mid_signup_stays_in_the_flow(academy):
    academy["draft"] = dict(_DRAFT)
    academy["intent"] = (None, "kk")

    message_handler.handle_incoming_message(_text("1 17:00 орта"))

    assert academy["handled"] == [("1 17:00 орта", "kk")]


def test_side_question_is_answered_and_the_pending_question_follows(academy):
    academy["draft"] = dict(_DRAFT)
    academy["intent"] = ("other", "kk")

    message_handler.handle_incoming_message(_text("жаттықтырушы кім?"))

    assert academy["handled"] == []
    assert academy["sent"] == ["LLM\n\nPENDING"]


def test_a_closing_question_from_the_llm_is_dropped_before_the_step(academy):
    academy["draft"] = dict(_DRAFT)
    academy["intent"] = ("other", "kk")
    academy["llm_reply"] = "Екеуі де тәжірибелі.\n\nҚай уақыт ыңғайлы?"

    message_handler.handle_incoming_message(_text("қайсысы жақсы?"))

    assert academy["sent"] == ["Екеуі де тәжірибелі.\n\nPENDING"]


def test_a_schedule_question_at_the_class_list_goes_to_the_flow(academy, monkeypatch):
    academy["draft"] = dict(_DRAFT)
    academy["intent"] = ("question_schedule", "kk")
    monkeypatch.setattr(LlmTrialFlowHandler, "choosing_class", lambda self, bot, draft: True)

    message_handler.handle_incoming_message(_text("кешке бар ма?"))

    assert academy["handled"] == [("кешке бар ма?", "kk")]


def test_the_llm_gets_no_class_times_at_the_class_list(academy, monkeypatch):
    academy["draft"] = dict(_DRAFT)
    seen = {}
    monkeypatch.setattr(LlmTrialFlowHandler, "choosing_class", lambda self, bot, draft: True)
    monkeypatch.setattr(LlmTrialFlowHandler, "fitting_slots_context", lambda self, bot, draft: "19:15 Тимур")
    monkeypatch.setattr(message_handler, "get_ai_response", lambda **k: seen.update(k) or ("LLM", None))

    message_handler.handle_incoming_message(_text("тренер кім?"))

    assert "19:15" not in seen["context"]


def test_side_question_saves_the_answers_it_carries(academy):
    academy["draft"] = dict(_DRAFT)
    academy["intent"] = ("question_price", "kk")

    message_handler.handle_incoming_message(_text("8 жаста, бағасы қанша?"))

    assert academy["absorbed"] == ["8 жаста, бағасы қанша?"]
    assert academy["handled"] == []


def test_info_intent_mid_signup_adds_the_pending_question(academy):
    academy["draft"] = dict(_DRAFT)
    academy["intent"] = ("question_contacts", "kk")

    message_handler.handle_incoming_message(_text("мекенжай қандай?"))

    [reply] = academy["sent"]
    assert reply.endswith("\n\nPENDING")
    assert academy["handled"] == []


def test_status_mid_signup_adds_the_pending_question(academy, monkeypatch):
    academy["draft"] = dict(_DRAFT)
    academy["intent"] = ("trial_status", "kk")
    monkeypatch.setattr(message_handler, "handle_trial_status_request", lambda *a: "STATUS")

    message_handler.handle_incoming_message(_text("менің жазылымым"))

    assert academy["sent"] == ["STATUS\n\nPENDING"]


def test_status_with_no_signup_goes_to_the_lookup(academy, monkeypatch):
    academy["intent"] = ("trial_status", "ru")
    monkeypatch.setattr(message_handler, "handle_trial_status_request", lambda phone, bot, lang: "STATUS")

    message_handler.handle_incoming_message(_text("мои занятия"))

    assert academy["sent"] == ["STATUS"]
    assert academy["handled"] == []


def test_no_draft_routes_without_a_pending_question(academy):
    academy["intent"] = ("trial_new", "kk")

    message_handler.handle_incoming_message(_text("ертең сынақ сабағына жазыңыз"))

    assert academy["routed"] == [None]
    assert academy["handled"] == [("ертең сынақ сабағына жазыңыз", "kk")]


def test_legacy_llm_flow_session_row_is_dropped(monkeypatch):
    deleted = []
    monkeypatch.setattr(trial_session.postgres, "get_active_session",
                        lambda bot, chat: {"state": "trial_select_slot", "params": {"trial_id": 11}})
    monkeypatch.setattr(trial_session.postgres, "delete_session",
                        lambda bot, chat: deleted.append(chat))

    assert trial_session.handle_trial_turn("chat-1", "pid", "7700", "2", "dopsy_boxing") is None
    assert deleted == ["chat-1"]


@pytest.mark.parametrize(("age_minutes", "active"), [(5, True), (60, True), (119, True), (121, False)])
def test_a_draft_counts_until_it_is_abandoned(monkeypatch, age_minutes, active):
    monkeypatch.setattr(message_handler.config, "TRIAL_DRAFT_KEEP_SECONDS", 7200)
    drafts = [{"id": 11, "updated_at": datetime.now(timezone.utc) - timedelta(minutes=age_minutes)}]
    monkeypatch.setattr(message_handler.academy_repo, "get_existing_trial_draft",
                        lambda *a: drafts[0] if drafts else None)
    monkeypatch.setattr(message_handler.trial_service, "abandon_draft", lambda *a: drafts.clear())

    message_handler._abandon_stale_trial_draft("chat-1", "7700", "dopsy_boxing")

    assert (message_handler._active_trial_draft("7700", "dopsy_boxing") is not None) is active


def test_without_a_draft_the_client_is_not_in_signup_mode(academy):
    academy["draft"] = None
    academy["intent"] = ("other", "kk")

    message_handler.handle_incoming_message(_text("бағасы қанша?"))

    assert academy["sent"] == ["LLM"]
    assert academy["routed"] == [None]


@pytest.mark.parametrize(("text", "expected"), [
    ("2.", False), ("17:00", False), ("1 17:00", False), ("2 орта", True), ("ok", True),
])
def test_has_letters(text, expected):
    assert message_handler._has_letters(text) is expected


@pytest.fixture
def paused(monkeypatch):
    calls = []
    monkeypatch.setattr(message_handler, "set_bot_paused",
                        lambda phone, value, reason="manual", paused_by=None:
                        calls.append((phone, value, reason)))
    return calls


@pytest.mark.parametrize("draft", [None, _DRAFT])
def test_human_help_hands_over_and_pauses_the_bot(academy, paused, draft):
    academy["draft"] = dict(draft) if draft else None
    academy["intent"] = ("human_help", "kk")

    message_handler.handle_incoming_message(_text("маған адам жауап берсін"))

    assert paused == [("+77001112233", True, "handover")]
    assert len(academy["sent"]) == 1
    assert "+7 700 555 2202" in academy["sent"][0]
    assert "PENDING" not in academy["sent"][0]


def test_a_link_goes_to_the_admin_not_the_llm(academy, paused):
    message_handler.handle_incoming_message(_text("оплатите тут https://pay-fake.kz/x"))

    assert academy["routed"] == []
    assert paused == [("+77001112233", True, "handover")]
    assert len(academy["sent"]) == 1


def test_plain_text_is_not_mistaken_for_a_link(academy, paused):
    message_handler.handle_incoming_message(_text("сағат 17.00 бола ма?"))

    assert paused == []
    assert academy["routed"] == [None]


def test_dispatch_hands_over_on_stall(academy, paused, monkeypatch):
    def handle(self, chat_id, phone, bot, text, history, lang, intent=None):
        self.stalled = True
        return "FLOW"

    monkeypatch.setattr(LlmTrialFlowHandler, "handle", handle)

    reply = message_handler._dispatch_in_trial_signup(
        "trial_continue", "PENDING", "chat", "+77001112233", "dopsy_boxing", "7", [], "ru")

    assert reply == message_handler._hand_over_to_admin("+77001112233", "dopsy_boxing")
    assert paused[0] == ("+77001112233", True, "handover")


def test_dispatch_returns_absorb_handover(academy, monkeypatch):
    monkeypatch.setattr(LlmTrialFlowHandler, "absorb", lambda self, *a: "X")

    reply = message_handler._dispatch_in_trial_signup(
        "question_price", "PENDING", "chat", "+77001112233", "dopsy_boxing", "сколько стоит?", [], "ru")

    assert reply == "X"
