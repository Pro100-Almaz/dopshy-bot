"""Academy subscriptions, catalogs (trainers / subscription types / discount types)
and student comments. All SQL for the 2026-12 academy-subscriptions feature."""

import base64
import binascii
import calendar
import os
import re
from datetime import date, timedelta

import psycopg2.extras

import config
from integrations import academy_attachments
from integrations.repo.postgres import _conn
from integrations.repo.utils import normalize_phone, phone_variants
from utils import today_almaty

PAYMENT_METHODS = ("kaspi_terminal", "kaspi_remote", "cash")
STATUSES = ("pending_payment", "active", "frozen", "cancelled")
COMMENT_MAX = 2000
REASON_MAX = 500
EXTEND_MAX_DAYS = 90
YEAR_MIN, YEAR_MAX = 1900, 2100  # accepted date range; keeps date math and int4 columns far from overflow


class SubscriptionError(Exception):
    """A business-rule failure the blueprint turns into {ok:false, code, message}."""

    def __init__(self, code: str, message: str, status: int, field: str | None = None):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status
        self.field = field or (field_of(message) if status == 422 else None)


def field_of(message: str) -> str | None:
    """The body field a 422 message is about: messages start with it ("days must be ...")."""
    match = re.match(r"[a-z][a-z_]*\b", message)
    return match.group(0) if match else None


def _validation(message: str, field: str | None = None) -> SubscriptionError:
    return SubscriptionError("VALIDATION", message, 422, field)


def today() -> date:
    """Today in Asia/Almaty. Tests monkeypatch this one function."""
    return today_almaty()

# ---------------------------------------------------------------- catalogs

# kind -> (table, writable columns, sport may be NULL = any sport, order by)
_CATALOGS = {
    "trainers": ("academy_trainers", ("full_name", "is_active"), True, "full_name, id"),
    "subscription_types": (
        "academy_subscription_types",
        ("name", "audience", "duration_months", "price", "perks", "is_active", "sort_order"),
        False,
        "sort_order, id",
    ),
    "discount_types": ("academy_discount_types", ("name", "amount", "is_active", "sort_order"), True, "sort_order, id"),
}


def _sport_clause(kind: str) -> str:
    return "(sport = %s OR sport IS NULL)" if _CATALOGS[kind][2] else "sport = %s"


def _list(kind: str, sport: str, include_inactive: bool = False) -> list[dict]:
    table, _, _, order = _CATALOGS[kind]
    active = "" if include_inactive else "AND is_active"
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(f"SELECT * FROM {table} WHERE {_sport_clause(kind)} {active} ORDER BY {order}", (sport,))
            return [dict(r) for r in cur.fetchall()]


def _get(kind: str, item_id: int, sport: str) -> dict | None:
    table = _CATALOGS[kind][0]
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(f"SELECT * FROM {table} WHERE id = %s AND {_sport_clause(kind)}", (item_id, sport))
            row = cur.fetchone()
            return dict(row) if row else None


def _check_trainer_name(cur, kind: str, sport: str, data: dict, item_id: int | None = None) -> None:
    """409 TRAINER_EXISTS if another trainer of the sport (or a NULL-sport one) has the name.

    Checked in code, not by a unique index: prod data may already hold duplicates.
    """
    if kind != "trainers" or "full_name" not in data:
        return
    cur.execute("SELECT pg_advisory_xact_lock(hashtext('academy_trainers'))")  # serialize trainer name writes
    cur.execute(
        f"""
        SELECT 1 FROM academy_trainers
        WHERE {_sport_clause(kind)} AND id IS DISTINCT FROM %s AND lower(btrim(full_name)) = lower(btrim(%s))
        LIMIT 1
        """,
        (sport, item_id, data["full_name"]),
    )
    if cur.fetchone():
        raise SubscriptionError("TRAINER_EXISTS", "full_name: a trainer with this name already exists.", 409,
                                "full_name")


def _create(kind: str, sport: str, fields: dict) -> dict:
    table, cols, _, _ = _CATALOGS[kind]
    data = {k: v for k, v in fields.items() if k in cols}
    data["sport"] = sport
    names = ", ".join(data)
    marks = ", ".join(["%s"] * len(data))
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            _check_trainer_name(cur, kind, sport, data)
            cur.execute(f"INSERT INTO {table} ({names}) VALUES ({marks}) RETURNING *", list(data.values()))
            return dict(cur.fetchone())


def _update(kind: str, item_id: int, sport: str, fields: dict) -> dict | None:
    table, cols, _, _ = _CATALOGS[kind]
    data = {k: v for k, v in fields.items() if k in cols}
    if not data:
        return _get(kind, item_id, sport)
    sets = ", ".join(f"{k} = %s" for k in data)
    if kind == "subscription_types":
        sets += ", updated_at = NOW()"
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            _check_trainer_name(cur, kind, sport, data, item_id)
            cur.execute(
                f"UPDATE {table} SET {sets} WHERE id = %s AND {_sport_clause(kind)} RETURNING *",
                [*data.values(), item_id, sport],
            )
            row = cur.fetchone()
            if row and kind == "trainers" and "full_name" in data:
                # The chat bot reads academy_groups.trainer text; keep it in sync.
                cur.execute(
                    "UPDATE academy_groups SET trainer = %s, updated_at = NOW() WHERE trainer_id = %s",
                    (row["full_name"], item_id),
                )
            return dict(row) if row else None


def list_trainers(sport: str, include_inactive: bool = False) -> list[dict]:
    return _list("trainers", sport, include_inactive)


def create_trainer(sport: str, **fields) -> dict:
    return _create("trainers", sport, fields)


def update_trainer(trainer_id: int, sport: str, **fields) -> dict | None:
    return _update("trainers", trainer_id, sport, fields)


def get_trainer(trainer_id: int, sport: str) -> dict | None:
    return _get("trainers", trainer_id, sport)


def list_subscription_types(sport: str, include_inactive: bool = False) -> list[dict]:
    return _list("subscription_types", sport, include_inactive)


