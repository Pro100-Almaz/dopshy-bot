"""Tester round 3: edges of 8cbfde1 (address strip only before «!», birth-year
narrowing of the week summary, «already sent → LLM» fallback).

strict xfail = a defect found this round, left for the implementer.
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

_TWO_YEARS = [
    {"group_id": 1, "group_name": "Group 2019", "training_day": 1, "time_start": "16:00:00",
     "time_end": "17:15:00", "birth_years": [2019]},
    {"group_id": 2, "group_name": "Group 2016", "training_day": 2, "time_start": "18:00:00",
     "time_end": "19:15:00", "birth_years": [2016]},
]


@pytest.mark.xfail(strict=True, reason="«, <Capitalised word>!» is taken for a name even when it is the answer")
@pytest.mark.parametrize("reply, expected", [
    ("Здравствуйте, Да! Можно прийти в субботу", "Да! Можно прийти в субботу"),
    ("Сәлеметсіз бе, Иә! Болады", "Иә! Болады"),
])
def test_strip_keeps_an_exclaimed_answer_word(reply, expected):
    assert strip_leading_greeting(reply) == expected


def test_strip_whole_reply_is_greeting_plus_name_falls_back_to_listening(academy):
    """«Здравствуйте, Айгерим!» alone within 24h → nothing left → the listening line, not ''."""
    academy["intent"] = ("other", "ru")
    academy["llm_reply"] = "Здравствуйте, Айгерим!"
    academy["last"] = now_almaty() - timedelta(hours=1)
    message_handler.handle_incoming_message(_text("Мен Айгеріммін"))
    assert len(academy["sent"]) == 1 and academy["sent"][0] in message_handler._LISTENING.values()


def test_kk_schedule_with_birth_year_is_narrowed_and_not_greeted(academy, monkeypatch):
    monkeypatch.setattr(message_handler.trial.academy_repo, "get_groups_info",
                        lambda bot_name, audience=None: _TWO_YEARS)
    academy["intent"] = ("question_schedule", "kk")
    academy["last"] = now_almaty() - timedelta(hours=1)
    message_handler.handle_incoming_message(_text("Сәлеметсіз бе, 2019 жылғы балаға қай уақытта?"))
    sent = academy["sent"][0]
    assert sent.startswith("Топтар кестесі")
    assert "Group 2019" in sent and "Group 2016" not in sent
    assert academy["paused"] == []


@pytest.mark.xfail(strict=True, reason="only the first birth year in the question is used")
def test_schedule_with_two_birth_years_lists_both(academy, monkeypatch):
    monkeypatch.setattr(message_handler.trial.academy_repo, "get_groups_info",
                        lambda bot_name, audience=None: _TWO_YEARS)
    academy["intent"] = ("question_schedule", "ru")
    message_handler.handle_incoming_message(_text("Во сколько тренировки для 2016 и 2019 года?"))
    sent = academy["sent"][0]
    assert "Group 2016" in sent and "Group 2019" in sent


def test_birth_year_without_a_group_goes_to_the_llm_without_db_times(academy, monkeypatch):
    """Pins current behaviour: no group for 2010 → the LLM answers with no
    schedule in its context (risk: invented times; see tester report)."""
    monkeypatch.setattr(message_handler.trial.academy_repo, "get_groups_info",
                        lambda bot_name, audience=None: _TWO_YEARS)
    academy["intent"] = ("question_schedule", "ru")
    message_handler.handle_incoming_message(_text("Во сколько тренировки для 2010 года?"))
    assert academy["contexts"], "the LLM answered"
    assert "Group 2019" not in academy["contexts"][0] and "16:00" not in academy["contexts"][0]


@pytest.mark.xfail(strict=True, reason="«already sent → LLM» ignores the 24h window: next day the DB answer is skipped")
def test_same_schedule_question_next_day_answers_from_db(academy, monkeypatch):
    monkeypatch.setattr(message_handler.trial.academy_repo, "get_groups_info",
                        lambda bot_name, audience=None: _GROUPS)
    academy["intent"] = ("question_schedule", "ru")
    academy["llm_reply"] = "LLM"
    message_handler.handle_incoming_message(_text("Во сколько тренировки?"))
    first = academy["sent"][0]
    academy["history"] = [{"role": "user", "content": "Во сколько тренировки?"},
                          {"role": "assistant", "content": first}]
    academy["last"] = now_almaty() - timedelta(hours=25)
    message_handler.handle_incoming_message(_text("Во сколько тренировки?"))
    assert academy["sent"][1].endswith(first.split("\n", 1)[1]) or "Group 2019-2020" in academy["sent"][1]
    assert academy["contexts"] == []
