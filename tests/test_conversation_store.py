"""chat.conversation: the SQLite store is the only truth (gunicorn runs 2 workers)."""
import json
import sqlite3
import uuid
from datetime import timedelta

import pytest

import config
from chat import conversation
from utils import now_almaty

pytestmark = pytest.mark.no_db


def _chat() -> str:
    return f"test:{uuid.uuid4().hex}"


def test_append_does_not_overwrite_other_worker_write():
    chat = _chat()
    conversation.append_message(chat, "user", "u1")
    conversation.append_message(chat, "assistant", "a1")
    # Another worker wrote two more turns straight into SQLite.
    other = [{"role": "user", "content": c} if i % 2 == 0 else {"role": "assistant", "content": c}
             for i, c in enumerate(["u1", "a1", "u2", "a2"])]
    with sqlite3.connect(config.CONVERSATION_DB_PATH) as conn:
        conn.execute("UPDATE conversations SET messages = ? WHERE chat_id = ?",
                     (json.dumps(other), chat))

    conversation.append_message(chat, "user", "u3")

    assert [m["content"] for m in conversation.get_history(chat)] == ["u1", "a1", "u2", "a2", "u3"]


def test_last_activity_none_for_unknown_chat_and_recent_after_append():
    chat = _chat()
    assert conversation.last_activity(chat) is None
    conversation.append_message(chat, "user", "hi")
    assert abs(now_almaty() - conversation.last_activity(chat)) < timedelta(seconds=5)


def test_clear_history_keeps_last_activity():
    chat = _chat()
    conversation.append_message(chat, "user", "hi")
    conversation.clear_history(chat)
    assert conversation.get_history(chat) == []
    assert abs(now_almaty() - conversation.last_activity(chat)) < timedelta(seconds=5)


def test_history_trimmed_to_max():
    chat = _chat()
    for i in range(config.MAX_HISTORY_MESSAGES + 3):
        conversation.append_message(chat, "user", str(i))
    history = conversation.get_history(chat)
    assert len(history) == config.MAX_HISTORY_MESSAGES
    assert history[-1]["content"] == str(config.MAX_HISTORY_MESSAGES + 2)