def create_subscription_type(sport: str, **fields) -> dict:
    return _create("subscription_types", sport, fields)


def update_subscription_type(type_id: int, sport: str, **fields) -> dict | None:
    return _update("subscription_types", type_id, sport, fields)


def list_discount_types(sport: str, include_inactive: bool = False) -> list[dict]:
    return _list("discount_types", sport, include_inactive)


def create_discount_type(sport: str, **fields) -> dict:
    return _create("discount_types", sport, fields)


def update_discount_type(type_id: int, sport: str, **fields) -> dict | None:
    return _update("discount_types", type_id, sport, fields)


# ---------------------------------------------------------------- group trainers


def set_group_trainers(group_id: int, **fields) -> None:
    """Set trainer_id / assistant_trainer_id (only keys present are written).

    Setting trainer_id also copies the trainer's full_name into the legacy
    academy_groups.trainer text the chat bot reads.
    """
    sets, values = [], []
    for key in ("trainer_id", "assistant_trainer_id"):
        if key in fields:
            sets.append(f"{key} = %s")
            values.append(fields[key])
    if fields.get("trainer_id") is not None:
        sets.append("trainer = (SELECT full_name FROM academy_trainers WHERE id = %s)")
        values.append(fields["trainer_id"])
    if not sets:
        return
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE academy_groups SET {', '.join(sets)}, updated_at = NOW() WHERE id = %s",
                [*values, group_id],
            )


# ---------------------------------------------------------------- subscriptions


def add_months(d: date, months: int) -> date:
    """Same day `months` later, clamped to the month end (31.01 + 1 = 28/29.02)."""
    index = d.month - 1 + months
    year, month = d.year + index // 12, index % 12 + 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


RENEWAL_GRACE_BUSINESS_DAYS = 5


def add_business_days(d: date, n: int) -> date:
    """`n` working days (Mon–Fri) after `d`."""
    # ponytail: Mon–Fri only, KZ public holidays are not excluded; add a holiday table if needed.
    while n > 0:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d


def _projected_start(cur, student_id: int | None, sport: str, pay_date: date, exclude_id: int | None = None
                     ) -> tuple[date, bool]:
    """(start, is_renewal) of a term paid on `pay_date` (spec §5.2).

    A renewal paid early or within the grace (5 business days after the old end) starts on the old end;
    otherwise the term starts on the payment date.
    """
    row = None
    if student_id is not None:
        cur.execute(
            """
            SELECT end_date FROM academy_subscriptions
            WHERE user_id = %s AND sport = %s AND status = 'active' AND id IS DISTINCT FROM %s
            ORDER BY end_date DESC LIMIT 1
            """,
            (student_id, sport, exclude_id),
        )
        row = cur.fetchone()
    if row and pay_date <= add_business_days(row["end_date"], RENEWAL_GRACE_BUSINESS_DAYS):
        return row["end_date"], True
    return pay_date, False


def projected_start(student_id: int | None, sport: str, pay_date: date) -> tuple[date, bool]:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            return _projected_start(cur, student_id, sport, pay_date)


def display_state(status: str, end_date: date, freezes: list[dict] | None = None) -> str:
    if status != "active":
        return status
    now = today()
    if any(f["from_date"] <= now <= f["to_date"] for f in freezes or ()):
        return "frozen"
    left = (end_date - today()).days
    if left < 0:
        return "expired"
    return "expiring" if left <= 3 else "active"


def _actor(actor) -> tuple[str | None, str | None]:
    actor = actor if isinstance(actor, dict) else {}
    return actor.get("email"), actor.get("name")


def _reason(reason, field: str | None = None) -> str:
    text = reason.strip() if isinstance(reason, str) else ""
    if not 1 <= len(text) <= REASON_MAX:
        raise _validation(f"{field or 'reason'} is required (1..{REASON_MAX} characters).", field)
    return text


def quote(
    sport: str,
    type_id: int,
    discount_type_id: int | None,
    custom_discount_amount: int | None = None,
    student_id: int | None = None,
    start_date: date | None = None,
) -> dict:
    """Price from the catalog plus the term if paid today (renewal-aware for `student_id`).

    `start_date` is the admin override only; the blueprint never passes it for anyone else.
    Raises SubscriptionError(VALIDATION) on a bad type/discount.
    """
    sub_type = _get("subscription_types", type_id, sport) if type_id is not None else None
    if not sub_type or not sub_type["is_active"]:
        raise _validation("type_id: subscription type not found or inactive.")
    if discount_type_id is not None and custom_discount_amount is not None:
        raise _validation("use either discount_type_id or custom_discount_amount, not both.", "custom_discount_amount")
    if custom_discount_amount is not None and (
        not isinstance(custom_discount_amount, int) or isinstance(custom_discount_amount, bool)
        or custom_discount_amount < 0
    ):
        raise _validation("custom_discount_amount must be an integer >= 0.")
    discount_amount, discount_name = 0, None
    if discount_type_id is not None:
        discount = _get("discount_types", discount_type_id, sport)
        if not discount or not discount["is_active"]:
            raise _validation("discount_type_id: discount not found or inactive.")
        discount_amount, discount_name = discount["amount"], discount["name"]
    elif custom_discount_amount is not None:
        discount_amount = custom_discount_amount
    base = sub_type["price"]
    if custom_discount_amount is not None and custom_discount_amount > base:
        raise _validation(f"custom_discount_amount must be an integer 0..{base} (the base price).")
    is_renewal = False
    if start_date is None:
        start_date, is_renewal = projected_start(student_id, sport, today())
    return {
        "base_price": base,
        "discount_amount": discount_amount,
        "final_price": max(base - discount_amount, 0),
        "start_date": start_date,
        "end_date": add_months(start_date, sub_type["duration_months"]),
        "is_renewal": is_renewal,
        "type_name": sub_type["name"],
        "duration_months": sub_type["duration_months"],
        "discount_name": discount_name,
    }


