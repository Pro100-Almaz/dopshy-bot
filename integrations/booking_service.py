"""Booking service layer — the only entry point for booking mutations.

Every function returns a typed result envelope:
    {"ok": bool, "code": str, "data": dict | None, "message": str}

`code` is machine-readable (see ERROR CODES below); `message` is the
human-friendly RU text the bot echoes to the user.

State machine: draft → [awaiting_consent →] awaiting_payment → confirmed
                            ├→ cancelled (user cancelled / consent declined)
                            ├→ unpaid    (TTL expired without payment)
                            └→ failed    (payment rejected)

Slot overlap is enforced by the `bookings_no_overlap` EXCLUDE constraint
(scoped to awaiting_consent + awaiting_payment + confirmed), not by application
checks. awaiting_consent is the ApiPay path's wait for offer consent — see
integrations/consent_flow.py.
"""

import json
import logging
import uuid
from decimal import Decimal, InvalidOperation
from datetime import datetime, time, timedelta

from utils import is_past_booking_time, normalize_end_time, round_time_to_half_hour

import psycopg2
import psycopg2.errors
import psycopg2.extras

import config
from handlers.payment.pricing import calculate_booking_price
from integrations.repo.utils import _conn, _err, _ok
from integrations.repo.history_repo import _record_history
from integrations.repo.utils import normalize_phone
from integrations.status_labels import STATES_RUSSIAN as _STATES_RUSSIAN

logger = logging.getLogger(__name__)


