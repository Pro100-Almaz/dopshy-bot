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


@pytest.mark.parametrize("reply, expected", [
    ("Сәлеметсіз бе, Иә, болады", "Иә, болады"),
    ("Здравствуйте, Понедельник, среда, пятница — 17:00", "Понедельник, среда, пятница — 17:00"),
    ("Здравствуйте, Да, можно", "Да, можно"),
])
def test_strip_keeps_a_capitalised_answer_word(reply, expected):
    assert strip_leading_greeting(reply) == expected


def test_week_summary_kk_has_kk_header(monkeypatch):
    from integrations import trial
    monkeypatch.setattr(trial.academy_repo, "get_groups_info", lambda bot_name, audience=None: _GROUPS)
    text = trial.format_week_schedule_summary("dopsy_fs_school", "kk")
    assert text.startswith("Топтар кестесі")
    assert "16:00–17:15" in text


def test_schedule_summary_not_greeted_within_24h(academy, monkeypatch):
    monkeypatch.setattr(message_handler.trial.academy_repo, "get_groups_info", lambda bot_name, audience=None: _GROUPS)
    academy["intent"] = ("question_schedule", "ru")
    academy["last"] = now_almaty() - timedelta(hours=1)
    message_handler.handle_incoming_message(_text("Здравствуйте, во сколько тренировки?"))
    assert academy["sent"][0].startswith("Расписание групп")
    assert academy["paused"] == []


def test_schedule_summary_falls_back_to_llm_when_no_groups(academy, monkeypatch):
    monkeypatch.setattr(message_handler.trial.academy_repo, "get_groups_info", lambda bot_name, audience=None: [])
    academy["intent"] = ("question_schedule", "ru")
    academy["llm_reply"] = "Время зависит от группы."
    message_handler.handle_incoming_message(_text("Во сколько тренировки?"))
    assert academy["contexts"], "with no groups the old LLM path must answer"
    assert academy["sent"] == ["Время зависит от группы."]


def test_schedule_followup_with_birth_year_narrows_and_never_hands_over(academy, monkeypatch):
    """«а для 2019?» after the week summary: that year's groups only, no pause."""
    groups = [dict(g, birth_years=[2019, 2020]) for g in _GROUPS] + [
        {"group_id": 2, "group_name": "Group 2016", "training_day": 2, "time_start": "18:00:00",
         "time_end": "19:15:00", "birth_years": [2016]},
    ]
    monkeypatch.setattr(message_handler.trial.academy_repo, "get_groups_info", lambda bot_name, audience=None: groups)
    academy["intent"] = ("question_schedule", "ru")
    academy["last"] = now_almaty() - timedelta(minutes=1)
    message_handler.handle_incoming_message(_text("Во сколько тренировки?"))
    first = academy["sent"][0]
    assert "Group 2016" in first and "Group 2019-2020" in first
    academy["history"] = [{"role": "user", "content": "Во сколько тренировки?"},
                          {"role": "assistant", "content": first}]
    message_handler.handle_incoming_message(_text("А для 2019 года во сколько?"))
    assert academy["sent"][1] != first
    assert "Group 2019-2020" in academy["sent"][1] and "Group 2016" not in academy["sent"][1]
    assert academy["paused"] == []


def test_schedule_summary_already_sent_falls_back_to_llm(academy, monkeypatch):
    """The same summary twice would trip the loop guard: the LLM answers instead."""
    monkeypatch.setattr(message_handler.trial.academy_repo, "get_groups_info", lambda bot_name, audience=None: _GROUPS)
    academy["intent"] = ("question_schedule", "ru")
    academy["llm_reply"] = "Для 2019 года — вторник и четверг в 16:00."
    academy["last"] = now_almaty() - timedelta(minutes=1)
    message_handler.handle_incoming_message(_text("Во сколько тренировки?"))
    first = academy["sent"][0]
    academy["history"] = [{"role": "user", "content": "Во сколько тренировки?"},
                          {"role": "assistant", "content": first}]
    message_handler.handle_incoming_message(_text("А в какое время?"))
    assert academy["sent"][1] == academy["llm_reply"]
    assert academy["paused"] == []


def test_week_summary_skips_adult_full_and_ignored(monkeypatch):
    from integrations import trial
    seen = {}

    def groups(bot_name, audience=None):
        seen["audience"] = audience
        return [
            {"group_name": "Open", "training_day": 1, "time_start": "16:00:00", "time_end": "17:00:00"},
            {"group_name": "Full", "training_day": 1, "time_start": "18:00:00", "time_end": "19:00:00",
             "max_cap": 10, "curr_cap": 10},
            {"group_name": "Ignored", "training_day": 2, "time_start": "18:00:00", "time_end": "19:00:00",
             "ignore_days": [2]},
        ]
    monkeypatch.setattr(trial.academy_repo, "get_groups_info", groups)
    text = trial.format_week_schedule_summary("dopsy_boxing", "ru")
    assert seen["audience"] == "child"
    assert "Open" in text and "Full" not in text and "Ignored" not in text