def _insert_event(cur, subscription_id: int, kind: str, actor, days=None, reason=None, old_end=None, new_end=None,
                  from_date=None, to_date=None, amount=None, payment_method=None):
    email, name = _actor(actor)
    cur.execute(
        """
        INSERT INTO academy_subscription_events
            (subscription_id, kind, days, reason, old_end_date, new_end_date, actor_email, actor_name,
             from_date, to_date, amount, payment_method)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (subscription_id, kind, days, reason, old_end, new_end, email, name, from_date, to_date, amount,
         payment_method),
    )


def _freezes(events: list[dict]) -> list[dict]:
    """Date-range freezes of one subscription (legacy open-ended 'frozen' events have no range)."""
    return [
        {"from_date": e["from_date"], "to_date": e["to_date"], "days": e["days"], "reason": e["reason"]}
        for e in events
        if e["kind"] == "frozen" and e.get("from_date") is not None
    ]


def _with_events(cur, rows: list[dict]) -> list[dict]:
    if not rows:
        return []
    cur.execute(
        "SELECT * FROM academy_subscription_events WHERE subscription_id = ANY(%s) ORDER BY created_at, id",
        ([r["id"] for r in rows],),
    )
    events: dict[int, list[dict]] = {}
    for event in cur.fetchall():
        events.setdefault(event["subscription_id"], []).append(dict(event))
    out = []
    for r in rows:
        sub_events = events.get(r["id"], [])
        freezes = _freezes(sub_events)
        out.append(
            {**r, "display_state": display_state(r["status"], r["end_date"], freezes), "events": sub_events,
             "freezes": freezes}
        )
    return out


def _check_overlap(
    cur, user_id: int, start: date, end: date, exclude_id: int | None = None, field: str = "start_date",
    ignore_pending: bool = False,
) -> None:
    """409 if [start, end) overlaps another non-cancelled subscription of the student.

    Back-to-back is fine: a renewal may start on the previous end date.
    A single-day subscription (end == start) counts as [start, start + 1 day).
    `ignore_pending` (extend/freeze): skip pending_payment rows with provisional dates; an admin
    start-date override keeps its dates at confirmation, so it still blocks.
    """
    end = max(end, start + timedelta(days=1))
    cur.execute(
        """
        SELECT 1 FROM academy_subscriptions
        WHERE user_id = %s AND id IS DISTINCT FROM %s AND status <> 'cancelled'
          AND NOT (%s AND status = 'pending_payment' AND NOT EXISTS (
              SELECT 1 FROM academy_subscription_events e
              WHERE e.subscription_id = academy_subscriptions.id AND e.kind = 'dates_edited' AND e.reason IS NOT NULL))
          AND start_date < %s AND GREATEST(end_date, start_date + 1) > %s
        LIMIT 1
        """,
        (user_id, exclude_id, ignore_pending, end, start),
    )
    if cur.fetchone():
        raise SubscriptionError(
            "SUBSCRIPTION_OVERLAP", "Dates overlap another subscription of this student.", 409, field
        )


# Subscription rows as the API returns them: the row (type_name, discount_name, created_by_name
# are snapshots on it) plus the student's name/phone and the group name.
_SUB_SELECT = """
    SELECT s.*, u.child_name AS student_name, u.parent_phone, g.group_name
    FROM academy_subscriptions s
    JOIN academy_users u ON u.id = s.user_id
    LEFT JOIN academy_groups g ON g.id = s.group_id
"""


def get_subscription(subscription_id: int) -> dict | None:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(f"{_SUB_SELECT} WHERE s.id = %s", (subscription_id,))
            row = cur.fetchone()
            return _with_events(cur, [dict(row)])[0] if row else None


def create_subscription(
    sport: str,
    student_id: int,
    group_id: int,
    type_id: int,
    payment_method: str,
    actor,
    discount_type_id: int | None = None,
    custom_discount_amount: int | None = None,
    custom_discount_reason: str | None = None,
    comment: str | None = None,
    start_date: date | None = None,
    start_date_reason: str | None = None,
) -> dict:
    """Create a pending_payment subscription with provisional dates (the term if paid today).

    `start_date` is the admin-only override (the blueprint drops it for everyone else) for students
    who already paid outside the system; it needs `start_date_reason` and survives confirmation.
    """
    if payment_method not in PAYMENT_METHODS:
        raise _validation(f"payment_method must be one of {', '.join(PAYMENT_METHODS)}.")
    # The amount itself is validated in quote().
    custom_discount_reason = _reason(custom_discount_reason, field="custom_discount_reason") if custom_discount_amount is not None else None
    if start_date is not None:
        start_date_reason = _reason(start_date_reason, field="start_date_reason")
    if comment is not None and not comment.strip():
        comment = None  # an empty textarea means "no comment"
    if comment is not None and len(comment.strip()) > COMMENT_MAX:
        raise _validation(f"comment must be 1..{COMMENT_MAX} characters.")
    price = quote(sport, type_id, discount_type_id, custom_discount_amount, start_date=start_date or today())
    email, name = _actor(actor)

    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT u.id, u.assigned_group_id, g.group_type
                FROM academy_users u LEFT JOIN academy_groups g ON g.id = u.assigned_group_id
                WHERE u.id = %s
                FOR UPDATE OF u
                """,
                (student_id,),
            )
            student = cur.fetchone()
            if not student or student["group_type"] not in (None, sport):
                raise SubscriptionError("NOT_FOUND", "Student not found.", 404)
            cur.execute("SELECT group_type FROM academy_groups WHERE id = %s", (group_id,))
            group = cur.fetchone()
            group_in_sport = bool(group) and group["group_type"] == sport
            if student["group_type"] is None and not group_in_sport:
                # An ungrouped student joins this sport only through a group of it (spec §5.1 p.7).
                raise _validation("student_id: student is not in this sport; choose a group of this sport.")
            if not group_in_sport:
                raise _validation("group_id: group not found in this sport.")
            cur.execute(
                "SELECT 1 FROM academy_subscriptions WHERE user_id = %s AND sport = %s AND status = 'pending_payment'",
                (student_id, sport),
            )
            if cur.fetchone():
                raise SubscriptionError(
                    "SUBSCRIPTION_OVERLAP", "The student already has a subscription waiting for payment.", 409
                )
            start = start_date
            if start is None:
                start, _ = _projected_start(cur, student_id, sport, today())
            end = add_months(start, price["duration_months"])
            _check_overlap(cur, student_id, start, end)
            if student["assigned_group_id"] != group_id:
                cur.execute(
                    "UPDATE academy_users SET assigned_group_id = %s, updated_at = NOW() WHERE id = %s",
                    (group_id, student_id),
                )
            cur.execute(
                """
                INSERT INTO academy_subscriptions (
                    sport, user_id, group_id, type_id, type_name, duration_months, start_date, end_date,
                    base_price, discount_amount, final_price, discount_name, custom_discount_reason,
                    payment_method, created_by_email, created_by_name
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    sport, student_id, group_id, type_id, price["type_name"], price["duration_months"], start,
                    end, price["base_price"], price["discount_amount"], price["final_price"], price["discount_name"],
                    custom_discount_reason, payment_method, email, name,
                ),
            )
            subscription_id = cur.fetchone()["id"]
            _insert_event(cur, subscription_id, "created", actor, new_end=end)
            if start_date is not None:
                # The reason marks the override: confirm_payment keeps these dates.
                _insert_event(cur, subscription_id, "dates_edited", actor, reason=start_date_reason, new_end=end,
                              from_date=start_date, to_date=end)
            if comment is not None:
                _insert_comment(cur, student_id, comment, actor)
    recompute_subscribed(student_id)
    return get_subscription(subscription_id)


def list_student_subscriptions(student_id: int, sport: str | None = None) -> list[dict]:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                f"""
                {_SUB_SELECT}
                WHERE s.user_id = %s AND (%s::text IS NULL OR s.sport = %s)
                ORDER BY s.start_date DESC, s.id DESC
                """,
                (student_id, sport, sport),
            )
            return _with_events(cur, [dict(r) for r in cur.fetchall()])


def list_subscriptions(sport: str, status: str | None = None) -> list[dict]:
    """Subscriptions of a sport (optionally one status) with the student's name/phone and group."""
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                f"""
                {_SUB_SELECT}
                WHERE s.sport = %s AND (%s::text IS NULL OR s.status = %s)
                ORDER BY s.created_at, s.id
                """,
                (sport, status, status),
            )
            return _with_events(cur, [dict(r) for r in cur.fetchall()])