class DiscountError(Exception):
    """Expected discount validation failure that should roll back the booking."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _resolve_customer_id(cur, customer_id, phone: str | None,
                         customer_name: str | None = None) -> int:
    """Resolve or create the mandatory registered customer for a booking."""
    key = normalize_phone(phone)
    if customer_id == "":
        customer_id = None
    if customer_id is None:
        if not key:
            raise DiscountError("CUSTOMER_REQUIRED",
                                "Для брони обязателен customer_id или phone.")
        cur.execute(
            """INSERT INTO customers (name, phone, is_regular_customer)
               VALUES (%s, %s, FALSE)
               ON CONFLICT (phone) DO UPDATE SET
                   name = COALESCE(customers.name, EXCLUDED.name),
                   updated_at = NOW()
               RETURNING id""",
            ((customer_name or "").strip() or None, key),
        )
        return cur.fetchone()["id"]
    try:
        customer_id = int(customer_id)
    except (TypeError, ValueError):
        raise DiscountError("INVALID_CUSTOMER", "customer_id должен быть числом.")
    cur.execute("SELECT id, phone FROM customers WHERE id = %s", (customer_id,))
    row = cur.fetchone()
    if not row:
        raise DiscountError("CUSTOMER_NOT_FOUND", "Клиент не найден.")
    if key and row["phone"] != key:
        raise DiscountError("CUSTOMER_PHONE_MISMATCH",
                            "Номер брони не совпадает с номером клиента.")
    return row["id"]


def _take_discount(cur, discount_id: int, phone: str | None,
                   customer_id: int | None = None) -> Decimal:
    """Lock and consume one use, returning the fixed discount amount."""
    key = normalize_phone(phone)
    if not key:
        raise DiscountError("DISCOUNT_CUSTOMER_MISMATCH",
                            "Для применения скидки нужен номер клиента.")
    cur.execute(
        """SELECT d.discount_amount, d.status, d.is_active, d.usages_left,
                  d.customer_id,
                  c.phone AS customer_phone
             FROM discounts d
             JOIN customers c ON c.id = d.customer_id
            WHERE d.id = %s
            FOR UPDATE OF d""",
        (discount_id,),
    )
    row = cur.fetchone()
    if not row:
        raise DiscountError("DISCOUNT_NOT_FOUND", "Скидка не найдена.")
    if row["customer_phone"] != key:
        raise DiscountError("DISCOUNT_CUSTOMER_MISMATCH",
                            "Скидка принадлежит другому клиенту.")
    if customer_id is not None and row["customer_id"] != customer_id:
        raise DiscountError("DISCOUNT_CUSTOMER_MISMATCH",
                            "Скидка принадлежит другому клиенту.")
    if row["status"] != "approved" or not row["is_active"] or row["usages_left"] <= 0:
        raise DiscountError("DISCOUNT_UNAVAILABLE", "Скидка недоступна или закончилась.")
    cur.execute(
        """UPDATE discounts
              SET usages_left = usages_left - 1,
                  is_active = (usages_left - 1) > 0,
                  updated_at = NOW()
            WHERE id = %s""",
        (discount_id,),
    )
    return Decimal(row["discount_amount"])


def _return_discount_use(cur, discount_id: int) -> None:
    """Return a use when a manager removes/replaces a discount on a booking."""
    cur.execute(
        """UPDATE discounts
              SET usages_left = LEAST(usage_limit, usages_left + 1),
                  -- Reactivate only if it ran out of uses; keep a manager's deactivation.
                  is_active = (status = 'approved' AND (is_active OR usages_left = 0)),
                  updated_at = NOW()
            WHERE id = %s""",
        (discount_id,),
    )



# ---------------------------------------------------------------------------
# Result envelope
# ---------------------------------------------------------------------------

def _record_event(cur, booking_id: int, event: str, actor_type: str,
                  actor_id: str | None = None, note: str | None = None) -> None:
    cur.execute(
        "INSERT INTO booking_events (booking_id, event, actor_type, actor_id, note) "
        "VALUES (%s, %s, %s, %s, %s)",
        (booking_id, event, actor_type, actor_id, note),
    )


def _history_source(actor_type: str, actor_id: str | None = None) -> str:
    """booking_history.source: 'whatsapp' for the bot, else the manager id/email."""
    if actor_type == "chatbot:Бот":
        return "chatbot:Бот"
    return actor_id or actor_type


def _record_status_change(cur, booking_id: int, old_status, new_status,
                          source: str) -> None:
    """Log a booking status transition to booking_history (no-op if unchanged).

    Raw DB states are rendered via _STATES_RUSSIAN (uppercase RU labels).
    """
    if old_status is None or old_status == new_status:
        return
    _record_history(cur, booking_id, source, key="status_change",
                    old_status=_STATES_RUSSIAN.get(old_status, old_status),
                    new_status=_STATES_RUSSIAN.get(new_status, new_status))


# ---------------------------------------------------------------------------
# Service functions
# ---------------------------------------------------------------------------


def request_payment(booking_id: int, client_token: str,
                    on_reserved=None, target_state: str = "awaiting_payment",
                    ttl_seconds: int | None = None) -> dict:
    """Transition DRAFT → AWAITING_PAYMENT: reserve the slot and start the TTL.

    `target_state='awaiting_consent'` (ApiPay path) reserves the slot the same
    way but waits for offer consent first; `ttl_seconds` then is the consent
    window instead of PAYMENT_TTL_SECONDS.

    The EXCLUDE constraint atomically rejects a slot already held by another
    awaiting_payment/confirmed booking → SLOT_TAKEN.

    ``on_reserved(cur, booking_ids)`` runs inside this transaction once the slot
    is held, and whatever it returns is merged into the result. The bot uses it
    to queue an ApiPay invoice, so the reservation and the record of what the
    client owes are committed together — the send itself happens afterwards.

    TRANSITIVE BOOKING: if time_start > time_end (day transition, e.g. 23:00→01:00),
    the draft is split into two bookings linked by group_transition UUID:
      - first:  date, time_start → 23:59:59 (with reserved_until)
      - second: date+1, 00:00 → original time_end (NO reserved_until)
    Both are transitioned to awaiting_payment atomically.
    """
    try:
        with _conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    "SELECT id, state, date, time_start, time_end, field, format "
                    "FROM bookings WHERE id = %s AND client_token = %s FOR UPDATE",
                    (booking_id, client_token),
                )
                row = cur.fetchone()
                if not row:
                    return _err("NOT_FOUND", "Бронь не найдена.")
                if row["state"] in ("awaiting_payment", "awaiting_consent"):
                    return _ok({"booking_id": booking_id}, message="Бронь уже ожидает оплаты.")
                if row["state"] != "draft":
                    return _err("BOOKING_WRONG_STATE", "Эту бронь уже нельзя подтвердить.")
                if not (row["date"] and row["time_start"] and row["time_end"] and row["field"]):
                    return _err("INVALID_TIME", "Не все данные брони заполнены.")
                if is_past_booking_time(str(row["date"]), str(row["time_start"])[:5]):
                    return _err("TIME_IN_PAST", "Указанное время уже прошло.")

                # A midnight end-time (00:00) means "until end of day", not a
                # day transition. Pin it to 23:59:59 so it stays a single
                # booking instead of being split with a redundant 00:00→00:00
                # second half. (Interactive/LLM flows normalize this earlier;
                # this guards any draft that still reached here as 00:00.)
                if row["time_end"] == time(0, 0) and row["time_start"] != time(0, 0):
                    cur.execute(
                        "UPDATE bookings SET time_end = '23:59:59'::time WHERE id = %s",
                        (booking_id,),
                    )
                    row["time_end"] = time(23, 59, 59)

                # TRANSITIVE BOOKING: split if time_start > time_end (day transition)
                is_transitive = row["time_start"] > row["time_end"]
                if is_transitive:
                    group_transition = str(uuid.uuid4())
                    original_time_end = row["time_end"]
                    next_day = row["date"] + timedelta(days=1)

                    # Update first booking: end at 23:59:59, set group_transition
                    cur.execute(
                        "UPDATE bookings SET "
                        "  time_end = '23:59:59'::time, "
                        "  group_transition = %s "
                        "WHERE id = %s",
                        (group_transition, booking_id),
                    )

                    # Create second booking: 00:00 → original end, next day, NO reserved_until
                    cur.execute(
                        "INSERT INTO bookings "
                        "  (phone, customer_name, date, time_start, time_end, field, format, "
                        "   players, notes, state, source, client_token, group_transition, is_test) "
                        "SELECT phone, customer_name, %s, '00:00'::time, %s::time, "
                        "  field, format, players, notes, 'draft', source, gen_random_uuid(), %s, "
                        "  is_test "
                        "FROM bookings WHERE id = %s",
                        (str(next_day), str(original_time_end)[:5], group_transition, booking_id),
                    )

                # Compute time-of-day prices in Python
                fmt = row["format"]
                if is_transitive:
                    price_first = calculate_booking_price(
                        fmt, row["date"], row["time_start"], "23:59:59")
                    price_second = calculate_booking_price(
                        fmt, row["date"] + timedelta(days=1), "00:00",
                        str(original_time_end)[:5])
                else:
                    price_first = calculate_booking_price(
                        fmt, row["date"], row["time_start"], row["time_end"])
                    price_second = price_first  # unused, only 1 row matched

                # Transition to awaiting_payment — handles both normal and transitive
                cur.execute(
                    "UPDATE bookings SET "
                    "  state = %s, "
                    "  reserved_until = CASE "
                    "    WHEN id = %s THEN NOW() + make_interval(secs => %s) "
                    "    ELSE reserved_until "
                    "  END, "
                    "  start_at = (date + time_start) AT TIME ZONE %s, "
                    "  end_at   = (date + time_end)   AT TIME ZONE %s, "
                    "  price_total = CASE WHEN id = %s THEN %s ELSE %s END, "
                    "  updated_at = NOW() "
                    "WHERE id = %s OR group_transition = (SELECT group_transition FROM bookings WHERE id = %s)",
                    (target_state, booking_id, ttl_seconds or config.PAYMENT_TTL_SECONDS,
                     config.BOOKING_TIMEZONE,
                     config.BOOKING_TIMEZONE, booking_id, price_first, price_second,
                     booking_id, booking_id),
                )
                _record_event(cur, booking_id,
                              "payment_requested" if target_state == "awaiting_payment"
                              else "slot_reserved", "whatsapp")
                _record_status_change(cur, booking_id, row["state"],
                                      target_state, "chatbot:Бот")
                cur.execute("SELECT reserved_until FROM bookings WHERE id = %s", (booking_id,))
                reserved_until = cur.fetchone()["reserved_until"]

                hook_data = {}
                if on_reserved is not None:
                    # Both halves of a day-crossing booking, so an invoice
                    # covers the whole slot the client actually reserved.
                    cur.execute(
                        "SELECT id FROM bookings "
                        " WHERE id = %s OR (group_transition IS NOT NULL "
                        "   AND group_transition = (SELECT group_transition FROM bookings "
                        "                            WHERE id = %s)) "
                        " ORDER BY id",
                        (booking_id, booking_id),
                    )
                    covered = [r["id"] for r in cur.fetchall()]
                    hook_data = on_reserved(cur, covered) or {}
    except psycopg2.errors.ExclusionViolation:
        logger.info("[BOOKING_SERVICE] request_payment id=%d — slot taken (exclusion)", booking_id)
        return _err("SLOT_TAKEN", "К сожалению, этот слот только что заняли.")

    return _ok({"booking_id": booking_id, "reserved_until": reserved_until,
                **hook_data})


def get_payments() -> list[dict]:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT * FROM payments WHERE status = 'accepted'",
            )
            return [dict(r) for r in cur.fetchall()]


def cancel_all_bookings(booking_id: int, actor_type: str = "chatbot:Бот",
                   actor_id: str | None = None, reason: str | None = None) -> dict:
    """Cancel a booking (DRAFT or AWAITING_PAYMENT or CONFIRMED). Releases the slot
    and clears any conversation session still referencing it."""
    cancelled_ids: list[int] = []
    row = None
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT state, date, customer_name, phone, closed_at FROM bookings WHERE id = %s FOR UPDATE",
                (booking_id,),
            )
            _prev = cur.fetchone()
            # The target and its day-crossing partner: the 026 trigger moves both,
            # so either one closed refuses the call (as cancel_booking_trial does).
            # Lock both halves unconditionally, then check: locking only closed
            # rows let a partner close in between and still be cancelled.
            cur.execute(
                "SELECT closed_at FROM bookings WHERE id = %s OR (group_transition IS NOT NULL AND "
                "group_transition = (SELECT group_transition FROM bookings WHERE id = %s)) ORDER BY id FOR UPDATE",
                (booking_id, booking_id),
            )
            if any(r["closed_at"] for r in cur.fetchall()):
                return _err("BOOKING_CLOSED", "Бронь закрыта — сначала её должен открыть администратор.")
            cur.execute(
                "UPDATE bookings SET state = 'cancelled', updated_at = NOW() FROM bookings "
                "target WHERE target.id = %s AND "
                "(bookings.id = target.id "
                "OR bookings.group_repetition = target.group_repetition "
                "OR bookings.group_transition = target.group_transition) "
                "AND bookings.date >= target.date AND bookings.state NOT IN ('cancelled', 'failed', 'unpaid') "
                # Closed rows keep their money — and so does a closed half the
                # 026 trigger would cancel along with its open partner.
                "AND bookings.closed_at IS NULL AND NOT EXISTS (SELECT 1 FROM bookings p "
                "WHERE p.group_transition = bookings.group_transition AND p.closed_at IS NOT NULL) "
                "RETURNING bookings.id",
                (booking_id,),
            )
            cancelled_ids = [r["id"] for r in cur.fetchall()]
            if cancelled_ids:
                # Audit on a row this call really cancelled: the target, else the
                # first later occurrence (target already cancelled earlier).
                anchor = booking_id if booking_id in cancelled_ids else min(cancelled_ids)
                _record_event(cur, anchor, "cancelled", actor_type, actor_id, reason)
                _record_history(
                    cur, anchor, _history_source(actor_type, actor_id),
                    key="cancel_all_bookings",
                    date=_prev["date"] if _prev else "",
                    customer_name=(_prev["customer_name"] if _prev else "") or "",
                    customer_phone=(_prev["phone"] if _prev else "") or "",
                )
                cur.execute(
                    "DELETE FROM booking_sessions WHERE booking_id = %s", (booking_id,)
                )
            else:
                cur.execute("SELECT state FROM bookings WHERE id = %s", (booking_id,))
                row = cur.fetchone()

    if cancelled_ids:
        # AFTER commit — see cancel_booking_trial. Never raises.
        from integrations import apipay_service  # local import avoids import cycle
        apipay_service.on_bookings_cancelled(cancelled_ids, reason=reason or "cancelled")
        # `cancelled_ids` is every occurrence this call took down, so a caller
        # notifying the client can list the dates instead of saying "some of
        # your bookings"; empty means the series was already cancelled and no
        # message is owed.
        return _ok({"booking_id": booking_id, "cancelled_ids": cancelled_ids})
    if not row:
        return _err("NOT_FOUND", "Бронь не найдена.")
    return _ok({"booking_id": booking_id, "cancelled_ids": []},
               message="Бронь уже была отменена.")


# Fields a client may patch via the self-service edit flow.
_CLIENT_EDIT_FIELDS = {"date", "time_start", "time_end", "field", "players", "customer_name"}
# Edits closer than this to start_at must go through a manager.
_CLIENT_EDIT_WINDOW_HOURS = 48


def client_edit_booking(booking_id: int, actor_id: str | None = None, **patch) -> dict:
    """Client self-service edit of a future awaiting_payment / confirmed booking.

    Implemented as cancel-old + insert-new in one transaction so the existing
    `bookings_no_overlap` EXCLUDE constraint catches slot clashes atomically.

    TRANSITIVE BOOKING: if the booking is part of a transitive pair (group_transition),
    both bookings are cancelled and new ones are created. The logical time range is
    reconstructed from first.time_start + second.time_end. If the new range is also
    transitive, two new bookings are created; otherwise a single one.

    Rules:
      - state ∈ {awaiting_payment, confirmed}                  → else INVALID_STATE
      - start_at > NOW() + 48 hours                            → else EDIT_WINDOW_CLOSED
      - predecessor_booking_id IS NULL on the source row       → else ALREADY_EDITED
      - At least one field in `patch` actually changes a value → else NO_CHANGE
      - New (field, time-range) doesn't clash with another     → else SLOT_TAKEN

    On success: old row(s) → state=cancelled + client_edited_at=NOW();
    new row(s) → state preserved from old (so paid bookings stay paid),
    predecessor_booking_id = old.id, payment rows re-pointed to the new id,
    price_total recomputed from the new (field × duration).
    """
    diff = {k: v for k, v in patch.items() if k in _CLIENT_EDIT_FIELDS and v is not None}
    if not diff:
        return _err("NO_CHANGE", "Не указано, что именно изменить.")

    try:
        with _conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    "SELECT id, phone, date, time_start, time_end, field, format, "
                    "       players, customer_name, notes, state, price_total, "
                    "       reserved_until, source, predecessor_booking_id, start_at, "
                    "       group_transition, is_test, "
                    "       start_at > NOW() + make_interval(hours => %s) AS in_window "
                    "FROM bookings WHERE id = %s FOR UPDATE",
                    (_CLIENT_EDIT_WINDOW_HOURS, booking_id),
                )
                row = cur.fetchone()
                if not row:
                    return _err("NOT_FOUND", "Бронь не найдена.")
                if row["state"] not in ("awaiting_payment", "confirmed"):
                    return _err("INVALID_STATE", "Эту бронь уже нельзя изменить.")
                if not row["in_window"]:
                    return _err(
                        "EDIT_WINDOW_CLOSED",
                        "До игры меньше 48 часов — изменить может только администратор.",
                    )
                if row["predecessor_booking_id"] is not None:
                    return _err(
                        "ALREADY_EDITED",
                        "Эту бронь уже один раз меняли. Следующее изменение — через администратора.",
                    )

                # TRANSITIVE BOOKING: if part of a pair, find the partner
                # and reconstruct the logical time range
                paired_row = None
                logical_time_end = str(row["time_end"])[:5]
                if row["group_transition"]:
                    cur.execute(
                        "SELECT id, date, time_start, time_end FROM bookings "
                        "WHERE group_transition = %s AND id != %s FOR UPDATE",
                        (row["group_transition"], booking_id),
                    )
                    paired_row = cur.fetchone()
                    if paired_row:
                        # Second booking (later date) has the actual end time
                        if row["date"] <= paired_row["date"]:
                            logical_time_end = str(paired_row["time_end"])[:5]
                        else:
                            logical_time_end = str(row["time_end"])[:5]

                # Merge the diff onto the current row to compute the new slot.
                new_date    = diff.get("date",          str(row["date"]))
                new_ts      = diff.get("time_start",    str(row["time_start"])[:5])
                # TRANSITIVE BOOKING: use logical end time (from second booking) as the base
                new_te      = diff.get("time_end",      logical_time_end)
                # A midnight end (00:00) means "until end of day" → keep it a
                # single booking ending 23:59, not a day-crossing pair.
                new_te      = normalize_end_time(new_ts, new_te)
                new_field   = int(diff.get("field",     row["field"]))
                new_players = diff.get("players",       row["players"])
                new_name    = diff.get("customer_name", row["customer_name"])

                if is_past_booking_time(new_date, new_ts):
                    return _err("TIME_IN_PAST", "Указанное время уже прошло.")

                old_snap = {
                    "date":          str(row["date"]),
                    "time_start":    str(row["time_start"])[:5],
                    "time_end":      logical_time_end,
                    "field":         row["field"],
                    "players":       row["players"],
                    "customer_name": row["customer_name"],
                }
                new_snap = {
                    "date":          new_date,
                    "time_start":    new_ts,
                    "time_end":      new_te,
                    "field":         new_field,
                    "players":       new_players,
                    "customer_name": new_name,
                }
                if old_snap == new_snap:
                    return _err("NO_CHANGE", "Детали брони не изменились.")

                # Format lookup for the (possibly new) field.
                conf = next((f for f in config.BOOKING_FIELDS if f["id"] == new_field), None)
                new_format = conf["format"] if conf else row["format"]

                # 1) Cancel old booking(s). Drops them out of the EXCLUDE
                #    constraint's WHERE clause so new INSERTs can take the same slot.
                if paired_row:
                    # TRANSITIVE BOOKING: cancel both halves
                    cur.execute(
                        "UPDATE bookings SET state = 'cancelled', "
                        "  client_edited_at = NOW(), updated_at = NOW() "
                        "WHERE group_transition = %s",
                        (row["group_transition"],),
                    )
                else:
                    cur.execute(
                        "UPDATE bookings SET state = 'cancelled', "
                        "  client_edited_at = NOW(), updated_at = NOW() "
                        "WHERE id = %s",
                        (booking_id,),
                    )
                _record_event(
                    cur, booking_id, "client_edit_cancelled", "whatsapp", actor_id,
                    note=json.dumps({"from": old_snap, "to": new_snap},
                                    ensure_ascii=False, default=str),
                )
                _record_status_change(cur, booking_id, row["state"], "cancelled",
                                      "chatbot:Бот")

                # 2) Insert new booking(s) with state preserved.
                # TRANSITIVE BOOKING: if new range crosses midnight, create two bookings
                new_is_transitive = new_ts > new_te

                if new_is_transitive:
                    new_group_transition = str(uuid.uuid4())
                    next_day = str(datetime.strptime(new_date, "%Y-%m-%d").date() + timedelta(days=1))
                    price_first = calculate_booking_price(new_format, new_date, new_ts, "23:59:59")
                    price_second = calculate_booking_price(new_format, next_day, "00:00", new_te)

                    # First booking: date, time_start → 23:59:59 (with reserved_until)
                    cur.execute(
                        "INSERT INTO bookings "
                        "  (phone, customer_name, date, time_start, time_end, field, format, "
                        "   players, notes, state, source, client_token, predecessor_booking_id, "
                        "   reserved_until, start_at, end_at, price_total, group_transition, is_test) "
                        "VALUES "
                        "  (%s, %s, %s::date, %s::time, '23:59:59'::time, %s, %s, "
                        "   %s, %s, %s, %s, gen_random_uuid(), %s, "
                        "   %s, "
                        "   (%s::date + %s::time) AT TIME ZONE %s, "
                        "   (%s::date + '23:59:59'::time) AT TIME ZONE %s, "
                        "   %s, %s, %s) "
                        "RETURNING id",
                        (row["phone"], new_name, new_date, new_ts,
                         new_field, new_format,
                         new_players, row["notes"], row["state"], row["source"], booking_id,
                         row["reserved_until"],
                         new_date, new_ts, config.BOOKING_TIMEZONE,
                         new_date, config.BOOKING_TIMEZONE,
                         price_first, new_group_transition, row["is_test"]),
                    )
                    new_id = cur.fetchone()["id"]

                    # Second booking: date+1, 00:00 → time_end (NO reserved_until)
                    cur.execute(
                        "INSERT INTO bookings "
                        "  (phone, customer_name, date, time_start, time_end, field, format, "
                        "   players, notes, state, source, client_token, "
                        "   start_at, end_at, price_total, group_transition, is_test) "
                        "VALUES "
                        "  (%s, %s, %s::date, '00:00'::time, %s::time, %s, %s, "
                        "   %s, %s, %s, %s, gen_random_uuid(), "
                        "   (%s::date + '00:00'::time) AT TIME ZONE %s, "
                        "   (%s::date + %s::time) AT TIME ZONE %s, "
                        "   %s, %s, %s) "
                        "RETURNING id",
                        (row["phone"], new_name, next_day, new_te,
                         new_field, new_format,
                         new_players, row["notes"], row["state"], row["source"],
                         next_day, config.BOOKING_TIMEZONE,
                         next_day, new_te, config.BOOKING_TIMEZONE,
                         price_second, new_group_transition, row["is_test"]),
                    )
                else:
                    # Non-transitive: single new booking
                    price_new = calculate_booking_price(new_format, new_date, new_ts, new_te)
                    cur.execute(
                        "INSERT INTO bookings "
                        "  (phone, customer_name, date, time_start, time_end, field, format, "
                        "   players, notes, state, source, client_token, predecessor_booking_id, "
                        "   reserved_until, start_at, end_at, price_total, is_test) "
                        "VALUES "
                        "  (%s, %s, %s::date, %s::time, %s::time, %s, %s, "
                        "   %s, %s, %s, %s, gen_random_uuid(), %s, "
                        "   %s, "
                        "   (%s::date + %s::time) AT TIME ZONE %s, "
                        "   (%s::date + %s::time) AT TIME ZONE %s, "
                        "   %s, %s) "
                        "RETURNING id",
                        (row["phone"], new_name, new_date, new_ts, new_te,
                         new_field, new_format,
                         new_players, row["notes"], row["state"], row["source"], booking_id,
                         row["reserved_until"],
                         new_date, new_ts, config.BOOKING_TIMEZONE,
                         new_date, new_te, config.BOOKING_TIMEZONE,
                         price_new, row["is_test"]),
                    )
                    new_id = cur.fetchone()["id"]

                _record_event(
                    cur, new_id, "client_edited", "whatsapp", actor_id,
                    note=json.dumps({"from": old_snap, "to": new_snap,
                                     "predecessor_id": booking_id},
                                    ensure_ascii=False, default=str),
                )

                # 3) Re-point payment rows onto the new primary booking
                cur.execute(
                    "UPDATE payments SET booking_id = %s WHERE booking_id = %s",
                    (new_id, booking_id),
                )
                # TRANSITIVE BOOKING: also re-point payments from the paired booking
                if paired_row:
                    cur.execute(
                        "UPDATE payments SET booking_id = %s WHERE booking_id = %s",
                        (new_id, paired_row["id"]),
                    )

                cur.execute(
                    "SELECT id, phone, customer_name, date, time_start, time_end, "
                    "       field, format, players, state, price_total "
                    "FROM bookings WHERE id = %s",
                    (new_id,),
                )
                new_booking = dict(cur.fetchone())
                # TRANSITIVE BOOKING: show logical end time in the response, not 23:59:59
                if new_is_transitive:
                    new_booking["time_end"] = new_te

    except psycopg2.errors.ExclusionViolation:
        logger.info("[BOOKING_SERVICE] client_edit_booking id=%d — new slot taken", booking_id)
        return _err("SLOT_TAKEN", "Это время уже занято — выберите другое.")

    return _ok({
        "booking_id":     new_id,
        "predecessor_id": booking_id,
        "from":           old_snap,
        "to":             new_snap,
        "new_booking":    new_booking,
    })


_MANAGER_PATCH_FIELDS = {"customer_name", "phone", "notes", "price_total", "state", "source", "paid_kaspi_qr", "paid_cash", "paid_avans"}
_MANAGER_SLOT_FIELDS = ("field", "date", "time_start", "time_end")

# FS Dopsy rows (club's own use, ТЗ item 2): money and the system customer are
# fixed; edit forms resend them, so they are dropped rather than refused.
_FS_DOPSY_LOCKED_FIELDS = {"customer_name", "phone", "price_total", "paid_kaspi_qr", "paid_cash", "paid_avans"}
_FS_DOPSY_STATES = {"confirmed", "cancelled"}

# Manager-editable payment-amount columns → their history template key.
_PAYMENT_HISTORY_KEYS = {
    "paid_avans":    "manager_avans_change",
    "paid_kaspi_qr": "manager_kaspi_qr_change",
    "paid_cash":     "manager_cash_change",
}


def _to_decimal(v) -> Decimal:
    """Coerce a money value (Decimal/int/float/str/None) to Decimal for comparison."""
    return Decimal(str(v)) if v is not None else Decimal(0)


def _fmt_amount(v) -> str:
    """Money value for history text: plain digits, trailing .00 dropped."""
    d = _to_decimal(v)
    d = d.to_integral_value() if d == d.to_integral_value() else d.normalize()
    return f"{d:f}"


def _discount_edit_gross(fields: dict, recomputed_gross: Decimal | None,
                         old: dict) -> Decimal:
    """Return the undiscounted price to use while changing a discount.

    A slot edit and a first-time discount assignment can happen in the same
    request. In that case ``price_before_discount`` is still null on the old
    row, so the newly calculated slot price is the authoritative gross value.
    """
    if "price_total" in fields:
        candidate = fields["price_total"]
    elif recomputed_gross is not None:
        candidate = recomputed_gross
    elif old.get("price_before_discount") is not None:
        candidate = old["price_before_discount"]
    else:
        try:
            candidate = (
                Decimal(str(old.get("price_total") or 0))
                + Decimal(str(old.get("discount_amount") or 0))
            )
        except (InvalidOperation, TypeError, ValueError):
            raise DiscountError("INVALID_PRICE", "Некорректная стоимость брони.")

    try:
        gross = Decimal(str(candidate))
    except (InvalidOperation, TypeError, ValueError):
        raise DiscountError("INVALID_PRICE", "Некорректная стоимость брони.")
    if not gross.is_finite() or gross < 0:
        raise DiscountError("INVALID_PRICE", "Стоимость брони не может быть отрицательной.")
    return gross


# A closed booking (closed_at) refuses changes to these; notes/customer pass.
_CLOSED_LOCKED_FIELDS = {"price_total", "paid_cash", "paid_kaspi_qr", "paid_avans", "state"}


def _same_value(key: str, old, new) -> bool:
    """Is a PATCH value the one the row already has (an edit form's resend)?"""
    if key in ("price_total", "paid_cash", "paid_kaspi_qr", "paid_avans"):
        try:
            return _to_decimal(old) == _to_decimal(new if new != "" else None)
        except (InvalidOperation, TypeError, ValueError):
            return False
    if key in ("field", "discount_id"):
        old = None if old in (None, "") else str(int(old))
        try:
            new = None if new in (None, "") else str(int(new))
        except (TypeError, ValueError):
            return False
        return old == new
    if key in ("time_start", "time_end"):
        return str(old)[:5] == str(new)[:5]
    return str(old) == str(new)


def _is_fs_dopsy(booking_id: int) -> bool:
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT is_fs_dopsy FROM bookings WHERE id = %s", (booking_id,))
            row = cur.fetchone()
    return bool(row and row[0])


def manager_update_booking(booking_id: int, actor_id: str | None = None, **fields) -> dict:
    """Manager edit of free-edit fields (customer_name, notes, price_total, state, …)
    and slot fields (field, date, time_start, time_end).

    Rescheduling (any slot field) recomputes start_at/end_at from the effective
    new-or-existing values so the bookings_no_overlap EXCLUDE constraint stays
    consistent; a clashing slot returns SLOT_TAKEN. `end_date` is not a
    single-booking column and is ignored here (it only affects repeat generation
    at create time).

    time_start/time_end are rounded to the nearest half hour (e.g. 13:07 ->
    13:00) before anything else runs, since the board only ever books
    half-hour slots. Rescheduling (field/date/time_start/time_end) also
    recomputes price_total from the effective new-or-existing slot, unless
    the caller explicitly passes their own price_total.
    """
    if fields.get("time_start") is not None:
        fields["time_start"] = round_time_to_half_hour(fields["time_start"])
    if fields.get("time_end") is not None:
        fields["time_end"] = round_time_to_half_hour(fields["time_end"])

    patch = {k: v for k, v in fields.items() if k in _MANAGER_PATCH_FIELDS}
    if "phone" in patch:
        patch["phone"] = normalize_phone(patch["phone"]) or None
    discount_requested = "discount_id" in fields
    customer_requested = "customer_id" in fields
    if (_FS_DOPSY_LOCKED_FIELDS & patch.keys() or "state" in patch or discount_requested
            or customer_requested) and _is_fs_dopsy(booking_id):
        if patch.get("state", "confirmed") not in _FS_DOPSY_STATES:
            return _err("FS_DOPSY_LOCKED", "Бронь FS Dopsy можно только отменить.")
        for k in _FS_DOPSY_LOCKED_FIELDS:
            patch.pop(k, None)
        discount_requested = customer_requested = False
    slot = {k: fields[k] for k in _MANAGER_SLOT_FIELDS if k in fields}
    if not patch and not slot and not discount_requested and not customer_requested:
        return _ok({"booking_id": booking_id})

    # Reject unknown field numbers up front: an invalid field would otherwise
    # commit to the DB and then crash the downstream sheet sync (KeyError).
    if slot.get("field") is not None:
        valid_fields = {int(f["id"]) for f in config.BOOKING_FIELDS}
        if int(slot["field"]) not in valid_fields:
            return _err("INVALID_FIELD", "Такого поля не существует.")

    # Columns whose before-values we need: history (state + payments), and —
    # when the slot changes without an explicit price override — the
    # unchanged slot fields, to price the effective (new-or-existing) range.
    recompute_price = bool(slot) and "price_total" not in patch
    recomputed_gross: Decimal | None = None
    history_cols = (["state"] if "state" in patch else []) + \
                   [f for f in _PAYMENT_HISTORY_KEYS if f in patch]
    # closed_at always, under the row lock: a PATCH racing a close must see it.
    select_cols = set(history_cols) | {"closed_at", "group_transition"}
    select_cols |= (_CLOSED_LOCKED_FIELDS & patch.keys()) | slot.keys()
    if discount_requested:
        select_cols.add("discount_id")
    if recompute_price:
        select_cols |= {"date", "time_start", "time_end", "field"}
    if discount_requested or customer_requested or recompute_price or "phone" in patch:
        select_cols |= {"discount_id", "discount_amount", "price_before_discount",
                        "price_total", "phone", "customer_id", "customer_name"}

    try:
        with _conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    f"SELECT {', '.join(sorted(select_cols))} FROM bookings WHERE id = %s FOR UPDATE",
                    (booking_id,),
                )
                _prev = cur.fetchone()
                old = dict(_prev) if _prev else {}
                if not old:
                    return _err("NOT_FOUND", "Бронь не найдена.")

                if old["closed_at"] is not None:
                    # A closed booking keeps its money, status and slot. Edit
                    # forms resend every field, so unchanged values are dropped.
                    for k in list((_CLOSED_LOCKED_FIELDS & patch.keys()) | slot.keys()):
                        new_v = patch[k] if k in patch else slot[k]
                        if not _same_value(k, old.get(k), new_v):
                            return _err("BOOKING_CLOSED", "Бронь закрыта — сначала её должен открыть администратор.")
                        patch.pop(k, None)
                        slot.pop(k, None)
                    if discount_requested:
                        if not _same_value("discount_id", old.get("discount_id"), fields.get("discount_id")):
                            return _err("BOOKING_CLOSED", "Бронь закрыта — сначала её должен открыть администратор.")
                        discount_requested = False
                    recompute_price = bool(slot) and "price_total" not in patch

                moves_partner = ("state" in patch and not _same_value("state", old.get("state"), patch["state"])) \
                    or any(not _same_value(k, old.get(k), v) for k, v in slot.items())
                if old["group_transition"] and moves_partner:
                    # The 026 trigger copies state/field to the other half of a
                    # day-crossing booking: a closed half must not move with it.
                    cur.execute("SELECT closed_at FROM bookings WHERE group_transition = %s AND id != %s "
                                "FOR UPDATE", (old["group_transition"], booking_id))
                    if any(r["closed_at"] is not None for r in cur.fetchall()):
                        return _err("BOOKING_CLOSED",
                                    "Вторая часть брони закрыта — сначала её должен открыть администратор.")

                if recompute_price and old:
                    eff_field = int(slot.get("field", old["field"]))
                    conf = next((f for f in config.BOOKING_FIELDS if f["id"] == eff_field), None)
                    if conf:
                        eff_date = str(slot.get("date", old["date"]))
                        eff_ts = str(slot.get("time_start", str(old["time_start"])[:5]))[:5]
                        eff_te = str(slot.get("time_end", str(old["time_end"])[:5]))[:5]
                        recomputed_gross = Decimal(str(calculate_booking_price(
                            conf["format"], eff_date, eff_ts, eff_te
                        )))
                        patch["price_before_discount"] = (
                            recomputed_gross if old.get("discount_id") else None
                        )
                        patch["price_total"] = max(
                            Decimal(0), recomputed_gross - Decimal(old.get("discount_amount") or 0)
                        )

                if customer_requested or "phone" in patch:
                    patch["customer_id"] = _resolve_customer_id(
                        cur,
                        fields.get("customer_id") if customer_requested else None,
                        patch.get("phone", old.get("phone")),
                        patch.get("customer_name", old.get("customer_name")),
                    )

                if discount_requested and old:
                    old_discount_id = old.get("discount_id")
                    new_discount_id = fields.get("discount_id")
                    if new_discount_id == "":
                        new_discount_id = None
                    if new_discount_id is not None:
                        try:
                            new_discount_id = int(new_discount_id)
                        except (TypeError, ValueError):
                            raise DiscountError("INVALID_DISCOUNT", "discount_id должен быть числом.")
                    if new_discount_id != old_discount_id:
                        gross = _discount_edit_gross(fields, recomputed_gross, old)
                        if old_discount_id:
                            _return_discount_use(cur, old_discount_id)
                        if new_discount_id:
                            discount_amount = _take_discount(
                                cur, new_discount_id,
                                patch.get("phone", old.get("phone")),
                                patch.get("customer_id", old.get("customer_id")),
                            )
                            patch.update({
                                "discount_id": new_discount_id,
                                "discount_amount": discount_amount,
                                "price_before_discount": gross,
                                "price_total": max(Decimal(0), gross - discount_amount),
                            })
                        else:
                            patch.update({
                                "discount_id": None,
                                "discount_amount": Decimal(0),
                                "price_before_discount": None,
                                "price_total": gross,
                            })

                effective_discount_id = patch.get("discount_id", old.get("discount_id"))
                if ("phone" in patch or customer_requested) and effective_discount_id:
                    cur.execute(
                        """SELECT d.customer_id, c.phone
                             FROM discounts d JOIN customers c ON c.id = d.customer_id
                            WHERE d.id = %s""",
                        (effective_discount_id,),
                    )
                    owner = cur.fetchone()
                    effective_phone = patch.get("phone", old.get("phone"))
                    effective_customer = patch.get("customer_id", old.get("customer_id"))
                    if (not owner or owner["phone"] != effective_phone or
                            (effective_customer is not None and
                             owner["customer_id"] != effective_customer)):
                        raise DiscountError("DISCOUNT_CUSTOMER_MISMATCH",
                                            "Скидка принадлежит другому клиенту.")

                if not patch and not slot:
                    return _ok({"booking_id": booking_id})

                set_parts = [f"{k} = %s" for k in patch]
                vals = list(patch.values())

                if slot:
                    # SET expressions read the row's OLD values, so COALESCE(param, column)
                    # keeps unchanged slot fields at their current value.
                    for k in _MANAGER_SLOT_FIELDS:
                        set_parts.append(f"{k} = COALESCE(%s, {k})")
                        vals.append(slot.get(k))
                    set_parts.append("start_at = (COALESCE(%s::date, date) + COALESCE(%s::time, time_start)) AT TIME ZONE %s")
                    vals += [slot.get("date"), slot.get("time_start"), config.BOOKING_TIMEZONE]
                    set_parts.append("end_at = (COALESCE(%s::date, date) + COALESCE(%s::time, time_end)) AT TIME ZONE %s")
                    vals += [slot.get("date"), slot.get("time_end"), config.BOOKING_TIMEZONE]

                set_clause = ", ".join(set_parts) + ", updated_at = NOW()"
                vals.append(booking_id)

                cur.execute(
                    f"UPDATE bookings SET {set_clause} WHERE id = %s AND state NOT IN ('draft') RETURNING id", vals
                )
                if cur.fetchone():
                    src = fields.get("source", "manager:Unknown")
                    _record_event(cur, booking_id, "manager_updated", fields.get("source", "manager"), actor_id)
                    if discount_requested and old.get("discount_id") != patch.get("discount_id", old.get("discount_id")):
                        label = patch.get("discount_id") or "без скидки"
                        _record_history(
                            cur, booking_id, src,
                            description=f"Изменена скидка брони: {label}.",
                        )
                    if "state" in patch:
                        _record_status_change(cur, booking_id, old.get("state"),
                                              patch["state"], src)
                    for f, key in _PAYMENT_HISTORY_KEYS.items():
                        if f in patch and _to_decimal(old.get(f)) != _to_decimal(patch[f]):
                            _record_history(cur, booking_id, src, key=key,
                                            old_amount=_fmt_amount(old.get(f)),
                                            new_amount=_fmt_amount(patch[f]))
                    # `old_state` (None unless `state` was patched) lets the
                    # caller tell a real transition from a manager re-saving the
                    # status it already had — only the former is worth a message
                    # to the client.
                    result = {"booking_id": booking_id, "old_state": old.get("state")}
                    if "price_total" in patch:
                        result["price_total"] = patch["price_total"]
                    return _ok(result)
    except psycopg2.errors.ExclusionViolation:
        logger.info("[BOOKING_SERVICE] manager_update_booking id=%d — slot taken (exclusion)", booking_id)
        return _err("SLOT_TAKEN", "Это поле уже забронировано на это время.")
    except DiscountError as exc:
        return _err(exc.code, exc.message)
    return _err("NOT_FOUND", "Бронь не найдена.")


