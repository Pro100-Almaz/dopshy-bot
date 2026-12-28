"""PostgreSQL integration — connection pool, schema init, booking CRUD."""

import json
import logging

import psycopg2
import psycopg2.extras
import psycopg2.pool

import config
from integrations.booking_service import _record_event, _record_status_change, _history_source
from integrations.repo.history_repo import _record_history
from integrations import test_context
from integrations.repo.utils import _conn, _ok, _err, normalize_phone

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------
_ACADEMY_DRAFT_FIELDS = {
    "trial_day", "start_time", "end_time", "notes", "group_id",
    "state", "language", "client_token", "phone", "child_name",
    "child_birth_year", "experience", "school_shift",
    "preferred_date", "preferred_weekday", "preferred_time_start",
    "preferred_time_end", "preferred_weekdays", "preferred_trainers",
    "audience", "group_type", "signup_for",
}

_ARENA_DRAFT_FIELDS = {
    "date", "time_start", "time_end", "field", "format",
    "players", "customer_name", "notes",
    "phone", "state", "client_token", "source",
}

draft_types = {"academy": _ACADEMY_DRAFT_FIELDS, "arena": _ARENA_DRAFT_FIELDS}


_DRAFTS_BY_BOTS = {
    "dopsy_bot": "arena",
    "dopsy_fs_school": "academy",
    "dopsy_boxing": "academy",
}


def create_draft(bot_name: str, chat_id: str, **fields) -> dict:
    """Create (or return existing) DRAFT booking/trial. Idempotent on client_token."""
    patch = {k: v for k, v in fields.items() if k in draft_types[_DRAFTS_BY_BOTS[bot_name]]}
    if "phone" in patch:
        patch["phone"] = normalize_phone(patch["phone"]) or None
    cols, vals = list(patch.keys()) + ["state"], list(patch.values()) + ["draft"]
    type_string = "booking" if bot_name == "dopsy_bot" else "trial"
    if type_string == "booking":
        cols.extend(["source"])
        vals.extend(["whatsapp"])
    # Agent-test console: every row this conversation creates is sandboxed.
    if test_context.is_test_mode():
        cols.append("is_test")
        vals.append(True)
    placeholders = ", ".join(["%s"] * len(vals))

    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            table_name = "bookings" if bot_name == "dopsy_bot" else "academy_trials"
            cur.execute(
                f"INSERT INTO {table_name} ({', '.join(cols)}) VALUES ({placeholders}) "
                f"ON CONFLICT (client_token) DO NOTHING RETURNING id",
                vals,
            )
            row = cur.fetchone()
            if row:
                object_id = row["id"]
                if type_string == "booking":
                    _record_event(cur, object_id, "draft_created", "whatsapp", chat_id)
                    _record_history(cur, object_id, "chatbot:Бот", key="booking_created")
            else:
                cur.execute(
                    f"SELECT id FROM {table_name} WHERE client_token = %s", (patch['client_token'],)
                )
                object_id = cur.fetchone()["id"]
    return _ok({f"{type_string}_id": object_id})


def update_draft(bot_name: str, object_id: int, state: str = 'draft', **patch) -> dict:
    """Patch a DRAFT booking's collected fields. Rejects if not in DRAFT."""
    fields = {k: v for k, v in patch.items() if k in draft_types[_DRAFTS_BY_BOTS[bot_name]]}
    if "phone" in fields:
        fields["phone"] = normalize_phone(fields["phone"]) or None
    if not fields:
        return _ok({"object_id": object_id})

    set_clause = ", ".join(f"{k} = %s" for k in fields) + ", updated_at = NOW()"
    vals = list(fields.values()) + [object_id]
    table_name = "bookings" if bot_name == "dopsy_bot" else "academy_trials"
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                f"UPDATE {table_name} SET {set_clause} "
                f"WHERE id = %s AND state = '{state}' RETURNING id",
                vals,
            )
            if cur.fetchone():

                # _record_event(cur, object_id, "draft_updated", "whatsapp")
                return _ok({"object_id": object_id})

            cur.execute(f"SELECT state FROM {table_name} WHERE id = {object_id}")
            row = cur.fetchone()
    if not row:
        return _err("NOT_FOUND", "Запись не найдена.")
    return _err("BOOKING_WRONG_STATE", "Эту запись уже нельзя изменить.")