def _transition(subscription_id: int, allowed: tuple[str, ...], apply, wrong_state="INVALID_STATE") -> dict:
    """Lock the row, check its status (409 `wrong_state` otherwise), run `apply(cur, row)`, recompute `subscribed`."""
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT * FROM academy_subscriptions WHERE id = %s FOR UPDATE", (subscription_id,))
            row = cur.fetchone()
            if not row:
                raise SubscriptionError("NOT_FOUND", "Subscription not found.", 404)
            if row["status"] not in allowed:
                code = wrong_state(row["status"]) if callable(wrong_state) else wrong_state
                raise SubscriptionError(
                    code, f"Subscription is {row['status']}; allowed from: {', '.join(allowed)}.", 409
                )
            apply(cur, row)
    recompute_subscribed(row["user_id"])
    return get_subscription(subscription_id)


def confirm_payment(subscription_id: int, actor, payment_method: str | None = None) -> dict:
    """The money is taken (cash/terminal entered by the manager): the term is fixed from today (spec §5.2).

    An admin start-date override (a 'dates_edited' event with a reason) keeps its dates.
    """
    if payment_method is not None and payment_method not in PAYMENT_METHODS:
        raise _validation(f"payment_method must be one of {', '.join(PAYMENT_METHODS)}.")

    def apply(cur, row):
        email, _ = _actor(actor)
        # Same student lock as create_subscription, so every overlap check of a student is serialized.
        cur.execute("SELECT 1 FROM academy_users WHERE id = %s FOR UPDATE", (row["user_id"],))
        cur.execute(
            "SELECT 1 FROM academy_subscription_events "
            "WHERE subscription_id = %s AND kind = 'dates_edited' AND reason IS NOT NULL LIMIT 1",
            (row["id"],),
        )
        start, end = row["start_date"], row["end_date"]
        if not cur.fetchone():
            start, _ = _projected_start(cur, row["user_id"], row["sport"], today(), exclude_id=row["id"])
            end = add_months(start, row["duration_months"])
        _check_overlap(cur, row["user_id"], start, end, exclude_id=row["id"])
        method = payment_method or row["payment_method"]
        cur.execute(
            """
            UPDATE academy_subscriptions
            SET status = 'active', payment_confirmed_by_email = %s, payment_confirmed_at = NOW(),
                start_date = %s, end_date = %s, payment_method = %s
            WHERE id = %s
            """,
            (email, start, end, method, row["id"]),
        )
        _insert_event(cur, row["id"], "payment_confirmed", actor, old_end=row["end_date"], new_end=end,
                      amount=row["final_price"], payment_method=method)
        # Immutable cash ledger: a snapshot that survives deleting the student (spec §5.2).
        cur.execute(
            """
            INSERT INTO academy_payment_ledger (sport, subscription_id, student_id, student_name, parent_phone,
                group_name, type_name, amount, payment_method, confirmed_by_email, confirmed_by_name)
            SELECT %s, %s, u.id, u.child_name, u.parent_phone,
                   (SELECT group_name FROM academy_groups WHERE id = %s), %s, %s, %s, %s, %s
            FROM academy_users u WHERE u.id = %s
            """,
            (row["sport"], row["id"], row["group_id"], row["type_name"], row["final_price"], method, email,
             _actor(actor)[1], row["user_id"]),
        )

    # A cancelled subscription was never paid, so only active/frozen ones read as "already confirmed".
    return _transition(
        subscription_id, ("pending_payment",), apply,
        wrong_state=lambda status: "INVALID_STATE" if status == "cancelled" else "ALREADY_CONFIRMED",
    )