# ---------------------------------------------------------------------------
# Closing a booking and the received avans (owner answers 1-2)
# ---------------------------------------------------------------------------

_CLOSABLE_STATES = ("confirmed", "awaiting_payment", "awaiting_consent")
_CLOSE_ROW_SQL = """SELECT id, state, is_fs_dopsy, closed_at, start_at, price_total,
                           paid_cash, paid_kaspi_qr, paid_avans, avans_received_at,
                           EXISTS (SELECT 1 FROM contract_bookings cb WHERE cb.booking_id = bookings.id)
                               AS has_contract,
                           (SELECT COALESCE(SUM(p.amount), 0) FROM payments p
                             WHERE p.booking_id = bookings.id AND p.status = 'accepted') AS paid_api,
                           (SELECT COALESCE(SUM(r.amount), 0) FROM booking_refunds r
                             WHERE r.booking_id = bookings.id
                               AND r.state IN ('recorded', 'refunded')) AS refunded_total
                      FROM bookings WHERE id = %s FOR UPDATE"""
# awaiting_* → confirmed once the money question is settled by a person.
_CONFIRM_SQL = ("state = CASE WHEN state IN ('awaiting_payment', 'awaiting_consent') "
                "THEN 'confirmed' ELSE state END")


def _money_arg(value, positive: bool = False) -> Decimal | None:
    try:
        d = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    # 99,999,999: the backend's cap, well under NUMERIC(12,2).
    if not d.is_finite() or d < 0 or d > 99_999_999 or (positive and d == 0):
        return None
    return d


