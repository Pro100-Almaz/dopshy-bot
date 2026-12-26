"""Tester round 4: edges of ce8b081 (answer-word guard in the address strip,
several birth years, DB week summary again after 24h)."""
from datetime import timedelta

import pytest

from chat.greetings import strip_leading_greeting
from handlers import message_handler
from integrations import trial
from tests import test_academy_greeting_once as _base
from utils import now_almaty

PHONE, _text = _base.PHONE, _base._text
academy = _base.academy
_GROUPS = _base._GROUPS

pytestmark = pytest.mark.no_db

_THREE = [
    {"group_id": 1, "group_name": "Group 2019", "training_day": 1, "time_start": "16:00:00",
     "time_end": "17:15:00", "birth_years": [2019]},
    {"group_id": 2, "group_name": "Group 2016", "training_day": 2, "time_start": "18:00:00",
     "time_end": "19:15:00", "birth_years": [2016]},
    {"group_id": 3, "group_name": "Group 2017", "training_day": 3, "time_start": "17:00:00",
     "time_end": "18:15:00", "birth_years": [2017]},
]


@pytest.mark.parametrize("reply, expected", [
    # Names that merely start like an answer word are still a name.
    ("Здравствуйте, Оксана! Абонемент 28 000 тг", "Абонемент 28 000 тг"),
    ("Здравствуйте, Дана! Абонемент 28 000 тг", "Абонемент 28 000 тг"),
    ("Здравствуйте, Нетта! Абонемент 28 000 тг", "Абонемент 28 000 тг"),
    ("Здравствуйте, Анна-Мария! Абонемент 28 000 тг", "Абонемент 28 000 тг"),
    # Answer words in any case stay.
    ("Здравствуйте, Нет! Пробное бесплатно", "Нет! Пробное бесплатно"),
    ("Здравствуйте, ДА! Можно", "ДА! Можно"),
    ("Сәлеметсіз бе, Жоқ! Форма міндетті емес", "Жоқ! Форма міндетті емес"),
    ("Здравствуйте, Конечно! Приходите", "Конечно! Приходите"),
    ("Здравствуйте, Хорошо! Записал", "Хорошо! Записал"),
])
def test_strip_answer_word_guard_edges(reply, expected):
    assert strip_leading_greeting(reply) == expected


def test_summary_birth_year_range_lists_both_ends(monkeypatch):
    monkeypatch.setattr(trial.academy_repo, "get_groups_info", lambda bot_name, audience=None: _THREE)
    out = trial.format_week_schedule_summary("dopsy_fs_school", "ru", {2016, 2017})
    assert "Group 2016" in out and "Group 2017" in out and "Group 2019" not in out


def test_schedule_question_with_year_range_narrows(academy, monkeypatch):
    monkeypatch.setattr(message_handler.trial.academy_repo, "get_groups_info",
                        lambda bot_name, audience=None: _THREE)
    academy["intent"] = ("question_schedule", "ru")
    message_handler.handle_incoming_message(_text("Во сколько тренировки 2016-2017 г.р.?"))
    sent = academy["sent"][0]
    assert "Group 2016" in sent and "Group 2017" in sent and "Group 2019" not in sent
    assert academy["contexts"] == []


def test_schedule_repeat_within_24h_still_goes_to_llm(academy, monkeypatch):
    """The 24h change must not reopen the identical-reply handover inside the window."""
    monkeypatch.setattr(message_handler.trial.academy_repo, "get_groups_info",
                        lambda bot_name, audience=None: _GROUPS)
    academy["intent"] = ("question_schedule", "ru")
    academy["llm_reply"] = "Тренер уточнит время для вашей группы."
    message_handler.handle_incoming_message(_text("Во сколько тренировки?"))
    first = academy["sent"][0]
    academy["history"] = [{"role": "user", "content": "Во сколько тренировки?"},
                          {"role": "assistant", "content": first}]
    academy["last"] = now_almaty() - timedelta(hours=1)
    message_handler.handle_incoming_message(_text("Во сколько тренировки?"))
    assert academy["sent"][1] == "Тренер уточнит время для вашей группы."
    assert academy["paused"] == []


def test_schedule_after_24h_with_greeting_prefix_is_greeted_once(academy, monkeypatch):
    """Next day «Здравствуйте, во сколько тренировки?» → DB summary, no handover."""
    monkeypatch.setattr(message_handler.trial.academy_repo, "get_groups_info",
                        lambda bot_name, audience=None: _GROUPS)
    academy["intent"] = ("question_schedule", "ru")
    message_handler.handle_incoming_message(_text("Во сколько тренировки?"))
    first = academy["sent"][0]
    academy["history"] = [{"role": "user", "content": "Во сколько тренировки?"},
                          {"role": "assistant", "content": first}]
    academy["last"] = now_almaty() - timedelta(hours=30)
    message_handler.handle_incoming_message(_text("Здравствуйте, во сколько тренировки?"))
    assert "Group 2019-2020" in academy["sent"][1]
    assert academy["paused"] == [] and academy["contexts"] == []