def cancel(subscription_id: int, reason, actor) -> dict:
    reason = _reason(reason)

    def apply(cur, row):
        cur.execute("UPDATE academy_subscriptions SET status = 'cancelled' WHERE id = %s", (row["id"],))
        _insert_event(cur, row["id"], "cancelled", actor, reason=reason)

    return _transition(subscription_id, ("pending_payment", "active"), apply)


def _shift_end(cur, row, days: int, field: str) -> date:
    """Move end_date by `days`; an overlap 409 names `field` (the dialog's input: days / to_date)."""
    new_end = row["end_date"] + timedelta(days=days)
    if new_end.year > YEAR_MAX:
        raise _validation(f"days: the end date would pass year {YEAR_MAX}.")
    # Same student lock as create_subscription, so every overlap check of a student is serialized.
    cur.execute("SELECT 1 FROM academy_users WHERE id = %s FOR UPDATE", (row["user_id"],))
    _check_overlap(cur, row["user_id"], row["start_date"], new_end, exclude_id=row["id"], field=field,
                   ignore_pending=True)
    cur.execute("UPDATE academy_subscriptions SET end_date = %s WHERE id = %s", (new_end, row["id"]))
    _refresh_pending(cur, row["user_id"], row["sport"])
    return new_end


def _refresh_pending(cur, user_id: int, sport: str) -> None:
    """Re-project the provisional dates of the student's pending renewal (as if paid today).

    Admin start-date overrides keep their dates. confirm_payment recomputes them anyway.
    """
    cur.execute(
        """
        SELECT id, duration_months FROM academy_subscriptions s
        WHERE user_id = %s AND sport = %s AND status = 'pending_payment'
          AND NOT EXISTS (SELECT 1 FROM academy_subscription_events e
                          WHERE e.subscription_id = s.id AND e.kind = 'dates_edited' AND e.reason IS NOT NULL)
        """,
        (user_id, sport),
    )
    for pending in cur.fetchall():
        start, _ = _projected_start(cur, user_id, sport, today(), exclude_id=pending["id"])
        cur.execute(
            "UPDATE academy_subscriptions SET start_date = %s, end_date = %s WHERE id = %s",
            (start, add_months(start, pending["duration_months"]), pending["id"]),
        )


def extend(subscription_id: int, days, reason, actor) -> dict:
    if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= EXTEND_MAX_DAYS:
        raise _validation(f"days must be an integer 1..{EXTEND_MAX_DAYS}.")
    reason = _reason(reason)

    def apply(cur, row):
        new_end = _shift_end(cur, row, days, "days")
        _insert_event(cur, row["id"], "extended", actor, days=days, reason=reason, old_end=row["end_date"],
                      new_end=new_end)

    return _transition(subscription_id, ("active", "frozen"), apply)


def freeze(subscription_id: int, from_date: date, to_date: date, reason, actor) -> dict:
    """Freeze [from_date, to_date] decided up front: end_date moves by its length; status stays active."""
    reason = _reason(reason)
    if from_date > to_date:
        raise _validation("to_date must be on or after from_date.", "to_date")
    days = (to_date - from_date).days + 1

    def apply(cur, row):
        if not row["start_date"] <= from_date <= row["end_date"]:
            raise _validation(
                f"from_date must be within the subscription ({row['start_date']}..{row['end_date']}).", "from_date"
            )
        cur.execute(
            """
            SELECT 1 FROM academy_subscription_events
            WHERE subscription_id = %s AND kind = 'frozen' AND from_date <= %s AND to_date >= %s
            LIMIT 1
            """,
            (row["id"], to_date, from_date),
        )
        if cur.fetchone():
            raise SubscriptionError(
                "INVALID_STATE", "The freeze overlaps an earlier freeze of this subscription.", 409, "from_date"
            )
        new_end = _shift_end(cur, row, days, "to_date")
        _insert_event(cur, row["id"], "frozen", actor, days=days, reason=reason, old_end=row["end_date"],
                      new_end=new_end, from_date=from_date, to_date=to_date)

    return _transition(subscription_id, ("active",), apply)


