"""Academy bots greet once per conversation, and again only after 24h of silence.

Three greeting sources all leave through one send point: the fixed small-talk
reply, the LLM (sp_2 rule 9) and the signup flow's interrupt. Within 24h of the
last activity the send point strips a leading greeting, and an identical
repeat of the last bot message is either dropped (small talk) or handed over.
"""
import re
from datetime import timedelta

import pytest

from chat.greetings import is_bare_greeting, strip_leading_greeting
from handlers import message_handler
from handlers.llm_trial_flow import LlmTrialFlowHandler
from integrations.providers.payload import (
    IncomingWhatsAppMessage,
    WhatsAppBusiness,
    WhatsAppCustomer,
)
from utils import now_almaty

pytestmark = pytest.mark.no_db

PHONE = "+77001112233"
KK_GREETING = "Сәлеметсіз бе! Қалай көмектесе аламын?"
GREET_JUDGE = re.compile(r"здравствуй|добр(ый|ое) (день|вечер|утро)|с[әа]лемет|саламат|ассалау|қайырлы", re.I)


# ── chat.greetings ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("text, lang", [
    ("Салеметсызба", "kk"), ("Салеметсизбе", "kk"), ("Салепетсизбе", "kk"),
    ("Сәлеметіз бе!", "kk"), ("Саламатсыз ба", "kk"), ("Ассалаумалейкум", "kk"),
    ("Здравствуйте!", "ru"), ("Здраствуйте", "ru"), ("Добрый вечер", "ru"), ("Доброе утро", "ru"),
])
def test_is_bare_greeting_detects_kk_ru_translit(text, lang):
    assert is_bare_greeting(text) == lang


@pytest.mark.parametrize("text", [
    "Здравствуйте, сколько стоит?", "Сәлеметсізбе жақсы қазір", "Неше жастан кабылдайсыздар",
    "Растап койдым", "Сатып алды", "Здравствуйте! Пишу из приложения 2ГИС.",
])
def test_is_bare_greeting_rejects_requests(text):
    assert is_bare_greeting(text) is None


@pytest.mark.parametrize("reply, expected", [
    ("Здравствуйте! 5 лет — отлично", "5 лет — отлично"),
    ("Сәлеметсіз бе, жақсы екен 😊", "Жақсы екен 😊"),
    ("Сәлеметсіз бе! 🤝\nFS DOPȘÝ — футбол мектебі", "FS DOPȘÝ — футбол мектебі"),
    ("Адрес: Сығанақ 6Ф", "Адрес: Сығанақ 6Ф"),
    ("Здравствуйте!", ""),
    ("Здравствуйте, Айгерим! Абонемент 28 000 тг", "Абонемент 28 000 тг"),
    ("Приветствуем вас! Абонемент 28 000 тг", "Абонемент 28 000 тг"),
    ("Приветствую! Занятия 3 раза в неделю", "Занятия 3 раза в неделю"),
    ("Доброго времени суток! Мы на Сығанақ 6", "Мы на Сығанақ 6"),
])
def test_strip_leading_greeting(reply, expected):
    assert strip_leading_greeting(reply) == expected


# ── message_handler academy branch ───────────────────────────────────────────

