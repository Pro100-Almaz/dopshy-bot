"""Academy bots hand unclear messages to the admin and never give a foreign number."""
import pytest

from handlers import message_handler
from integrations.providers.payload import (
    IncomingWhatsAppMessage,
    WhatsAppBusiness,
    WhatsAppCustomer,
)

pytestmark = pytest.mark.no_db

_KK = message_handler._ACADEMY_UNCLEAR_REPLY["kk"]
_RU = message_handler._ACADEMY_UNCLEAR_REPLY["ru"]


@pytest.mark.parametrize("text", [
    "Звоните +7 707 123 45 67",
    "номер 8 (701) 000-00-00",
    "77011234567",
])
def test_foreign_phone_detected(text):
    assert message_handler._has_foreign_phone(text, "dopsy_fs_school")


@pytest.mark.parametrize("bot_name, text", [
    ("dopsy_fs_school", "Позвоните +7 700 555 2202"),
    ("dopsy_boxing", "Позвоните +7 700 555 6006"),
])
def test_other_academy_admin_phone_is_allowed(bot_name, text):
    # Football sends boxing questions to the boxing admin and back (rules 14, 19).
    assert not message_handler._has_foreign_phone(text, bot_name)


@pytest.mark.parametrize("text", [
    "Әкімші телефоны: +7 700 555 6006.",
    "Позвоните 8 700 555 60 06",
    "Абонемент 10 000 - 15 000 тг",
    "Цены от 70 000 – 75 000 тг",
    "Занятия в 18:00–19:30, 2015–2017 г.р.",
    "",
    None,
])
def test_admin_phone_prices_and_dates_are_allowed(text):
    assert not message_handler._has_foreign_phone(text, "dopsy_fs_school")


@pytest.fixture
def academy(monkeypatch):
    sent = []
    state = {"intent": ("other", "kk"), "llm_reply": "ok"}

    monkeypatch.setattr(message_handler.config, "BOT_CONFIGS", {
        "academy-phone-id": {"name": "dopsy_fs_school", "phone_number_id": "academy-phone-id"},
    })
    monkeypatch.setattr(message_handler, "is_bot_paused", lambda phone: False)
    monkeypatch.setattr(message_handler, "is_existing_academy_client", lambda phone: False)
    monkeypatch.setattr(message_handler, "mark_as_read", lambda *a: None)
    monkeypatch.setattr(message_handler, "send_text_message",
                        lambda channel, to, text: sent.append(text))
    monkeypatch.setattr(message_handler, "get_history", lambda chat_id: [])
    monkeypatch.setattr(message_handler, "append_message", lambda *a: None)
    monkeypatch.setattr(message_handler, "retrieve_context", lambda *a, **k: "")
    monkeypatch.setattr(message_handler._pg, "get_active_session", lambda *a: None)
    monkeypatch.setattr(message_handler.academy_repo, "get_existing_trial_draft", lambda *a: None)
    monkeypatch.setattr(message_handler.academy_repo, "get_groups_info", lambda **k: [])
    monkeypatch.setattr(message_handler.trial, "get_trial_daytime", lambda *a: [])
    monkeypatch.setattr(message_handler.trial, "format_availability_context", lambda free: "")
    monkeypatch.setattr(message_handler.trial, "format_closed_dates_context", lambda bot: "")
    paused = []
    monkeypatch.setattr(message_handler, "set_bot_paused",
                        lambda phone, value, **k: paused.append((phone, value, k.get("reason"))))
    state["paused"] = paused
    monkeypatch.setattr(message_handler, "route_trial_message",
                        lambda *a, **k: state["intent"])
    monkeypatch.setattr(message_handler, "get_ai_response",
                        lambda **k: (state["llm_reply"], None))
    state["sent"] = sent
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


@pytest.mark.parametrize("lang", ["kk", "ru"])
def test_first_unclear_message_gets_one_clarifying_question(academy, monkeypatch, lang):
    academy["intent"] = ("unclear", lang)
    monkeypatch.setattr(message_handler, "get_ai_response",
                        lambda **k: pytest.fail("LLM must not be called for unclear"))

    # Kazakh letters make a message kk whatever the router says.
    message_handler.handle_incoming_message(_text("ммм қалай анау" if lang == "kk" else "ммм как это"))

    assert academy["sent"] == [message_handler._ACADEMY_CLARIFY_REPLY[lang]]


@pytest.mark.parametrize("lang, expected", [("kk", _KK), ("ru", _RU)])
def test_unclear_again_after_clarifying_gets_admin_line(academy, monkeypatch, lang, expected):
    academy["intent"] = ("unclear", lang)
    history = [{"role": "user", "content": "ммм"},
               {"role": "assistant", "content": message_handler._ACADEMY_CLARIFY_REPLY[lang]}]
    monkeypatch.setattr(message_handler, "get_history", lambda chat_id: history)
    monkeypatch.setattr(message_handler, "get_ai_response",
                        lambda **k: pytest.fail("LLM must not be called for unclear"))

    message_handler.handle_incoming_message(_text("анау ше"))

    assert academy["sent"] == [expected]
    # "The admin will contact you" is kept: the bot steps back for them.
    assert academy["paused"] == [("+77001112233", True, "handover")]


def test_first_clarifying_question_does_not_pause(academy):
    academy["intent"] = ("unclear", "kk")

    message_handler.handle_incoming_message(_text("ммм қалай анау"))

    assert academy["paused"] == []