def close_booking(booking_id: int, paid_cash, paid_kaspi_qr, comment: str | None = None,
                  avans_received: bool = False, source: str = "manager") -> dict:
    """The manager records what was collected after the game and closes it.

    paid_cash / paid_kaspi_qr are the ABSOLUTE final bucket values. With
    `avans_received` the expected avans is marked received in the same
    transaction. awaiting_* becomes confirmed. Closing with a debt is allowed.
    """
    cash, qr = _money_arg(paid_cash), _money_arg(paid_kaspi_qr)
    if cash is None or qr is None:
        return _err("INVALID", "paid_cash и paid_kaspi_qr — неотрицательные суммы.")
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(_CLOSE_ROW_SQL, (booking_id,))
            row = cur.fetchone()
            if not row:
                return _err("NOT_FOUND", "Бронь не найдена.")
            if row["is_fs_dopsy"] or row["has_contract"]:
                return _err("NOT_CLOSABLE", "Бронь FS Dopsy или по договору не закрывается.")
            if row["closed_at"] is not None:
                return _err("ALREADY_CLOSED", "Бронь уже закрыта.")
            if row["state"] not in _CLOSABLE_STATES:
                return _err("BOOKING_WRONG_STATE", "Эту бронь нельзя закрыть в её статусе.")
            if row["start_at"] is None or row["start_at"] > datetime.now(row["start_at"].tzinfo):
                return _err("GAME_NOT_STARTED", "Игра ещё не началась.")
            mark = bool(avans_received) and row["avans_received_at"] is None
            if mark:
                if row["paid_api"] > 0:
                    return _err("ALREADY_PAID_ONLINE", "Аванс уже оплачен через Kaspi (ApiPay).")
                if _to_decimal(row["paid_avans"]) <= 0:
                    return _err("AMOUNT_REQUIRED", "Аванс не указан — укажите сумму.")
            cur.execute(
                "UPDATE bookings SET paid_cash = %s, paid_kaspi_qr = %s, " + _CONFIRM_SQL + ", "
                "       avans_received_at = CASE WHEN %s THEN NOW() ELSE avans_received_at END, "
                "       avans_received_by = CASE WHEN %s THEN %s ELSE avans_received_by END, "
                "       closed_at = NOW(), closed_by = %s, updated_at = NOW() "
                " WHERE id = %s RETURNING state",
                (cash, qr, mark, mark, source, source, booking_id))
            new_state = cur.fetchone()["state"]
            for f, value in (("paid_cash", cash), ("paid_kaspi_qr", qr)):
                if _to_decimal(row[f]) != value:
                    _record_history(cur, booking_id, source, key=_PAYMENT_HISTORY_KEYS[f],
                                    old_amount=_fmt_amount(row[f]), new_amount=_fmt_amount(value))
            _record_status_change(cur, booking_id, row["state"], new_state, source)
            if mark:
                _record_history(cur, booking_id, source, key="avans_received",
                                amount=_fmt_amount(row["paid_avans"]))
            received = row["paid_api"] + cash + qr
            if mark or row["avans_received_at"] is not None:
                received += max(_to_decimal(row["paid_avans"]) - row["paid_api"], Decimal(0))
            remaining = _to_decimal(row["price_total"]) - received + row["refunded_total"]
            _record_history(cur, booking_id, source, key="booking_closed",
                            cash=_fmt_amount(cash), qr=_fmt_amount(qr),
                            received=_fmt_amount(received), remaining=_fmt_amount(remaining),
                            comment=f" {comment}" if comment else "")
            _record_event(cur, booking_id, "manager_closed", "manager", source, note=comment)
    return _ok({"booking_id": booking_id, "old_state": row["state"], "state": new_state})


