"""Tester round 2: edges of the case-sensitive address strip and the
DB week-schedule answer added in 3711edd.
"""
from datetime import timedelta

import pytest

from chat.greetings import strip_leading_greeting
from handlers import message_handler
from tests import test_academy_greeting_once as _base
from utils import now_almaty

PHONE, _text = _base.PHONE, _base._text
academy = _base.academy
_GROUPS = _base._GROUPS

pytestmark = pytest.mark.no_db


@pytest.mark.parametrize("reply, expected", [
    ("Здравствуйте, Айгерим! Абонемент 28 000 тг", "Абонемент 28 000 тг"),
    ("Сәлеметсіз бе, Әсем! Иә, болады", "Иә, болады"),
    ("Здравствуйте, уважаемые родители! Набор открыт", "Уважаемые родители! Набор открыт"),
])
def test_strip_address_still_works(reply, expected):
    assert strip_leading_greeting(reply) == expected


@pytest.mark.xfail(strict=True, reason="defect: a Capitalised first word followed by a comma is eaten as a name")
@pytest.mark.parametrize("reply, expected", [
    ("Сәлеметсіз бе, Иә, болады", "Иә, болады"),
    ("Здравствуйте, Понедельник, среда, пятница — 17:00", "Понедельник, среда, пятница — 17:00"),
    ("Здравствуйте, Да, можно", "Да, можно"),
])
def test_strip_keeps_a_capitalised_answer_word(reply, expected):
    assert strip_leading_greeting(reply) == expected


def test_week_summary_kk_has_kk_header(monkeypatch):
    from integrations import trial
    monkeypatch.setattr(trial.academy_repo, "get_groups_info", lambda bot_name: _GROUPS)
    text = trial.format_week_schedule_summary("dopsy_fs_school", "kk")
    assert text.startswith("Топтар кестесі")
    assert "16:00–17:15" in text


def test_schedule_summary_not_greeted_within_24h(academy, monkeypatch):
    monkeypatch.setattr(message_handler.trial.academy_repo, "get_groups_info", lambda bot_name: _GROUPS)
    academy["intent"] = ("question_schedule", "ru")
    academy["last"] = now_almaty() - timedelta(hours=1)
    message_handler.handle_incoming_message(_text("Здравствуйте, во сколько тренировки?"))
    assert academy["sent"][0].startswith("Расписание групп")
    assert academy["paused"] == []


def test_schedule_summary_falls_back_to_llm_when_no_groups(academy, monkeypatch):
    monkeypatch.setattr(message_handler.trial.academy_repo, "get_groups_info", lambda bot_name: [])
    academy["intent"] = ("question_schedule", "ru")
    academy["llm_reply"] = "Время зависит от группы."
    message_handler.handle_incoming_message(_text("Во сколько тренировки?"))
    assert academy["contexts"], "with no groups the old LLM path must answer"
    assert academy["sent"] == ["Время зависит от группы."]


def test_schedule_followup_with_birth_year_hands_over(academy, monkeypatch):
    """Documents current behaviour: a refining «а для 2019?» within 24h gets the
    same summary, the loop guard sees an identical reply and hands over."""
    monkeypatch.setattr(message_handler.trial.academy_repo, "get_groups_info", lambda bot_name: _GROUPS)
    academy["intent"] = ("question_schedule", "ru")
    academy["last"] = now_almaty() - timedelta(minutes=1)
    message_handler.handle_incoming_message(_text("Во сколько тренировки?"))
    first = academy["sent"][0]
    academy["history"] = [{"role": "user", "content": "Во сколько тренировки?"},
                          {"role": "assistant", "content": first}]
    message_handler.handle_incoming_message(_text("А для 2019 года во сколько?"))
    assert academy["paused"] and academy["paused"][-1][2] == "handover"