def cancel_booking_trial(bot_name: str, object_id: int, actor_type: str = "chatbot:Бот",
                   actor_id: str | None = None, reason: str | None = None,
                   target_state: str = "cancelled", only_expired: bool = False) -> dict:
    """Cancel a booking (DRAFT or AWAITING_PAYMENT or CONFIRMED). Releases the slot
    and clears any conversation session still referencing it.

    `only_expired` (TTL sweeper): move the row only if it is STILL an
    awaiting_payment hold past reserved_until — a booking paid or confirmed
    after the sweeper read it must keep its slot."""
    table_name = "bookings" if bot_name == "dopsy_bot" else "academy_trials"
    cancelled = False
    row = None
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            extra = ""
            params = (object_id,)
            if bot_name == "dopsy_bot":
                extra = """
                    OR group_transition = (
                        SELECT group_transition
                        FROM bookings
                        WHERE id = %s
                    )
                """
                params = (object_id, object_id)
                # A closed booking (or the closed half of a day-crossing one,
                # which the 026 trigger would cancel along) keeps its money.
                cur.execute(f"SELECT closed_at FROM bookings WHERE (id = %s {extra}) FOR UPDATE", params)
                if any(r["closed_at"] is not None for r in cur.fetchall()):
                    return _err("BOOKING_CLOSED", "Бронь закрыта — сначала её должен открыть администратор.")
            if only_expired:
                # Row-locked, so a payment committing meanwhile is either
                # seen here (skip) or waits and then finds the row released.
                cur.execute(f"SELECT state, reserved_until < NOW() AS expired FROM {table_name} "
                            "WHERE id = %s FOR UPDATE", (object_id,))
            else:
                cur.execute(f"SELECT state FROM {table_name} WHERE id = %s", (object_id,))
            _prev = cur.fetchone()
            old_state = _prev["state"] if _prev else None
            if only_expired and not (old_state == "awaiting_payment" and _prev["expired"]):
                return _ok({"object_id": object_id, "cancelled": False},
                           message="Бронь уже не ожидает оплаты.")
            # The id/group_transition alternatives are bracketed as ONE term, so
            # the terminal-state guard covers both. Without the brackets AND
            # binds tighter than OR, `id = %s` matches on its own, and a second
            # cancel re-cancels a row that is already gone: another event, another
            # history line, another "your booking is cancelled" to the client —
            # and a cancelled booking silently re-stated as 'unpaid' by the TTL
            # sweeper, which passes its own target_state.
            # Academy trials have no events table: the reason lives on the row.
            reason_set = "" if bot_name == "dopsy_bot" else ", cancel_reason = %s"
            reason_param = () if bot_name == "dopsy_bot" else (reason,)
            cur.execute(
                f"UPDATE {table_name} SET state = %s, updated_at = NOW(){reason_set} "
                f"WHERE ((id = %s) {extra}) "
                "AND state NOT IN ('cancelled', 'failed', 'unpaid') RETURNING id",
                (target_state,) + reason_param + params,
            )
            if cur.fetchone():
                table_del = "trial_sessions"
                types_string = "trial"
                if bot_name == "dopsy_bot":
                    _record_event(cur, object_id, target_state, actor_type, actor_id, reason)
                    _record_status_change(cur, object_id, old_state, target_state,
                                          _history_source(actor_type, actor_id))
                    table_del = "booking_sessions"
                    types_string = "booking"

                cur.execute(
                    f"DELETE FROM {table_del} WHERE {types_string}_id = {object_id}"
                )
                cancelled = True
            else:
                cur.execute(f"SELECT state FROM {table_name} WHERE id = %s", (object_id,))
                row = cur.fetchone()

    if cancelled:
        if bot_name == "dopsy_bot":
            # AFTER commit: cancels any open ApiPay invoice covering this booking
            # (and re-issues for the rest of its batch), so the client can no
            # longer pay for a slot that was just released. Never raises.
            from integrations import apipay_service  # local import avoids import cycle
            apipay_service.on_bookings_cancelled(
                [object_id], reason=reason or target_state)
        # `cancelled` says this call is what moved the row, as opposed to
        # finding it already gone. Callers that notify the client key on it:
        # both branches answer ok, and a second DELETE must not send a second
        # "your booking is cancelled" message.
        return _ok({"object_id": object_id, "cancelled": True})
    if not row:
        return _err("NOT_FOUND", "Запись не найдена.")
    return _ok({"object_id": object_id, "cancelled": False},
               message="Запись уже была отменена.")