def reopen_booking(booking_id: int, reason: str | None = None, source: str = "admin") -> dict:
    """Admin undo of a close. Money is untouched."""
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT closed_at FROM bookings WHERE id = %s FOR UPDATE", (booking_id,))
            row = cur.fetchone()
            if not row:
                return _err("NOT_FOUND", "Бронь не найдена.")
            if row["closed_at"] is None:
                return _err("NOT_CLOSED", "Бронь не закрыта.")
            cur.execute("UPDATE bookings SET closed_at = NULL, closed_by = NULL, updated_at = NOW() "
                        "WHERE id = %s", (booking_id,))
            _record_history(cur, booking_id, source, key="booking_reopened",
                            reason=f" {reason}" if reason else "")
            _record_event(cur, booking_id, "manager_reopened", "manager", source, note=reason)
    return _ok({"booking_id": booking_id})


def mark_avans_received(booking_id: int, amount=None, received: bool = True,
                        source: str = "manager") -> dict:
    """«Аванс алдым»: the expected avans (paid_avans) arrived outside ApiPay.

    `amount`, when given, overwrites paid_avans. awaiting_* becomes confirmed;
    an 'unpaid' row is reinstated if its slot is still free (else SLOT_TAKEN).
    `received=False` removes the mark (and first_paid_at, when no other money
    is on the booking). data.changed tells a real transition from a repeat.
    """
    new_avans = None
    if received and amount not in (None, ""):
        new_avans = _money_arg(amount, positive=True)
        if new_avans is None:
            return _err("INVALID", "amount — положительная сумма.")
    try:
        with _conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(_CLOSE_ROW_SQL, (booking_id,))
                row = cur.fetchone()
                if not row:
                    return _err("NOT_FOUND", "Бронь не найдена.")
                if row["is_fs_dopsy"] or row["has_contract"]:
                    return _err("NOT_APPLICABLE", "У брони FS Dopsy или по договору нет аванса.")
                if row["closed_at"] is not None:
                    return _err("BOOKING_CLOSED", "Бронь закрыта — сначала её должен открыть администратор.")
                done = {"booking_id": booking_id, "old_state": row["state"], "state": row["state"]}

                if not received:
                    if row["avans_received_at"] is None:
                        return _ok({**done, "changed": False})
                    cur.execute(
                        "UPDATE bookings SET avans_received_at = NULL, avans_received_by = NULL, "
                        "       first_paid_at = CASE WHEN %s = 0 AND COALESCE(paid_cash, 0) "
                        "            + COALESCE(paid_kaspi_qr, 0) = 0 THEN NULL ELSE first_paid_at END, "
                        "       updated_at = NOW() WHERE id = %s",
                        (row["paid_api"], booking_id))
                    _record_history(cur, booking_id, source, key="avans_unmarked",
                                    amount=_fmt_amount(row["paid_avans"]))
                    _record_event(cur, booking_id, "avans_unmarked", "manager", source)
                    return _ok({**done, "changed": True})

                if row["state"] in ("cancelled", "failed", "draft"):
                    return _err("BOOKING_WRONG_STATE", "Бронь отменена — аванс не отмечается.")
                if row["paid_api"] > 0:
                    return _err("ALREADY_PAID_ONLINE",
                                "По брони уже есть оплата через Kaspi (ApiPay). Остальное внесите "
                                "наличными или Kaspi QR при закрытии.")
                old_avans = _to_decimal(row["paid_avans"])
                target = new_avans if new_avans is not None else old_avans
                if target <= 0:
                    return _err("AMOUNT_REQUIRED", "Аванс не указан — укажите сумму.")
                if row["avans_received_at"] is not None and target == old_avans:
                    return _ok({**done, "changed": False})

                if row["state"] == "unpaid":
                    # The EXCLUDE constraint refuses it if the slot was rebooked.
                    cur.execute("UPDATE bookings SET state = 'confirmed', updated_at = NOW() "
                                "WHERE id = %s", (booking_id,))
                cur.execute(
                    "UPDATE bookings SET paid_avans = %s, " + _CONFIRM_SQL + ", "
                    "       avans_received_at = COALESCE(avans_received_at, NOW()), "
                    "       avans_received_by = COALESCE(avans_received_by, %s), updated_at = NOW() "
                    " WHERE id = %s RETURNING state",
                    (target, source, booking_id))
                new_state = cur.fetchone()["state"]
                if target != old_avans:
                    _record_history(cur, booking_id, source, key="manager_avans_change",
                                    old_amount=_fmt_amount(old_avans), new_amount=_fmt_amount(target))
                _record_status_change(cur, booking_id, row["state"], new_state, source)
                if row["avans_received_at"] is None:
                    _record_history(cur, booking_id, source, key="avans_received",
                                    amount=_fmt_amount(target))
                _record_event(cur, booking_id, "avans_received", "manager", source,
                              note=f"amount={target}")
    except psycopg2.errors.ExclusionViolation:
        return _err("SLOT_TAKEN", "Слот уже занят другой бронью — верните аванс клиенту вручную.")
    return _ok({**done, "state": new_state, "changed": True})