@pytest.fixture
def academy(monkeypatch):
    state = {
        "sent": [], "draft": None, "intent": ("other", "kk"), "llm_reply": "LLM",
        "history": [], "last": None, "appended": [], "paused": [], "contexts": [],
        "flow_reply": "FLOW", "bot_content": {},
    }
    monkeypatch.setattr(message_handler.config, "BOT_CONFIGS", {
        "academy-phone-id": {"name": "dopsy_fs_school", "phone_number_id": "academy-phone-id"},
    })
    monkeypatch.setattr(message_handler, "is_bot_paused", lambda phone: False)
    monkeypatch.setattr(message_handler, "is_existing_academy_client", lambda phone: False)
    monkeypatch.setattr(message_handler, "mark_as_read", lambda *a: None)
    monkeypatch.setattr(message_handler, "send_text_message",
                        lambda channel, to, text: state["sent"].append(text))
    monkeypatch.setattr(message_handler, "get_history", lambda chat_id: list(state["history"]))
    monkeypatch.setattr(message_handler, "last_activity", lambda chat_id: state["last"])
    monkeypatch.setattr(message_handler, "append_message",
                        lambda chat_id, role, text: state["appended"].append((role, text)))
    monkeypatch.setattr(message_handler, "set_bot_paused",
                        lambda phone, value, **k: state["paused"].append((phone, value, k.get("reason"))))
    monkeypatch.setattr(message_handler, "retrieve_context", lambda *a, **k: "")
    monkeypatch.setattr(message_handler._pg, "get_active_session", lambda *a: None)
    monkeypatch.setattr(message_handler.academy_repo, "get_existing_trial_draft", lambda *a: state["draft"])
    monkeypatch.setattr(message_handler.academy_repo, "get_bot_content", lambda group: state["bot_content"])
    monkeypatch.setattr(message_handler.trial, "get_trial_daytime", lambda *a: [])
    monkeypatch.setattr(message_handler.trial, "format_availability_context", lambda free: "")
    monkeypatch.setattr(message_handler.trial, "format_closed_dates_context", lambda bot: "")
    monkeypatch.setattr(message_handler, "route_trial_message",
                        lambda history, text, pending=None, fallback="other": state["intent"])

    def ai(**k):
        state["contexts"].append(k["context"])
        return state["llm_reply"], None

    monkeypatch.setattr(message_handler, "get_ai_response", ai)
    monkeypatch.setattr(LlmTrialFlowHandler, "handle",
                        lambda self, *a, **k: state["flow_reply"])
    monkeypatch.setattr(LlmTrialFlowHandler, "pending_prompt", lambda self, bot, draft, lang: None)
    monkeypatch.setattr(LlmTrialFlowHandler, "fitting_slots_context", lambda self, bot, draft: None)
    monkeypatch.setattr(LlmTrialFlowHandler, "choosing_class", lambda self, bot, draft: False)
    monkeypatch.setattr(LlmTrialFlowHandler, "draft_state_context", lambda self, bot, draft: "")
    return state


def _text(text: str) -> IncomingWhatsAppMessage:
    return IncomingWhatsAppMessage(
        provider="meta", provider_message_id="p1", whatsapp_message_id="w1",
        message_type="text", text=text,
        customer=WhatsAppCustomer(phone=PHONE),
        business=WhatsAppBusiness(phone_number_id="academy-phone-id"),
    )


def _no_router(monkeypatch):
    monkeypatch.setattr(message_handler, "route_trial_message",
                        lambda *a, **k: pytest.fail("router must not run for a bare greeting"))


def test_first_contact_is_greeted(academy, monkeypatch):
    _no_router(monkeypatch)
    message_handler.handle_incoming_message(_text("Салеметсизбе"))
    assert academy["sent"] == [KK_GREETING]


def test_second_greeting_within_24h_is_not_greeted(academy, monkeypatch):
    _no_router(monkeypatch)
    academy["last"] = now_almaty() - timedelta(hours=1)
    message_handler.handle_incoming_message(_text("Салеметсизбе"))
    assert not GREET_JUDGE.search(academy["sent"][0][:60])
    assert academy["sent"] == ["Тыңдап тұрмын 🙂"]


def test_greeting_after_24h_silence_greets_again(academy):
    academy["last"] = now_almaty() - timedelta(hours=25)
    message_handler.handle_incoming_message(_text("Салеметсизбе"))
    assert academy["sent"][0].startswith("Сәлеметсіз бе")


def test_greeting_after_24h_not_silenced_when_last_bot_msg_was_greeting(academy):
    academy["history"] = [{"role": "user", "content": "Сәлем"}, {"role": "assistant", "content": KK_GREETING}]
    academy["last"] = now_almaty() - timedelta(hours=25)
    message_handler.handle_incoming_message(_text("Сәлеметсіз бе"))
    assert academy["sent"] == [KK_GREETING]
    assert academy["paused"] == []