@pytest.mark.parametrize("llm_reply", [
    "Күте тұрыңыз, сізбен мектеп әкімшісі байланысады.",
    "Бұл сұрақ бойынша нақты ақпарат жоқ. Подождите, пожалуйста, с вами свяжется администратор школы",
])
def test_llm_promising_the_admin_pauses_the_bot(academy, llm_reply):
    academy["llm_reply"] = llm_reply

    message_handler.handle_incoming_message(_text("турнир қашан"))

    assert academy["sent"] == [llm_reply]
    assert academy["paused"] == [("+77001112233", True, "handover")]


def test_ordinary_llm_reply_does_not_pause(academy):
    academy["llm_reply"] = "Жаттығулар аптасына 3 рет өтеді."

    message_handler.handle_incoming_message(_text("қанша рет"))

    assert academy["paused"] == []


def test_unclear_mid_signup_re_asks_the_pending_question():
    reply = message_handler._academy_unclear_reply([], "kk", "Балаңыздың есімі кім?")

    assert reply == f"{message_handler._ACADEMY_CLARIFY_LEAD['kk']}\n\nБалаңыздың есімі кім?"


def test_unclear_mid_signup_after_clarifying_goes_to_admin():
    history = [{"role": "assistant",
                "content": f"{message_handler._ACADEMY_CLARIFY_LEAD['kk']}\n\nБалаңыздың есімі кім?"}]

    assert message_handler._academy_unclear_reply(history, "kk", "Балаңыздың есімі кім?") == _KK


def test_llm_reply_with_foreign_number_is_replaced(academy):
    academy["llm_reply"] = "Арена бойынша +7 707 123 45 67 нөміріне хабарласыңыз"

    message_handler.handle_incoming_message(_text("алаң қайда"))

    assert academy["sent"] == [_KK]
    assert academy["paused"] == [("+77001112233", True, "handover")]


def test_llm_reply_with_admin_number_is_kept(academy):
    academy["llm_reply"] = "Әкімшіге хабарласыңыз: +7 700 555 6006"

    message_handler.handle_incoming_message(_text("турнир қашан"))

    assert academy["sent"] == ["Әкімшіге хабарласыңыз: +7 700 555 6006"]


@pytest.mark.parametrize("lang, needle", [("kk", "шотты"), ("ru", "Счёт")])
def test_invoice_request_goes_to_admin(academy, monkeypatch, lang, needle):
    academy["intent"] = ("question_invoice", lang)
    monkeypatch.setattr(message_handler, "get_ai_response",
                        lambda **k: pytest.fail("LLM must not be called for an invoice request"))

    message_handler.handle_incoming_message(_text("Маған шот жіберіңіз" if lang == "kk" else "Скиньте счёт"))

    [reply] = academy["sent"]
    assert needle in reply
    assert "+7 700 555 6006" in reply
    assert "табылмады" not in reply


@pytest.mark.parametrize("call", [
    lambda m: m.handle_trial_status_request("+77001112233", "dopsy_fs_school", "kk"),
    lambda m: m.handle_edit_request("chat", "+77001112233", {}, "dopsy_fs_school"),
])
def test_no_trial_on_record_points_to_admin(monkeypatch, call):
    from handlers import edit_trial

    monkeypatch.setattr(edit_trial, "_active_trials", lambda bot_name, phone: [])
    monkeypatch.setattr(edit_trial.postgres, "delete_session", lambda *a: None)

    reply = call(edit_trial)

    assert "+7 700 555 6006" in reply
    assert "табылмады" not in reply and "жоқ" not in reply


@pytest.mark.parametrize("lang, needle", [
    ("kk", "белсенді сынақ сабағына жазылым көрінбейді"),
    ("ru", "нет активной записи"),
])
def test_cancel_with_nothing_active_says_so_and_points_to_admin(monkeypatch, lang, needle):
    from handlers import edit_trial

    monkeypatch.setattr(edit_trial, "_active_trials", lambda bot_name, phone: [])
    monkeypatch.setattr(edit_trial.postgres, "delete_session", lambda *a: None)

    reply = edit_trial.handle_cancel_trial_request("chat", "+77001112233", "dopsy_fs_school", lang)

    assert needle in reply
    assert "+7 700 555 6006" in reply
    assert "— — —" not in reply


def test_voucher_question_answers_from_full_voucher_guide(academy, monkeypatch):
    academy["intent"] = ("question_voucher", "kk")
    seen = {}

    def fake_llm(**kwargs):
        seen.update(kwargs)
        return "Қадамдар: ...", None

    monkeypatch.setattr(message_handler, "retrieve_context", lambda *a, **k: "UNRELATED CHUNKS")
    monkeypatch.setattr(message_handler, "get_ai_response", fake_llm)

    message_handler.handle_incoming_message(_text("Ваучермен сіздерге ауысуға бола ма?"))

    assert "academy_football_voucher_transfer_steps.md" in seen["context"]
    assert "Выданные ваучеры" in seen["context"]
    assert "UNRELATED CHUNKS" not in seen["context"]
    assert academy["sent"] == ["Қадамдар: ..."]


def test_non_voucher_question_keeps_normal_rag_context(academy, monkeypatch):
    academy["intent"] = ("other", "kk")
    seen = {}

    def fake_llm(**kwargs):
        seen.update(kwargs)
        return "ok", None

    monkeypatch.setattr(message_handler, "retrieve_context", lambda *a, **k: "NORMAL CHUNKS")
    monkeypatch.setattr(message_handler, "get_ai_response", fake_llm)

    message_handler.handle_incoming_message(_text("Турнир бола ма?"))

    assert "NORMAL CHUNKS" in seen["context"]
    assert "voucher" not in seen["context"]