_INSERT_BOOKING_SQL = """INSERT INTO bookings
                         (phone, customer_name, date, time_start, time_end, field, format,
                          notes, price_total, paid_avans, state, source, client_token, start_at, end_at,
                          group_repetition, group_transition, repeat, reserved_until,
                          discount_id, discount_amount, price_before_discount, customer_id)
                         VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                                 COALESCE(%s, gen_random_uuid()),
                                 (%s::date + %s::time) AT TIME ZONE %s,
                                 (%s::date + %s::time) AT TIME ZONE %s,
                                 %s, %s, %s,
                                 CASE
                                     WHEN %s THEN NULL
                                     ELSE NOW() + make_interval(mins => %s)
                                     END,
                                 %s, %s, %s, %s)
                         RETURNING id"""


def _insert_booking_rows(cur, field: int, date: str, time_start: str, time_end: str,
                         end_date: str, repeat: str = 'none',
                         customer: str | None = None, phone: str | None = None,
                         notes: str | None = None, price_total=None, prepayment=None,
                         actor_id: str | None = None, client_token: str | None = None,
                         format_: str | None = None, reserved_until: int = 60,
                         updated_by: str = 'manager',
                         state: str = "awaiting_payment",
                         discount_id: int | None = None,
                         customer_id: int | None = None,
                         force_reserved_until: bool = False) -> list[int]:
    """Insert one or more booking rows on the caller's cursor and return their ids."""
    if discount_id == "":
        discount_id = None
    if discount_id is not None:
        try:
            discount_id = int(discount_id)
        except (TypeError, ValueError):
            raise DiscountError("INVALID_DISCOUNT", "discount_id должен быть числом.")
    normalized_phone = normalize_phone(phone) or None
    customer_id = _resolve_customer_id(cur, customer_id, normalized_phone, customer)
    if normalized_phone is None:
        cur.execute("SELECT phone FROM customers WHERE id = %s", (customer_id,))
        normalized_phone = cur.fetchone()["phone"]
    if format_ is None:
        conf = next((f for f in config.BOOKING_FIELDS if f["id"] == int(field)), None)
        format_ = conf["format"] if conf else ""
    dates = list(generate_dates(date, end_date, time_start, time_end, repeat))
    is_repetitive = repeat != "none"
    group_repetition = str(uuid.uuid4())

    ids: list[int] = []
    for i, (d, st, et, group_transition, is_latter) in enumerate(dates):
        d_str = datetime.strftime(d, format="%Y-%m-%d")
        gross_price = price_total
        if gross_price is None:
            gross_price = calculate_booking_price(format_, d_str, st, et)
        gross_price = Decimal(str(gross_price))
        row_discount_id = discount_id if not is_latter else None
        discount_amount = (_take_discount(
            cur, row_discount_id, normalized_phone, customer_id
        )
                           if row_discount_id is not None else Decimal(0))
        row_price = max(Decimal(0), gross_price - discount_amount)
        skip_reserved = (is_repetitive or is_latter) and not force_reserved_until
        # The prepayment/avans belongs to the MAIN booking only.
        # Coalesce: paid_avans is NOT NULL, and callers routinely omit prepayment.
        row_avans = (prepayment or 0) if i == 0 else 0
        row_notes = notes if i == 0 else None

        cur.execute(
            _INSERT_BOOKING_SQL,
            (normalized_phone, customer, d_str, st, et, int(field), format_,
             row_notes, row_price, row_avans, state, updated_by, client_token,
             d_str, st, config.BOOKING_TIMEZONE,
             d_str, et, config.BOOKING_TIMEZONE,
             group_repetition, group_transition,
             is_repetitive, skip_reserved, reserved_until,
             row_discount_id, discount_amount,
             gross_price if row_discount_id is not None else None,
             customer_id),
        )
        client_token = str(uuid.uuid4())
        booking_id = cur.fetchone()["id"]
        _record_event(cur, booking_id, "manager_created", updated_by, actor_id)
        _record_history(cur, booking_id, updated_by, key="booking_created")
        ids.append(booking_id)
    return ids


def manager_create_booking(field: int, date: str, time_start: str, time_end: str,
                           end_date: str, repeat: str = 'none',
                           customer: str | None = None, phone: str | None = None,
                           notes: str | None = None, price_total=None,
                           actor_id: str | None = None,
                           client_token: str | None = None,
                           format_: str | None = None, reserved_until: int = 60,
                           updated_by: str = 'manager',
                           state: str = "confirmed",
                           discount_id: int | None = None,
                           customer_id: int | None = None,
                           prepayment=None, on_created=None,
                           force_reserved_until: bool = False) -> dict:
    """Manager-created booking: DRAFT is skipped, inserted directly as confirmed.

    ``on_created(cur, booking_ids)`` runs in the same transaction once the rows
    exist (the consent request for an `awaiting_consent` booking); whatever it
    returns is merged into the result data.
    """
    hook_data: dict = {}
    try:
        with _conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                ids = _insert_booking_rows(
                    cur, field=field, date=date, time_start=time_start,
                    time_end=time_end, end_date=end_date, repeat=repeat,
                    customer=customer, phone=phone, notes=notes,
                    price_total=price_total, actor_id=actor_id,
                    client_token=client_token, format_=format_,
                    reserved_until=reserved_until, updated_by=updated_by,
                    state=state, discount_id=discount_id,
                    customer_id=customer_id, prepayment=prepayment,
                    force_reserved_until=force_reserved_until,
                )
                if on_created is not None:
                    hook_data = on_created(cur, ids) or {}
    except psycopg2.errors.ExclusionViolation:
        return _err("SLOT_TAKEN", "Это поле уже забронировано на это время.")
    except psycopg2.errors.UniqueViolation:
        # Idempotent retry on the same client_token.
        with _conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute("SELECT id FROM bookings WHERE client_token = %s", (client_token,))
                row = cur.fetchone()
        if row:
            return _ok({"booking_id": row["id"], "status": "ОЖИДАНИЕ"})
        raise
    except DiscountError as exc:
        return _err(exc.code, exc.message)
    return _ok({"booking_id": ids[-1], "booking_ids": ids, "status": "ОЖИДАНИЕ",
                **hook_data})


def occurrence_dates(start_date, end_date, repeat):
    start = datetime.strptime(start_date, "%Y-%m-%d")
    end = max(datetime.strptime(end_date, "%Y-%m-%d"), start)

    if repeat == "none":
        return [start]

    out: list[datetime] = []
    if repeat == "daily":
        step = timedelta(days=1)
        cur = start
        while cur <= end:
            out.append(cur)
            cur += step
    elif repeat == "weekly":
        step = timedelta(weeks=1)
        cur = start
        while cur <= end:
            out.append(cur)
            cur += step
    elif repeat == "monthly":
        base_month = start.year * 12 + (start.month - 1)
        i = 0
        while True:
            ym = base_month + i
            year, month = ym // 12, ym % 12 + 1
            if datetime(year, month, 1) > end:
                break
            try:
                cand = start.replace(year=year, month=month)
            except ValueError:
                i += 1
                continue
            if start <= cand <= end:
                out.append(cand)
            i += 1
    else:
        raise ValueError("Unknown repeat type")
    return out


def generate_dates(start_date, end_date, start_time, end_time, repeat):
    """Yield (date, start_time, end_time, group_transition, is_latter) tuples.

    TRANSITIVE BOOKING: when start_time > end_time (day transition), yields two
    entries per occurrence — first half (start→23:59:59, is_latter=False) and
    second half (00:00→end, is_latter=True). The latter booking should not get
    a reserved_until value since payments are checked on the former.
    """
    end_time = normalize_end_time(start_time, end_time)
    transitive = (datetime.strptime(start_time, "%H:%M") > datetime.strptime(end_time, "%H:%M"))

    for current in occurrence_dates(start_date, end_date, repeat):
        group_transition = str(uuid.uuid4())
        if transitive:
            yield current, start_time, "23:59:59", group_transition, False
            yield current + timedelta(days=1), "00:00", end_time, group_transition, True
        else:
            yield current, start_time, end_time, group_transition, False


def _merge_slots(slots: list[dict]) -> list[tuple]:
    """Merge overlapping/adjacent slots per field into absolute datetime intervals.
    Returns a list of (field, start_dt, end_dt) tuples, sorted by field/start.
    """
    by_field: dict[int, list[list]] = {}
    for s in slots:
        field = int(s["field"])
        d = str(s["date"])[:10]
        ts = str(s["time_start"])[:5]
        te = str(s["time_end"])[:5]
        start_dt = datetime.strptime(f"{d} {ts}", "%Y-%m-%d %H:%M")
        if te in ("24:00", "23:59"):
            # End-of-day sentinels. The frontend can't express a midnight-crossing
            # end as 00:00-next-day, so it marks the boundary as 24:00 (or the
            # older 23:59). strptime can't parse 24:00 at all, so map both to true
            # midnight — this also makes a 23:30-24:00 slot abut a following 00:00
            # slot exactly so the two merge into one continuous interval instead of
            # leaving a spurious gap.
            end_dt = datetime.strptime(f"{d} 00:00", "%Y-%m-%d %H:%M") + timedelta(days=1)
        else:
            end_dt = datetime.strptime(f"{d} {te}", "%Y-%m-%d %H:%M")
        if end_dt <= start_dt:  # crosses midnight (e.g. 23:00-00:00 or 23:00-01:00)
            end_dt += timedelta(days=1)
        by_field.setdefault(field, []).append([start_dt, end_dt])

    out: list[tuple] = []
    for field in sorted(by_field):
        intervals = sorted(by_field[field], key=lambda x: x[0])
        merged = [intervals[0]]
        for start_dt, end_dt in intervals[1:]:
            if start_dt <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], end_dt)
            else:
                merged.append([start_dt, end_dt])
        out.extend((field, s, e) for s, e in merged)
    return out


def _split_day_segments(start_dt: datetime, end_dt: datetime):
    #Only used for the exotic case of a block spanning 2+ midnights

    cur = start_dt
    while cur < end_dt:
        next_midnight = datetime.combine(cur.date() + timedelta(days=1), time(0, 0))
        seg_end = min(end_dt, next_midnight)
        ts = cur.strftime("%H:%M")
        te = "23:59" if seg_end == next_midnight else seg_end.strftime("%H:%M")
        if ts != te:
            yield cur.strftime("%Y-%m-%d"), ts, te
        cur = next_midnight


# statuses that can take the slots
_BLOCKING_STATES = ("awaiting_consent", "awaiting_payment", "confirmed")