def test_llm_greeting_stripped_when_recently_greeted(academy):
    academy["intent"] = ("question_price", "ru")
    academy["llm_reply"] = "Здравствуйте! Абонемент 28 000 тг."
    academy["last"] = now_almaty() - timedelta(hours=1)
    message_handler.handle_incoming_message(_text("Сколько стоит?"))
    assert academy["sent"] == ["Абонемент 28 000 тг."]
    assert "НЕ здоровайся" in academy["contexts"][0]


def test_llm_greeting_kept_on_first_contact(academy):
    academy["intent"] = ("question_price", "ru")
    academy["llm_reply"] = "Здравствуйте! Абонемент 28 000 тг."
    message_handler.handle_incoming_message(_text("Здравствуйте, сколько стоит?"))
    assert academy["sent"][0].startswith("Здравствуйте!")
    assert "НЕ здоровайся" not in academy["contexts"][0]


def test_mid_signup_greeting_reasks_pending_without_greeting(academy):
    academy["draft"] = {"id": 11, "language": "kk", "group_id": None}
    academy["flow_reply"] = "Сәлеметсіз бе!\n\nБалаңыздың жасын жазыңыз."
    academy["last"] = now_almaty() - timedelta(hours=1)
    message_handler.handle_incoming_message(_text("Сәлеметсіз бе"))
    assert academy["sent"] == ["Балаңыздың жасын жазыңыз."]


def test_identical_reply_twice_hands_over(academy):
    invoice = message_handler._academy_info_reply("question_invoice", "dopsy_fs_school", "ru")
    academy["history"] = [{"role": "user", "content": "счёт"}, {"role": "assistant", "content": invoice}]
    academy["last"] = now_almaty() - timedelta(minutes=5)
    academy["intent"] = ("question_invoice", "ru")
    message_handler.handle_incoming_message(_text("Вы мне опять выставили счет"))
    assert "Передал администратору" in academy["sent"][0]
    assert academy["paused"] == [(PHONE, True, "handover")]


def test_repeat_after_24h_does_not_hand_over(academy):
    invoice = message_handler._academy_info_reply("question_invoice", "dopsy_fs_school", "ru")
    academy["history"] = [{"role": "user", "content": "счёт"}, {"role": "assistant", "content": invoice}]
    academy["last"] = now_almaty() - timedelta(hours=25)
    academy["intent"] = ("question_invoice", "ru")
    message_handler.handle_incoming_message(_text("Скиньте счёт"))
    assert academy["sent"] == [invoice]
    assert academy["paused"] == []


def test_repeated_thanks_is_silent(academy):
    thanks = message_handler._THANKS_REPLY["kk"]
    academy["history"] = [{"role": "user", "content": "рахмет"}, {"role": "assistant", "content": thanks}]
    academy["last"] = now_almaty() - timedelta(minutes=5)
    academy["intent"] = ("thanks", "kk")
    message_handler.handle_incoming_message(_text("рахмет"))
    assert academy["sent"] == []
    assert academy["appended"] == [("user", "рахмет")]


def test_identical_reply_mid_signup_does_not_hand_over(academy):
    academy["draft"] = {"id": 11, "language": "kk", "group_id": None}
    academy["intent"] = ("trial_continue", "kk")
    academy["flow_reply"] = "Балаңыздың жасын жазыңыз."
    academy["history"] = [{"role": "assistant", "content": "Балаңыздың жасын жазыңыз."}]
    academy["last"] = now_almaty() - timedelta(minutes=5)
    message_handler.handle_incoming_message(_text("білмеймін"))
    assert academy["sent"] == ["Балаңыздың жасын жазыңыз."]
    assert academy["paused"] == []


def test_kazakh_letters_override_router_lang(academy):
    academy["intent"] = ("question_payment", "ru")
    message_handler.handle_incoming_message(_text("Төлем қашан?"))
    assert academy["sent"][0] == message_handler._academy_info_reply("question_payment", "dopsy_fs_school", "kk")


