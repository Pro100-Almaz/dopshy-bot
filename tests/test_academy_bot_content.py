"""The panel's «Контент бота» (academy_bot_content) reaches the academy LLM."""
import pytest

from handlers import message_handler
from tests.test_academy_greeting_once import _text, academy  # noqa: F401 — fixture reuse

pytestmark = pytest.mark.no_db

_CONTENT = {
    "prices": {"full": "28 000 тг", "trial": "", "discounted": ""},
    "paymentDay": "",
    "kaspiLink": "",
    "adminPhone": "+7 777 000 00 00",
    "whatsappNumber": "+7 777 111 11 11",
    "faq": [
        {"id": "equipment", "topic": "Форма и снаряжение", "ru": "Не обязательна", "kz": "", "required": True},
        {"id": "coaches", "topic": "Кто тренеры", "ru": "", "kz": ""},
    ],
}


def test_bot_content_context_renders_only_filled_fields(monkeypatch):
    monkeypatch.setattr(message_handler.academy_repo, "get_bot_content", lambda group: _CONTENT)
    ctx = message_handler._bot_content_context("dopsy_fs_school")
    assert "28 000 тг" in ctx
    assert "Форма и снаряжение: Не обязательна" in ctx
    assert "Кто тренеры" not in ctx
    assert "Пробн" not in ctx
    assert "777" not in ctx


def test_bot_content_context_empty_defaults_give_nothing(monkeypatch):
    empty = {"prices": {"trial": "", "full": "", "discounted": ""}, "kaspiLink": "",
             "adminPhone": "", "whatsappNumber": "", "paymentDay": "", "faq": []}
    monkeypatch.setattr(message_handler.academy_repo, "get_bot_content", lambda group: empty)
    assert message_handler._bot_content_context("dopsy_boxing") == ""


def test_bot_content_uses_the_bots_group_type(monkeypatch):
    seen = []
    monkeypatch.setattr(message_handler.academy_repo, "get_bot_content", lambda group: seen.append(group) or {})
    message_handler._bot_content_context("dopsy_boxing")
    message_handler._bot_content_context("dopsy_fs_school")
    assert seen == ["boxing", "football"]


def test_bot_content_failure_does_not_break_reply(academy, monkeypatch):  # noqa: F811
    def boom(group):
        raise RuntimeError("db down")

    monkeypatch.setattr(message_handler.academy_repo, "get_bot_content", boom)
    academy["intent"] = ("question_price", "ru")
    message_handler.handle_incoming_message(_text("Сколько стоит?"))
    assert academy["contexts"] and academy["sent"] == ["LLM"]


def test_panel_content_reaches_llm_context(academy):  # noqa: F811
    academy["bot_content"] = _CONTENT
    academy["intent"] = ("question_price", "ru")
    message_handler.handle_incoming_message(_text("Сколько стоит?"))
    assert "28 000 тг" in academy["contexts"][0]