def _conflict(conflicts: list[dict]) -> dict:
    """Conflict envelope: nothing was created, `conflicts` lists what collided."""
    return {"ok": False, "code": "SLOT_TAKEN", "error": "conflict",
            "conflicts": conflicts, "data": None,
            "message": "Часть слотов уже занята — ни одна бронь не создана."}


def _expand_slots(slots: list[dict], discount_id=None) -> tuple[list[dict], set[int], datetime, datetime]:
    """Expand slots to their occurrence dates, plus the range the lookup must cover.

    Returns ``(expanded, fields, min_date, max_date)``; each expanded slot is
    its normalized fields plus ``bases`` — the occurrence dates.
    """
    expanded: list[dict] = []
    min_date: datetime | None = None
    max_date: datetime | None = None
    fields: set[int] = set()
    for s in slots:
        field = int(s["field"])
        date = str(s["date"])
        ts = str(s["time_start"])[:5]
        te_raw = str(s["time_end"])[:5]
        te = normalize_end_time(ts, te_raw)          # 24:00 / 00:00 → 23:59
        repeat_mode = s.get("repeat_mode") or "none"
        repeat_until = s.get("repeat_until") or date
        bases = occurrence_dates(date, repeat_until, repeat_mode)
        fields.add(field)
        for b in bases:
            min_date = b if min_date is None else min(min_date, b)
            # +1 day so the second half of a day-crossing occurrence is covered.
            top = b + timedelta(days=1)
            max_date = top if max_date is None else max(max_date, top)
        expanded.append({"field": field, "ts": ts, "te": te, "te_raw": te_raw,
                         "repeat_mode": repeat_mode, "repeat_until": repeat_until,
                         "bases": bases, "discount_id": s.get("discount_id", discount_id)})
    return expanded, fields, min_date, max_date


def _find_conflicts(cur, expanded: list[dict], fields: set[int],
                    min_date: datetime, max_date: datetime) -> list[dict]:
    """Every expanded occurrence that overlaps a booking already holding its slot."""
    from integrations.booking import check_range_free  # local import avoids import cycle

    cur.execute(
        """SELECT field, date, time_start, time_end
             FROM bookings
            WHERE field = ANY(%s) AND date BETWEEN %s AND %s
              AND state <> 'cancelled' AND state = ANY(%s)
              AND time_start IS NOT NULL AND time_end IS NOT NULL
              AND NOT is_test""",
        (sorted(fields), min_date.strftime("%Y-%m-%d"),
         max_date.strftime("%Y-%m-%d"), list(_BLOCKING_STATES)),
    )
    booked = [dict(r) for r in cur.fetchall()]

    conflicts: list[dict] = []
    for e in expanded:
        for b in e["bases"]:
            d_str = b.strftime("%Y-%m-%d")
            if not check_range_free(booked, d_str, e["ts"], e["te"], e["field"]):
                conflicts.append({"field": e["field"], "date": d_str,
                                  "time_start": e["ts"], "time_end": e["te_raw"]})
    return conflicts


def find_slot_conflicts(slots: list[dict]) -> list[dict]:
    """The occurrences of `slots` that are already taken — nothing is written.

    Backs the contract modal's "check" button, so a manager sees every clash
    before submitting rather than one SLOT_TAKEN for the whole request.
    """
    if not slots:
        return []
    expanded, fields, min_date, max_date = _expand_slots(slots)
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            return _find_conflicts(cur, expanded, fields, min_date, max_date)


def count_slot_occurrences(slots: list[dict]) -> int:
    """How many bookable occurrences `slots` expand to (one per date, a
    day-crossing interval counting once — the unit a per-booking plan bills)."""
    if not slots:
        return 0
    expanded, _, _, _ = _expand_slots(slots)
    return sum(len(e["bases"]) for e in expanded)


def manager_create_bookings_batch(slots: list[dict], customer: str | None = None, phone: str | None = None,
                                  notes: str | None = None, price_total=None, prepayment=None, actor_id: str | None = None,
                                  reserved_until: int = 60, updated_by: str = 'manager',
                                  on_created=None, avans_per_booking=None,
                                  discount_id: int | None = None,
                                  customer_id: int | None = None,
                                  state: str = "awaiting_payment",
                                  force_reserved_until: bool = False,
                                  ) -> dict:
    """Create bookings for a batch of (possibly repeating) merged intervals.

    Each slot is ``{field, date, time_start, time_end, repeat_mode?, repeat_until?}``.
    Every slot is expanded to its occurrence dates (see ``occurrence_dates``);
    each occurrence becomes one booking (day-crossing intervals split into two
    linked rows). The whole batch is atomic: if ANY occurrence overlaps an
    existing booking, nothing is created and the collisions are returned.

    Request-shape validation (enum, required repeat_until, occurrence cap) is
    done by the endpoint; this layer assumes normalized input.

    AVANS / ONLINE PAYMENT
    ``avans_per_booking`` overrides `prepayment` for NON-repeating slots only —
    a repeating slot carries no avans. ``on_created(cur, ctx)`` then runs inside
    the same transaction, after every row is inserted but before commit, with
    ``ctx = {booking_ids, chargeable_booking_ids, chargeable_count}``; it is
    where the ApiPay invoice is created. Anything it raises rolls the whole
    batch back, so bookings never outlive a failed invoice.
    """
    if not slots:
        return _err("INVALID", "Не удалось сформировать ни одной брони из слотов.")

    # Expand every slot once; reuse the expansion for both the conflict
    # pre-check and the covering date range of the existing-bookings query.
    expanded, fields, min_date, max_date = _expand_slots(slots, discount_id)

    # The expected avans of a charged booking is its share of the REAL invoice:
    # the typed prepayment split over the charged slots, else the default avans
    # (apipay_service.queue_invoice bills exactly that).
    avans_share = avans_per_booking
    if avans_per_booking is not None and prepayment:
        n_charged = sum(1 for e in expanded if e["repeat_mode"] == "none")
        if n_charged:
            avans_share = (Decimal(str(prepayment)) / n_charged).quantize(Decimal("0.01"))

    created: list[dict] = []
    booking_ids: list[int] = []
    chargeable_ids: list[int] = []     # bookings the batch avans invoice pays for
    chargeable_count = 0               # non-repeating slots → invoice = count x avans
    try:
        with _conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                conflicts = _find_conflicts(cur, expanded, fields, min_date, max_date)
                if conflicts:
                    return _conflict(conflicts)

                for e in expanded:
                    is_chargeable = (avans_per_booking is not None
                                     and e["repeat_mode"] == "none")
                    ids = _insert_booking_rows(
                        cur, field=e["field"], date=e["bases"][0].strftime("%Y-%m-%d"),
                        time_start=e["ts"], time_end=e["te_raw"],
                        end_date=e["repeat_until"], repeat=e["repeat_mode"],
                        customer=customer, phone=phone, notes=notes,
                        price_total=price_total,
                        # With ApiPay on, an uncharged (repeating) row is never
                        # billed, so it expects no avans.
                        prepayment=(avans_share if is_chargeable
                                    else 0 if avans_per_booking is not None else prepayment),
                        actor_id=actor_id,
                        reserved_until=reserved_until, updated_by=updated_by,
                        state=state,
                        discount_id=e["discount_id"],
                        customer_id=customer_id,
                        force_reserved_until=force_reserved_until,
                    )
                    booking_ids.extend(ids)
                    created.extend({"booking_id": bid, "status": "ОЖИДАНИЕ"} for bid in ids)
                    if is_chargeable:
                        # Both halves of a day-crossing booking are covered by
                        # the one avans charged for the slot.
                        chargeable_ids.extend(ids)
                        chargeable_count += 1

                if on_created is not None:
                    hook_data = on_created(cur, {
                        "booking_ids": booking_ids,
                        "chargeable_booking_ids": chargeable_ids,
                        "chargeable_count": chargeable_count,
                        "prepayment": prepayment,
                    }) or {}
                else:
                    hook_data = {}
    except psycopg2.errors.ExclusionViolation:
        # Lost the race with a concurrent booking after the pre-check passed.
        return _conflict([])
    except DiscountError as exc:
        return _err(exc.code, exc.message)

    return _ok({"created": created, "booking_ids": booking_ids,
                "created_count": len(booking_ids), **hook_data})


_CONTRACT_STATES = {"draft", "awaiting_payment", "confirmed", "cancelled", "unpaid", "failed"}


def _normalize_contract_slots(slots: list[dict]) -> tuple[list[dict], dict | None]:
    if not isinstance(slots, list) or not slots:
        return [], _err("INVALID", "slots must be a non-empty list.")

    valid_modes = ("none", "daily", "weekly", "monthly")
    total_occurrences = 0
    normalized: list[dict] = []
    for s in slots:
        if not isinstance(s, dict) or not all(s.get(k) for k in ("field", "date", "time_start", "time_end")):
            return [], _err("INVALID", "each slot needs field, date, time_start, time_end.")
        mode = s.get("repeat_mode") or "none"
        if mode not in valid_modes:
            return [], _err("INVALID", f"repeat_mode must be one of {valid_modes}.")
        until = s.get("repeat_until") or s.get("end_date") or s["date"]
        if mode != "none" and str(until) < str(s["date"]):
            return [], _err("INVALID", "repeat_until must be >= date.")
        try:
            total_occurrences += len(occurrence_dates(str(s["date"]), str(until), mode))
        except (ValueError, TypeError):
            return [], _err("INVALID", "invalid date or repeat_until.")
        normalized.append({
            "field": int(s["field"]),
            "date": str(s["date"]),
            "time_start": str(s["time_start"])[:5],
            "time_end": str(s["time_end"])[:5],
            "repeat_mode": mode,
            "repeat_until": str(until),
        })

    if total_occurrences > 1000:
        return [], _err("INVALID", "too many occurrences (max 1000); shorten the repeat range.")
    return normalized, None


def _contract_slots_in_range(slots: list[dict], start_date: str, end_date: str) -> bool:
    for slot in slots:
        if str(slot["date"]) < str(start_date) or str(slot["repeat_until"]) > str(end_date):
            return False
    return True