@pytest.mark.parametrize("text, lang", [("Қашан?", "kk"), ("Оплатила за Мұрат Амира", "ru")])
def test_kazakh_letters_override_respects_names(academy, text, lang):
    academy["intent"] = ("question_payment", "ru")
    message_handler.handle_incoming_message(_text(text))
    assert academy["sent"][0] == message_handler._academy_info_reply("question_payment", "dopsy_fs_school", lang)


@pytest.mark.parametrize("lang, foreign", [("kk", "Хорошо"), ("ru", "Жақсы")])
def test_thanks_reply_is_monolingual(academy, lang, foreign):
    academy["intent"] = ("thanks", lang)
    message_handler.handle_incoming_message(_text("ок"))
    assert academy["sent"] and foreign not in academy["sent"][0]


def test_schedule_question_with_a_weekday_is_answered(academy, monkeypatch):
    # trial.parse_weekdays moved to utils; the old name crashed every such question.
    academy["intent"] = ("question_schedule", "ru")
    monkeypatch.setattr(message_handler.trial, "list_classes_by_weekday", lambda bot, days: [])
    monkeypatch.setattr(message_handler.trial, "format_weekday_schedule", lambda classes, lang: "SCHEDULE")
    message_handler.handle_incoming_message(_text("Что в среду?"))
    assert academy["sent"] == ["SCHEDULE"]


def test_repeated_thanks_mid_signup_is_silent(academy):
    academy["draft"] = {"id": 11, "language": "ru", "group_id": None}
    academy["intent"] = ("thanks", "ru")
    academy["flow_reply"] = "Хорошо.\n\nУкажите имя того, кто будет заниматься."
    academy["history"] = [{"role": "assistant", "content": academy["flow_reply"]}]
    academy["last"] = now_almaty() - timedelta(minutes=5)
    message_handler.handle_incoming_message(_text("ок"))
    assert academy["sent"] == []
    assert academy["paused"] == []


# ── «во сколько тренировки?» with no weekday: the week from the DB ───────────

_GROUPS = [
    {"group_id": 1, "group_name": "Group 2019-2020", "training_day": 1, "time_start": "16:00:00", "time_end": "17:15:00"},
    {"group_id": 1, "group_name": "Group 2019-2020", "training_day": 3, "time_start": "16:00:00", "time_end": "17:15:00"},
    {"group_id": 1, "group_name": "Group 2019-2020", "training_day": 5, "time_start": "09:30:00", "time_end": "10:45:00"},
]


def test_week_schedule_summary_groups_days_by_time(monkeypatch):
    from integrations import trial
    monkeypatch.setattr(trial.academy_repo, "get_groups_info", lambda bot_name, audience=None: _GROUPS)
    text = trial.format_week_schedule_summary("dopsy_fs_school", "ru")
    assert "• Group 2019-2020: Вт, Чт 16:00–17:15; Сб 09:30–10:45" in trial.format_week_schedule_summary("dopsy_boxing", "ru")
    # football takes no trials on Saturday, so the summary leaves it out
    assert "• Group 2019-2020: Вт, Чт 16:00–17:15" in text and "Сб" not in text
    monkeypatch.setattr(trial.academy_repo, "get_groups_info", lambda bot_name, audience=None: [])
    assert trial.format_week_schedule_summary("dopsy_fs_school", "ru") == ""


def test_schedule_question_without_weekday_answers_from_db(academy, monkeypatch):
    monkeypatch.setattr(message_handler.trial.academy_repo, "get_groups_info", lambda bot_name, audience=None: _GROUPS)
    academy["intent"] = ("question_schedule", "ru")
    message_handler.handle_incoming_message(_text("Во сколько проходят тренировки?"))
    assert "16:00–17:15" in academy["sent"][0]
    assert academy["sent"][0].endswith(message_handler._TRIAL_INVITE["ru"])
    assert academy["contexts"] == []  # the LLM never ran