def recompute_subscribed(user_id: int | None = None) -> None:
    """Mirror subscriptions into academy_users.subscribed (+ that student's trials).

    Only students with at least one subscription whose payment was ever confirmed are
    touched (also after that subscription is cancelled); everyone else keeps the manual
    flag (all pre-launch subscribers, also while their first renewal waits in pending_payment).
    subscribed = an active subscription with end_date >= today exists (a running freeze keeps it active;
    'frozen' is the legacy open-ended status).
    """
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT u.id, u.assigned_group_id, u.parent_phone, u.child_name,
                       EXISTS (
                           SELECT 1 FROM academy_subscriptions s
                           WHERE s.user_id = u.id AND s.status IN ('active', 'frozen') AND s.end_date >= %s
                       ) AS want
                FROM academy_users u
                WHERE EXISTS (
                    SELECT 1 FROM academy_subscriptions s
                    WHERE s.user_id = u.id AND s.payment_confirmed_at IS NOT NULL
                )
                  AND (%s::int IS NULL OR u.id = %s)
                """,
                (today(), user_id, user_id),
            )
            # ponytail: one UPDATE pair per managed student; set-based SQL if academies grow to thousands.
            for user in cur.fetchall():
                cur.execute(
                    "UPDATE academy_users SET subscribed = %s, updated_at = NOW() "
                    "WHERE id = %s AND subscribed IS DISTINCT FROM %s",
                    (user["want"], user["id"], user["want"]),
                )
                # Same trial matching as academy_repo.update_user_subscribed.
                cur.execute(
                    """
                    UPDATE academy_trials SET subscribed = %s, updated_at = NOW()
                    WHERE group_id = %s
                      AND (phone = ANY(%s) OR lower(child_name) = lower(%s))
                      AND subscribed IS DISTINCT FROM %s
                    """,
                    (user["want"], user["assigned_group_id"], phone_variants(user["parent_phone"]),
                     user["child_name"], user["want"]),
                )


def current_subscriptions(user_ids: list[int]) -> dict[int, dict]:
    """Per student: the paid subscription running today, else the pending one, else the latest-ending one.

    `pending_renewal` is the student's pending_payment subscription when it is not the current one.
    """
    if not user_ids:
        return {}
    now = today()
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT DISTINCT ON (user_id) user_id, id, status, start_date, end_date, final_price, payment_method
                FROM academy_subscriptions
                WHERE user_id = ANY(%s) AND status <> 'cancelled'
                ORDER BY user_id, (status IN ('active', 'frozen') AND start_date <= %s AND end_date >= %s) DESC,
                         status = 'pending_payment' DESC, end_date DESC, id DESC
                """,
                (list(user_ids), now, now),
            )
            rows = cur.fetchall()
            cur.execute(
                """
                SELECT DISTINCT ON (user_id) user_id, id, final_price, payment_method, start_date, end_date
                FROM academy_subscriptions
                WHERE user_id = ANY(%s) AND status = 'pending_payment'
                ORDER BY user_id, id DESC
                """,
                (list(user_ids),),
            )
            pending = {r["user_id"]: r for r in cur.fetchall()}
            cur.execute(
                "SELECT * FROM academy_subscription_events WHERE subscription_id = ANY(%s) AND kind = 'frozen' "
                "ORDER BY created_at, id",
                ([r["id"] for r in rows],),
            )
            events: dict[int, list[dict]] = {}
            for event in cur.fetchall():
                events.setdefault(event["subscription_id"], []).append(dict(event))
            result = {}
            for r in rows:
                freezes = _freezes(events.get(r["id"], []))
                result[r["user_id"]] = {
                    "id": r["id"],
                    "status": r["status"],
                    "display_state": display_state(r["status"], r["end_date"], freezes),
                    "start_date": r["start_date"],
                    "end_date": r["end_date"],
                    "final_price": r["final_price"],
                    "payment_method": r["payment_method"],
                    "freezes": freezes,
                }
                renewal = pending.get(r["user_id"])
                result[r["user_id"]]["pending_renewal"] = (
                    {k: v for k, v in renewal.items() if k != "user_id"} if renewal and renewal["id"] != r["id"]
                    else None
                )
            return result


def payments_log(sport: str, day: date) -> dict:
    """Payments confirmed on `day` (Almaty) for the admin's end-of-day cash check, newest first.

    Reads the immutable ledger; `status` is the subscription's current one, or 'deleted'.
    """
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT l.subscription_id, l.student_id, l.student_name, l.parent_phone, l.group_name,
                       l.type_name, COALESCE(s.status, 'deleted') AS status, l.amount, l.payment_method,
                       l.confirmed_by_name, l.confirmed_by_email, l.confirmed_at
                FROM academy_payment_ledger l
                LEFT JOIN academy_subscriptions s ON s.id = l.subscription_id
                WHERE l.sport = %s AND (l.confirmed_at AT TIME ZONE %s)::date = %s
                ORDER BY l.confirmed_at DESC, l.id DESC
                """,
                (sport, config.BOOKING_TIMEZONE, day),
            )
            payments = [dict(r) for r in cur.fetchall()]
    totals = dict.fromkeys(PAYMENT_METHODS, 0)
    for p in payments:
        totals[p["payment_method"]] = totals.get(p["payment_method"], 0) + p["amount"]
    totals["total"] = sum(p["amount"] for p in payments)
    return {"payments": payments, "totals": totals}


def current_subscription(user_id: int) -> dict | None:
    return current_subscriptions([user_id]).get(user_id)


# ---------------------------------------------------------------- comments


ATTACHMENT_MAX_BYTES = 5 * 1024 * 1024
_MAGIC = ((b"\xff\xd8\xff", "image/jpeg"), (b"\x89PNG\r\n\x1a\n", "image/png"), (b"%PDF-", "application/pdf"))
ATTACHMENT_MIMES = ("image/jpeg", "image/png", "image/webp", "application/pdf")


def _sniff_mime(data: bytes) -> str | None:
    """The real type from the magic bytes; the client's declared mime is not trusted."""
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return next((mime for magic, mime in _MAGIC if data.startswith(magic)), None)


def _decode_attachment(attachment) -> tuple[bytes, str, str]:
    """{name, mime, base64} -> (bytes, sniffed mime, safe name). Raises VALIDATION."""
    if not isinstance(attachment, dict) or not isinstance(attachment.get("base64"), str):
        raise _validation("attachment must be {name, mime, base64}.")
    if attachment.get("mime") not in (None, *ATTACHMENT_MIMES):
        raise _validation(f"attachment: allowed types are {', '.join(ATTACHMENT_MIMES)}.")
    raw = attachment["base64"]
    raw = raw.split(",", 1)[1] if raw.startswith("data:") else raw  # tolerate a data: URL
    if len(raw) > ATTACHMENT_MAX_BYTES * 4 // 3 + 4:
        raise _validation("attachment: file is larger than 5 MB.")
    try:
        data = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        raise _validation("attachment: base64 is invalid.") from None
    if len(data) > ATTACHMENT_MAX_BYTES:
        raise _validation("attachment: file is larger than 5 MB.")
    mime = _sniff_mime(data)
    if mime is None:
        raise _validation(f"attachment: allowed types are {', '.join(ATTACHMENT_MIMES)}.")
    name = os.path.basename(str(attachment.get("name") or "").replace("\\", "/"))
    # Control characters (CR/LF) would break the download's Content-Disposition header.
    name = "".join(ch for ch in name if ch.isprintable()).strip()[:200] or "attachment"
    return data, mime, name


def _comment_out(row: dict) -> dict:
    row = dict(row)
    path, mime, name = row.pop("attachment_path", None), row.pop("attachment_mime", None), row.pop(
        "attachment_name", None)
    row["attachment"] = {"name": name, "mime": mime} if path else None
    return row


_COMMENT_COLS = "id, user_id, text, author_email, author_name, created_at, attachment_path, attachment_mime, " \
    "attachment_name"