def create_contract(customer_name: str, start_date: str, end_date: str, price,
                    phone: str | None = None, status: str = "confirmed",
                    notes: str | None = None, source: str | None = None,
                    slots: list[dict] | None = None,
                    actor_id: str | None = None,
                    payment_plan: dict | None = None,
                    has_signed_contract: bool = False) -> dict:
    """Create a contract, its bookings and — with `payment_plan` — its installments.

    Everything is one transaction. The plan is validated and its number checked
    against Kaspi BEFORE it opens (see `contract_billing.prepare_plan`); nothing
    is billed here — installments are issued by the scheduler on their due date.
    """
    from integrations import contract_billing  # local import avoids import cycle

    status = status or "confirmed"
    phone = normalize_phone(phone) or None
    if status not in _CONTRACT_STATES:
        return _err("INVALID_STATUS", "Недопустимый статус договора.")
    normalized_slots = []
    if slots is not None:
        normalized_slots, err = _normalize_contract_slots(slots)
        if err:
            return err
        if not _contract_slots_in_range(normalized_slots, start_date, end_date):
            return _err("INVALID", "contract booking slots must be within start_date and end_date.")
        conflicts = find_slot_conflicts(normalized_slots)
        if conflicts:
            return _conflict(conflicts)

    prepared = None
    if payment_plan is not None:
        prepared, err = contract_billing.prepare_plan(
            payment_plan, price=price, start_date=start_date, end_date=end_date, phone=phone)
        if err:
            return err

    try:
        with _conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    "INSERT INTO contracts "
                    "  (customer_name, phone, start_date, end_date, price, status, notes, source, "
                    "   has_signed_contract) "
                    "VALUES (%s, %s, %s::date, %s::date, %s, %s, %s, %s, %s) "
                    "RETURNING id",
                    (customer_name, phone, start_date, end_date, price, status, notes, source,
                     has_signed_contract),
                )
                contract_id = cur.fetchone()["id"]
                booking_ids: list[int] = []
                created: list[dict] = []
                for slot in normalized_slots:
                    ids = _insert_booking_rows(
                        cur,
                        field=slot["field"],
                        date=slot["date"],
                        end_date=slot["repeat_until"],
                        time_start=slot["time_start"],
                        time_end=slot["time_end"],
                        repeat=slot["repeat_mode"],
                        customer=customer_name,
                        phone=phone,
                        notes=notes,
                        # Contract prices are always the manager-entered value;
                        # field/time pricing must never recalculate them.
                        price_total=price,
                        actor_id=actor_id,
                        reserved_until=0,
                        updated_by=source or "contract",
                        state=status,
                    )
                    booking_ids.extend(ids)
                    created.extend({"booking_id": bid, "status": _STATES_RUSSIAN.get(status, status)} for bid in ids)
                if booking_ids:
                    cur.executemany(
                        "INSERT INTO contract_bookings (contract_id, booking_id) VALUES (%s, %s)",
                        [(contract_id, bid) for bid in booking_ids],
                    )
                if prepared is not None:
                    contract_billing.write_plan(cur, contract_id, prepared, booking_ids)
    except psycopg2.errors.ExclusionViolation:
        return _conflict([])
    except psycopg2.errors.CheckViolation:
        return _err("INVALID", "end_date must be >= start_date.")
    except DiscountError as exc:
        return _err(exc.code, exc.message)

    data = {
        "contract_id": contract_id,
        "booking_ids": booking_ids,
        "created": created,
        "created_count": len(booking_ids),
    }
    if prepared is not None:
        data["payment_plan"] = contract_billing.get_plan(contract_id)["data"]
    return _ok(data)


def add_contract_bookings(contract_id: int, slots: list[dict], actor_id: str | None = None,
                          source: str | None = None) -> dict:
    from integrations import contract_billing  # local import avoids import cycle

    normalized_slots, err = _normalize_contract_slots(slots)
    if err:
        return err
    conflicts = find_slot_conflicts(normalized_slots)
    if conflicts:
        return _conflict(conflicts)
    try:
        with _conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    "SELECT id, customer_name, phone, status, notes, start_date, end_date, price "
                    "FROM contracts WHERE id = %s FOR UPDATE",
                    (contract_id,),
                )
                contract = cur.fetchone()
                if not contract:
                    return _err("NOT_FOUND", "Договор не найден.")
                if contract["status"] in ("cancelled", "failed", "unpaid"):
                    return _err("INVALID_STATUS", "Нельзя добавить брони в закрытый договор.")
                if not _contract_slots_in_range(
                    normalized_slots, str(contract["start_date"]), str(contract["end_date"])
                ):
                    return _err("INVALID", "contract booking slots must be within start_date and end_date.")
                booking_ids: list[int] = []
                created: list[dict] = []
                for slot in normalized_slots:
                    ids = _insert_booking_rows(
                        cur,
                        field=slot["field"],
                        date=slot["date"],
                        end_date=slot["repeat_until"],
                        time_start=slot["time_start"],
                        time_end=slot["time_end"],
                        repeat=slot["repeat_mode"],
                        customer=contract["customer_name"],
                        phone=contract["phone"],
                        notes=contract["notes"],
                        price_total=contract["price"],
                        actor_id=actor_id,
                        reserved_until=0,
                        updated_by=source or "contract",
                        state=contract["status"],
                    )
                    booking_ids.extend(ids)
                    created.extend({"booking_id": bid, "status": _STATES_RUSSIAN.get(contract["status"], contract["status"])} for bid in ids)
                cur.executemany(
                    "INSERT INTO contract_bookings (contract_id, booking_id) VALUES (%s, %s)",
                    [(contract_id, bid) for bid in booking_ids],
                )
                # A per-booking plan bills the new bookings too; the shares of
                # the not-yet-issued ones shrink to keep the price.
                installments_added = contract_billing.add_booking_installments(
                    cur, contract_id, booking_ids)
    except psycopg2.errors.ExclusionViolation:
        return _conflict([])
    except DiscountError as exc:
        return _err(exc.code, exc.message)

    return _ok({"contract_id": contract_id, "booking_ids": booking_ids,
                "created": created, "created_count": len(booking_ids),
                "installments_added": installments_added})


def update_contract(contract_id: int, actor_id: str | None = None, **fields) -> dict:
    allowed = {"customer_name", "phone", "start_date", "end_date", "price", "status", "notes", "source",
               "has_signed_contract"}
    patch = {k: v for k, v in fields.items() if k in allowed}
    if "phone" in patch:
        patch["phone"] = normalize_phone(patch["phone"]) or None
    if not patch:
        return _ok({"contract_id": contract_id})
    if "status" in patch and patch["status"] not in _CONTRACT_STATES:
        return _err("INVALID_STATUS", "Недопустимый статус договора.")

    from integrations import contract_billing  # local import avoids import cycle

    set_clause = ", ".join(f"{k} = %s" for k in patch) + ", updated_at = NOW()"
    vals = list(patch.values()) + [contract_id]
    try:
        with _conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(f"UPDATE contracts SET {set_clause} WHERE id = %s RETURNING id", vals)
                if not cur.fetchone():
                    return _err("NOT_FOUND", "Договор не найден.")
                if "price" in patch:
                    # Keep every contract booking on the same manual price.
                    # This deliberately bypasses calculate_booking_price().
                    cur.execute(
                        "UPDATE bookings b SET price_total = %s, updated_at = NOW() "
                        "FROM contract_bookings cb "
                        "WHERE cb.booking_id = b.id AND cb.contract_id = %s",
                        (patch["price"], contract_id),
                    )
                    contract_billing.on_price_changed(cur, contract_id)
                if "status" in patch:
                    cur.execute(
                        "UPDATE bookings b SET state = %s, updated_at = NOW() "
                        "FROM contract_bookings cb "
                        "WHERE cb.booking_id = b.id AND cb.contract_id = %s "
                        "  AND b.state NOT IN ('cancelled', 'failed', 'unpaid') "
                        "RETURNING b.id",
                        (patch["status"], contract_id),
                    )
                    for row in cur.fetchall():
                        _record_event(cur, row["id"], "contract_status_updated",
                                      "manager", actor_id, patch["status"])
    except psycopg2.errors.ExclusionViolation:
        return _conflict([])
    except psycopg2.errors.CheckViolation:
        return _err("INVALID", "end_date must be >= start_date.")
    except contract_billing.PlanError as exc:
        return _err(exc.code, exc.message)
    if patch.get("status") in ("cancelled", "failed"):
        contract_billing.on_contract_cancelled(contract_id, reason="contract_status_" + patch["status"])
    return _ok({"contract_id": contract_id})


def cancel_contract(contract_id: int, actor_id: str | None = None, reason: str = "contract_cancel") -> dict:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "UPDATE contracts SET status = 'cancelled', updated_at = NOW() "
                "WHERE id = %s RETURNING id",
                (contract_id,),
            )
            if not cur.fetchone():
                return _err("NOT_FOUND", "Договор не найден.")
            cur.execute(
                "UPDATE bookings b SET state = 'cancelled', updated_at = NOW() "
                "FROM contract_bookings cb "
                "WHERE cb.booking_id = b.id AND cb.contract_id = %s "
                "  AND b.state NOT IN ('cancelled', 'failed', 'unpaid') "
                "RETURNING b.id",
                (contract_id,),
            )
            cancelled_ids = [r["id"] for r in cur.fetchall()]
            for bid in cancelled_ids:
                _record_event(cur, bid, "contract_cancelled", "manager", actor_id, reason)

    if cancelled_ids:
        from integrations import apipay_service
        apipay_service.on_bookings_cancelled(cancelled_ids, reason=reason)
    from integrations import contract_billing
    contract_billing.on_contract_cancelled(contract_id, reason=reason)
    return _ok({"contract_id": contract_id, "cancelled_ids": cancelled_ids})


def cancel_contract_bookings(contract_id: int, booking_ids: list[int] | None = None,
                             actor_id: str | None = None,
                             reason: str = "contract_booking_cancel") -> dict:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT id FROM contracts WHERE id = %s", (contract_id,))
            if not cur.fetchone():
                return _err("NOT_FOUND", "Договор не найден.")
            params = [contract_id]
            filter_sql = ""
            if booking_ids:
                filter_sql = "AND b.id = ANY(%s)"
                params.append(list(booking_ids))
            cur.execute(
                "UPDATE bookings b SET state = 'cancelled', updated_at = NOW() "
                "FROM contract_bookings cb "
                "WHERE cb.booking_id = b.id AND cb.contract_id = %s "
                f"  {filter_sql} "
                "  AND b.state NOT IN ('cancelled', 'failed', 'unpaid') "
                "RETURNING b.id",
                params,
            )
            cancelled_ids = [r["id"] for r in cur.fetchall()]
            for bid in cancelled_ids:
                _record_event(cur, bid, "contract_booking_cancelled", "manager", actor_id, reason)

    if cancelled_ids:
        from integrations import apipay_service, contract_billing
        apipay_service.on_bookings_cancelled(cancelled_ids, reason=reason)
        contract_billing.on_contract_bookings_cancelled(contract_id, cancelled_ids, reason=reason)
    return _ok({"contract_id": contract_id, "cancelled_ids": cancelled_ids})