# ---------------------------------------------------------------------------
#  Booking/Trial sessions
# ---------------------------------------------------------------------------

def get_active_session(bot_name: str, chat_id: str) -> dict | None:
    """Return the active (non-expired) session for chat_id, or None."""
    type_string = "booking" if bot_name == "dopsy_bot" else "trial"

    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(f"""
                SELECT chat_id, state, params, {type_string}_id
                FROM {type_string}_sessions
                WHERE chat_id = %s AND expires_at > NOW()
            """, (chat_id,))
            row = cur.fetchone()
            return dict(row) if row else None


def upsert_session(
    bot_name: str,
    chat_id: str,
    state: str,
    params: dict,
    object_id: int | None = None,
) -> None:
    with _conn() as conn:
        with conn.cursor() as cur:
            table_name = "booking_sessions" if bot_name == "dopsy_bot" else "trial_sessions"
            id_object = "booking_id" if table_name == "booking_sessions" else "trial_id"

            cur.execute(f"""
                INSERT INTO {table_name} (chat_id, state, params, {id_object}, expires_at)
                VALUES (%s, %s, %s, %s, NOW() + make_interval(secs => %s))
                ON CONFLICT (chat_id) DO UPDATE SET
                    state      = EXCLUDED.state,
                    params     = EXCLUDED.params,
                    {id_object} = EXCLUDED.{id_object},
                    updated_at = NOW(),
                    expires_at = EXCLUDED.expires_at
            """, (chat_id, state, json.dumps(params, ensure_ascii=False, default=str),
                  object_id, config.BOOKING_SESSION_TTL))


def delete_session(bot_name: str, chat_id: str) -> None:
    table_name = "booking_sessions" if bot_name == "dopsy_bot" else "trial_sessions"
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(f"DELETE FROM {table_name} WHERE chat_id = %s", (chat_id,))


# ---------------------------------------------------------------------------
#  Webhook enabledness
# ---------------------------------------------------------------------------

def is_ycloud_enabled(bot_name: str = "arena") -> bool:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT is_enabled FROM ycloud_enabled WHERE bot_name = %s",
                (bot_name,),
            )
            row = cur.fetchone()
            return row["is_enabled"] if row else True


def set_ycloud_enabled(
    enabled: bool | None = None,
    actor: str = "",
    bot_name: str = "arena",
) -> bool:
    if enabled is None:
        value_expr, params = "NOT is_enabled", (actor,)
    else:
        value_expr, params = "%s", (enabled, actor)

    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                f"UPDATE ycloud_enabled SET is_enabled = {value_expr}, "
                f"updated_at = NOW(), updated_by = %s "
                f"WHERE bot_name = %s RETURNING is_enabled",
                (*params, bot_name),
            )
            row = cur.fetchone()

    if row is None:
        raise RuntimeError(
            f"ycloud_enabled has no row for bot_name={bot_name!r} — run migrations and seeds"
        )
    return row["is_enabled"]
