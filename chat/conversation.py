"""
Persistent conversation history in SQLite — the store is the only truth.

There is no in-process cache: production runs `gunicorn --workers 2`, and a
per-process copy goes stale as soon as the other worker serves a turn (then
overwrites it on the next append). Every read hits SQLite; every append is a
read-modify-write inside BEGIN IMMEDIATE so two workers can't lose a turn.
"""

import json
import os
import sqlite3
from datetime import datetime
from typing import TypedDict
from zoneinfo import ZoneInfo

import config

_LOCAL_TZ = ZoneInfo(config.BOOKING_TIMEZONE)


def _local_now() -> str:
    """Current Asia/Almaty time as 'YYYY-MM-DD HH:MM:SS' (matches SQLite's format)."""
    return datetime.now(_LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S")


class Message(TypedDict):
    role: str       # "user" | "assistant"
    content: str


# ---------------------------------------------------------------------------
# DB bootstrap — runs once when the module is first imported
# ---------------------------------------------------------------------------

def _init_db() -> None:
    os.makedirs(os.path.dirname(os.path.abspath(config.CONVERSATION_DB_PATH)), exist_ok=True)
    with sqlite3.connect(config.CONVERSATION_DB_PATH) as conn:
        conn.execute("PRAGMA journal_mode=WAL")   # better concurrent-write performance
        conn.execute("""
            CREATE TABLE IF NOT EXISTS conversations (
                chat_id    TEXT PRIMARY KEY,
                messages   TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)


_init_db()


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _connect() -> sqlite3.Connection:
    # Autocommit mode: transactions are opened explicitly with BEGIN IMMEDIATE.
    return sqlite3.connect(config.CONVERSATION_DB_PATH, isolation_level=None, timeout=5)


def _save(conn: sqlite3.Connection, chat_id: str, messages: list[Message]) -> None:
    conn.execute(
        """
        INSERT INTO conversations (chat_id, messages, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(chat_id) DO UPDATE SET
            messages   = excluded.messages,
            updated_at = excluded.updated_at
        """,
        (chat_id, json.dumps(messages, ensure_ascii=False), _local_now()),
    )


def _read(conn: sqlite3.Connection, chat_id: str) -> list[Message]:
    row = conn.execute("SELECT messages FROM conversations WHERE chat_id = ?", (chat_id,)).fetchone()
    return json.loads(row[0]) if row else []


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def append_message(chat_id: str, role: str, content: str) -> None:
    """Append a message; read-modify-write under a write lock across processes."""
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        messages = _read(conn, chat_id)
        messages.append({"role": role, "content": content})
        _save(conn, chat_id, messages[-config.MAX_HISTORY_MESSAGES:])
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def get_history(chat_id: str) -> list[Message]:
    """Return the conversation history, straight from SQLite."""
    conn = _connect()
    try:
        return _read(conn, chat_id)
    finally:
        conn.close()


def clear_history(chat_id: str) -> None:
    """Delete all messages for a chat (e.g. user sends /reset). Bumps updated_at."""
    conn = _connect()
    try:
        _save(conn, chat_id, [])
    finally:
        conn.close()
    from integrations import platform_prefill
    platform_prefill.release_offer(chat_id)


def last_activity(chat_id: str) -> datetime | None:
    """When this chat last changed (Asia/Almaty), or None if it never existed.

    Survives clear_history, which bumps updated_at.
    """
    conn = _connect()
    try:
        row = conn.execute("SELECT updated_at FROM conversations WHERE chat_id = ?", (chat_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    return datetime.fromisoformat(row[0]).replace(tzinfo=_LOCAL_TZ)


def list_contacts(phone_number_id: str | None = None) -> list[dict]:
    """Return every conversation's raw chat_id and last-activity timestamp.

    chat_id is stored as "<phone_number_id>:<sender_phone>" (older rows may be a
    bare phone). Callers extract and normalize the sender phone themselves — this
    reader stays free of phone-format concerns so it has no cross-module deps.
    """
    with sqlite3.connect(config.CONVERSATION_DB_PATH) as conn:
        if phone_number_id:
            rows = conn.execute(
                "SELECT chat_id, updated_at FROM conversations WHERE chat_id LIKE ?",
                (f"{phone_number_id}:%",),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT chat_id, updated_at FROM conversations"
            ).fetchall()
    return [{"chat_id": r[0], "updated_at": r[1]} for r in rows]