def _insert_comment(cur, user_id: int, text: str, actor, attachment: tuple[str, str, str] | None = None) -> dict:
    email, name = _actor(actor)
    path, mime, file_name = attachment or (None, None, None)
    cur.execute(
        f"""
        INSERT INTO academy_student_comments
            (user_id, text, author_email, author_name, attachment_path, attachment_mime, attachment_name)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        RETURNING {_COMMENT_COLS}
        """,
        (user_id, text.strip(), email, name, path, mime, file_name),
    )
    return _comment_out(cur.fetchone())


def add_comment(user_id: int, text: str, actor, attachment=None) -> dict:
    """Append a comment (append-only: there is no update or delete).

    `attachment` is {name, mime, base64}: JPEG/PNG/WEBP/PDF by magic bytes, up to 5 MB.
    """
    if not isinstance(text, str) or not 1 <= len(text.strip()) <= COMMENT_MAX:
        raise _validation(f"text must be 1..{COMMENT_MAX} characters.")
    stored = None
    if attachment is not None:
        data, mime, name = _decode_attachment(attachment)
        stored = (academy_attachments.save(data), mime, name)
    try:
        with _conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                return _insert_comment(cur, user_id, text, actor, stored)
    except Exception:
        if stored:
            academy_attachments.delete(stored[0])
        raise


def list_comments(user_id: int) -> list[dict]:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                f"SELECT {_COMMENT_COLS} FROM academy_student_comments WHERE user_id = %s "
                "ORDER BY created_at DESC, id DESC",
                (user_id,),
            )
            return [_comment_out(r) for r in cur.fetchall()]


def get_attachment(comment_id: int, sport: str | None = None) -> tuple[bytes, str, str] | None:
    """(bytes, mime, name) of a comment's file, scoped to the student's sport. None if absent."""
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT c.attachment_path, c.attachment_mime, c.attachment_name
                FROM academy_student_comments c
                JOIN academy_users u ON u.id = c.user_id
                LEFT JOIN academy_groups g ON g.id = u.assigned_group_id
                WHERE c.id = %s AND c.attachment_path IS NOT NULL AND (%s::text IS NULL OR g.group_type = %s)
                """,
                (comment_id, sport, sport),
            )
            row = cur.fetchone()
    if not row:
        return None
    try:
        return academy_attachments.load(row["attachment_path"]), row["attachment_mime"], row["attachment_name"]
    except FileNotFoundError:
        return None


# ---------------------------------------------------------------- archive / delete


def kz_phone_key(phone: str | None) -> str:
    """Canonical KZ digits: 87011234567 / +7 701 123 45 67 / 7011234567 -> 77011234567."""
    digits = normalize_phone(phone)
    if len(digits) == 11 and digits[0] == "8":
        return "7" + digits[1:]
    return "7" + digits if len(digits) == 10 else digits


def kz_phone_variants(phone: str | None) -> list[str]:
    """phone_variants plus the local 8-prefix spelling, so 8701... and +7701... match."""
    key = kz_phone_key(phone)
    local = ["8" + key[1:]] if len(key) == 11 and key[0] == "7" else []
    return list(dict.fromkeys([*phone_variants(phone), *phone_variants(key), *local]))


def set_archived(student_id: int, archived: bool, actor) -> dict | None:
    """Archive (keeps the first archived_at) or restore. None if the student is missing."""
    email, _ = _actor(actor)
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            if archived:
                cur.execute(
                    """
                    UPDATE academy_users
                    SET archived_at = COALESCE(archived_at, NOW()), archived_by_email = COALESCE(
                        CASE WHEN archived_at IS NULL THEN %s END, archived_by_email), updated_at = NOW()
                    WHERE id = %s
                    RETURNING id AS student_id, archived_at
                    """,
                    (email, student_id),
                )
            else:
                cur.execute(
                    """
                    UPDATE academy_users SET archived_at = NULL, archived_by_email = NULL, updated_at = NOW()
                    WHERE id = %s
                    RETURNING id AS student_id, archived_at
                    """,
                    (student_id,),
                )
            row = cur.fetchone()
            return dict(row) if row else None


def delete_student(student_id: int, actor_is_admin: bool) -> None:
    """Delete a student with subscriptions, events and comments (FK cascade) and their files.

    The payment ledger has no FK, so the day's cash log keeps the student's payments.

    A non-admin is refused (409 STUDENT_HAS_PAYMENTS) when the student has a subscription
    whose payment was confirmed, or a confirmed academy_payments row matching phone,
    child name and sport.
    """
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT u.id, u.parent_phone, u.child_name, g.group_type
                FROM academy_users u LEFT JOIN academy_groups g ON g.id = u.assigned_group_id
                WHERE u.id = %s
                FOR UPDATE OF u
                """,
                (student_id,),
            )
            student = cur.fetchone()
            if not student:
                raise SubscriptionError("NOT_FOUND", "Student not found.", 404)
            if not actor_is_admin:
                cur.execute(
                    """
                    SELECT EXISTS (
                        SELECT 1 FROM academy_subscriptions
                        WHERE user_id = %s AND payment_confirmed_at IS NOT NULL
                    ) OR EXISTS (
                        SELECT 1 FROM academy_payments
                        WHERE confirmed AND group_type = %s AND parent_phone = ANY(%s)
                          AND lower(child_name) = lower(%s)
                    ) AS paid
                    """,
                    (student_id, student["group_type"], kz_phone_variants(student["parent_phone"]),
                     student["child_name"]),
                )
                if cur.fetchone()["paid"]:
                    raise SubscriptionError(
                        "STUDENT_HAS_PAYMENTS", "Student has confirmed payments; only an admin can delete.", 409
                    )
            cur.execute(
                "SELECT attachment_path FROM academy_student_comments "
                "WHERE user_id = %s AND attachment_path IS NOT NULL",
                (student_id,),
            )
            files = [r["attachment_path"] for r in cur.fetchall()]
            cur.execute("UPDATE academy_trials SET user_id = NULL WHERE user_id = %s", (student_id,))
            cur.execute("DELETE FROM academy_users WHERE id = %s", (student_id,))
    for name in files:  # only after the commit: a rollback must not lose files
        academy_attachments.delete(name)


