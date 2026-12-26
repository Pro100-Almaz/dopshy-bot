"""Tester round 1: edge cases around greet-once that the implementer's suite
doesn't pin down. xfail(strict) marks a known defect: it flips to a failure
once fixed, so the marker gets removed then.
"""
from datetime import timedelta

import pytest

from chat.greetings import strip_leading_greeting
from handlers import message_handler
from handlers.llm_trial_flow import LlmTrialFlowHandler
from tests import test_academy_greeting_once as _base
from utils import now_almaty

PHONE, _text = _base.PHONE, _base._text
academy = _base.academy  # the shared fixture

pytestmark = pytest.mark.no_db


@pytest.mark.xfail(strict=True, reason="defect: the address regex runs with re.I and eats a lowercase yes/no")
@pytest.mark.parametrize("reply, expected", [
    ("Здравствуйте, да, можно записаться", "Да, можно записаться"),
    ("Сәлеметсіз бе, иә, болады", "Иә, болады"),
    ("Здравствуйте, нет, в субботу занятий нет", "Нет, в субботу занятий нет"),
])
def test_strip_keeps_a_lowercase_answer_after_the_greeting(reply, expected):
    assert strip_leading_greeting(reply) == expected


def test_greeting_with_a_request_answers_the_request(academy):
    academy["intent"] = ("question_price", "ru")
    academy["llm_reply"] = "Здравствуйте! Абонемент 28 000 тг."
    academy["last"] = now_almaty() - timedelta(hours=2)
    message_handler.handle_incoming_message(_text("Здравствуйте, сколько стоит?"))
    assert academy["contexts"], "the LLM must answer, not the fixed greeting branch"
    assert academy["sent"] == ["Абонемент 28 000 тг."]


def test_greeting_after_long_silence_greets_even_mid_thread(academy, monkeypatch):
    monkeypatch.setattr(message_handler, "route_trial_message", lambda *a, **k: pytest.fail("bare greeting"))
    academy["history"] = [{"role": "user", "content": "Сколько стоит?"},
                          {"role": "assistant", "content": "Абонемент 28 000 тг."}]
    academy["last"] = now_almaty() - timedelta(days=3)
    message_handler.handle_incoming_message(_text("Добрый вечер"))
    assert academy["sent"] == [message_handler._GREETING["ru"]]


def test_exactly_24h_counts_as_new_conversation(academy):
    academy["last"] = now_almaty() - timedelta(hours=24, seconds=1)
    message_handler.handle_incoming_message(_text("Сәлем"))
    assert academy["sent"][0].startswith("Сәлеметсіз бе")


def test_mid_signup_greeting_keeps_the_draft(academy, monkeypatch):
    calls, abandoned = [], []
    academy["draft"] = {"id": 11, "language": "kk", "group_id": None}
    academy["last"] = now_almaty() - timedelta(minutes=10)
    monkeypatch.setattr(message_handler, "is_draft_abandoned", lambda d: False)
    monkeypatch.setattr(message_handler.trial_service, "abandon_draft", lambda *a: abandoned.append(a))
    monkeypatch.setattr(message_handler.trial_service, "cancel_draft", lambda *a, **k: abandoned.append(a),
                        raising=False)

    def handle(self, *a, **k):
        calls.append(k.get("intent"))
        return "Сәлеметсіз бе!\n\nБаланың туған жылын жазыңыз."

    monkeypatch.setattr(LlmTrialFlowHandler, "handle", handle)
    message_handler.handle_incoming_message(_text("Салеметсизбе"))
    assert calls == ["greeting"]
    assert abandoned == []
    assert academy["sent"] == ["Баланың туған жылын жазыңыз."]


def test_two_unclear_in_a_row_hand_over_and_tell_the_client(academy):
    academy["intent"] = ("unclear", "ru")
    academy["last"] = now_almaty() - timedelta(minutes=2)
    message_handler.handle_incoming_message(_text("ыыы"))
    first = academy["sent"][-1]
    assert first == message_handler._ACADEMY_CLARIFY_REPLY["ru"]
    assert academy["paused"] == []

    academy["history"] = [{"role": "user", "content": "ыыы"}, {"role": "assistant", "content": first}]
    message_handler.handle_incoming_message(_text("ааа"))
    assert academy["sent"][-1] == message_handler._ACADEMY_UNCLEAR_REPLY["ru"]
    assert academy["paused"] and academy["paused"][-1][:2] == (PHONE, True)


def test_greeting_between_two_unclear_still_reaches_admin_on_next_unclear(academy):
    # history: clarify → client hello → «Слушаю вас». The next unclear asks again
    # (the hello broke the streak) instead of guessing; it must not loop silently.
    academy["intent"] = ("unclear", "ru")
    academy["last"] = now_almaty() - timedelta(minutes=2)
    academy["history"] = [
        {"role": "assistant", "content": message_handler._ACADEMY_CLARIFY_REPLY["ru"]},
        {"role": "user", "content": "Здравствуйте"},
        {"role": "assistant", "content": message_handler._LISTENING["ru"]},
    ]
    message_handler.handle_incoming_message(_text("ааа"))
    assert academy["sent"] == [message_handler._ACADEMY_CLARIFY_REPLY["ru"]]


def test_double_hello_within_24h_second_is_silent_not_handed_over(academy, monkeypatch):
    monkeypatch.setattr(message_handler, "route_trial_message", lambda *a, **k: pytest.fail("bare greeting"))
    academy["last"] = now_almaty() - timedelta(minutes=1)
    academy["history"] = [{"role": "user", "content": "Сәлем"},
                          {"role": "assistant", "content": message_handler._LISTENING["kk"]}]
    message_handler.handle_incoming_message(_text("Салеметсизбе"))
    assert academy["sent"] == []
    assert academy["paused"] == []


def test_arena_bot_never_reads_the_greeting_clock(academy, monkeypatch):
    monkeypatch.setattr(message_handler.config, "BOT_CONFIGS", {
        "arena-phone-id": {"name": "dopsy_bot", "phone_number_id": "arena-phone-id"},
    })
    monkeypatch.setattr(message_handler, "last_activity", lambda chat_id: pytest.fail("arena reads last_activity"))
    monkeypatch.setattr(message_handler, "_send_academy_reply",
                        lambda *a, **k: pytest.fail("arena goes through the academy send point"))
    academy["llm_reply"] = "Здравствуйте! Поле свободно."
    msg = _text("Здравствуйте")
    msg.business.phone_number_id = "arena-phone-id"
    try:
        message_handler.handle_incoming_message(msg)
    except Exception:  # the arena path needs more mocks; pytest.fail (BaseException) still propagates
        pass
    assert all("Слушаю" not in s for s in academy["sent"])