# ---------------------------------------------------------------- academy clients

_UNSET = object()
PARENT_NAME_MAX = 200


def _audit(cur, entity: str, entity_id, field: str, old, new, actor) -> None:
    email, name = _actor(actor)
    cur.execute(
        """
        INSERT INTO academy_client_changes (entity, entity_id, field, old_value, new_value, actor_email, actor_name)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        """,
        (entity, str(entity_id), field, None if old is None else str(old), None if new is None else str(new),
         email, name),
    )


def clean_parent_name(value) -> str | None:
    if value is not None and not isinstance(value, str):
        raise _validation("parent_name must be a string.")
    value = (value or "").strip() or None
    if value and len(value) > PARENT_NAME_MAX:
        raise _validation(f"parent_name must be at most {PARENT_NAME_MAX} characters.")
    return value


def _phone_taken(cur, phone: str) -> bool:
    """Any spelling of `phone` already used by an academy parent (any sport) or a customer."""
    variants = kz_phone_variants(phone)
    cur.execute(
        "SELECT EXISTS (SELECT 1 FROM academy_users WHERE parent_phone = ANY(%s)) "
        "OR EXISTS (SELECT 1 FROM customers WHERE phone = ANY(%s)) AS taken",
        (variants, variants),
    )
    return cur.fetchone()["taken"]


def phone_taken(phone: str) -> bool:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            return _phone_taken(cur, phone)


def update_client(sport: str, phone: str, actor, parent_name=_UNSET, new_phone=None) -> dict:
    """Edit an academy client (the parent behind `phone`) in one transaction.

    parent_name applies to every student with that phone in this sport. new_phone is the
    same person, so it moves everywhere: academy_users (all sports), academy_trials,
    academy_payments and customers. 409 PHONE_TAKEN if the new phone belongs to anyone else.
    """
    if parent_name is _UNSET and new_phone is None:
        raise _validation("parent_name or new_phone is required.")
    if parent_name is not _UNSET:
        parent_name = clean_parent_name(parent_name)
    old_key, new_key = kz_phone_key(phone), None
    if new_phone is not None:
        new_key = kz_phone_key(new_phone) if isinstance(new_phone, str) else ""
        if not 11 <= len(new_key) <= 15:
            raise _validation("new_phone must be a phone number.")
    old = kz_phone_variants(phone)
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT u.id, u.parent_name
                FROM academy_users u JOIN academy_groups g ON g.id = u.assigned_group_id
                WHERE g.group_type = %s AND u.parent_phone = ANY(%s)
                ORDER BY u.id
                FOR UPDATE OF u
                """,
                (sport, old),
            )
            students = cur.fetchall()
            if not students or not old_key:
                raise SubscriptionError("NOT_FOUND", "Client not found.", 404)
            ids = [r["id"] for r in students]
            if parent_name is not _UNSET:
                cur.execute(
                    "UPDATE academy_users SET parent_name = %s, updated_at = NOW() "
                    "WHERE id = ANY(%s) AND parent_name IS DISTINCT FROM %s",
                    (parent_name, ids, parent_name),
                )
                if cur.rowcount:
                    old_name = next((r["parent_name"] for r in students if r["parent_name"]), None)
                    _audit(cur, "customer", old_key, "parent_name", old_name, parent_name, actor)
            phone_now = old_key
            if new_key and new_key != old_key:
                if _phone_taken(cur, new_key):
                    raise SubscriptionError(
                        "PHONE_TAKEN", "This phone already belongs to another client.", 409, "new_phone"
                    )
                cur.execute("UPDATE academy_users SET parent_phone = %s, updated_at = NOW() WHERE parent_phone = ANY(%s)",
                            (new_key, old))
                cur.execute("UPDATE academy_trials SET phone = %s, updated_at = NOW() WHERE phone = ANY(%s)",
                            (new_key, old))
                cur.execute("UPDATE academy_payments SET parent_phone = %s, updated_at = NOW() "
                            "WHERE parent_phone = ANY(%s)", (new_key, old))
                # customers.phone is UNIQUE: if legacy rows hold several spellings of the old
                # number, move only one (the canonical spelling first); the rest stay as they are.
                cur.execute(
                    """
                    UPDATE customers SET phone = %s, updated_at = NOW()
                    WHERE id = (SELECT id FROM customers WHERE phone = ANY(%s) ORDER BY phone <> %s, id LIMIT 1)
                    """,
                    (new_key, old, old_key),
                )
                _audit(cur, "customer", old_key, "phone", old_key, new_key, actor)
                phone_now = new_key
            cur.execute("SELECT parent_name FROM academy_users WHERE id = %s", (ids[0],))
            return {"phone": phone_now, "parent_name": cur.fetchone()["parent_name"], "student_ids": ids}


_STUDENT_AUDITED = ("child_name", "child_birth_year", "child_birth_date", "parent_name", "parent_phone")


def student_snapshot(student_id: int) -> dict | None:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(f"SELECT {', '.join(_STUDENT_AUDITED)} FROM academy_users WHERE id = %s", (student_id,))
            row = cur.fetchone()
            return dict(row) if row else None


def update_student_profile(student_id: int, **fields) -> None:
    """parent_name / child_birth_date; a birth date also sets child_birth_year."""
    data = {k: v for k, v in fields.items() if k in ("parent_name", "child_birth_date")}
    if data.get("child_birth_date") is not None:
        data["child_birth_year"] = data["child_birth_date"].year
    if not data:
        return
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE academy_users SET {', '.join(f'{k} = %s' for k in data)}, updated_at = NOW() WHERE id = %s",
                [*data.values(), student_id],
            )


def log_student_changes(student_id: int, before: dict, actor) -> None:
    """One academy_client_changes row per audited field that differs from `before`."""
    after = student_snapshot(student_id) or {}
    with _conn() as conn:
        with conn.cursor() as cur:
            for field in _STUDENT_AUDITED:
                if before.get(field) != after.get(field):
                    _audit(cur, "student", student_id, field, before.get(field), after.get(field), actor)

