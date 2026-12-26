from datetime import datetime

import psycopg2
import psycopg2.extras
import psycopg2.pool

from integrations.repo.postgres import _conn
from integrations.repo.utils import normalize_phone, phone_variants, same_child_name
from utils import today_almaty

'''
groups --> users --> trials
'''

_BOT_CONTENT_DEFAULT = {
    "prices": {
        "trial": "",
        "full": "",
        "discounted": "",
    },
    "kaspiLink": "",
    "adminPhone": "",
    "whatsappNumber": "",
    "paymentDay": "",
    "faq": [],
}

_CHECK_STATUS_ALIASES = {
    "read": "Оқылды",
    "оқылды": "Оқылды",
    "Оқылды": "Оқылды",
    "blurry": "Бұлдыр",
    "бұлдыр": "Бұлдыр",
    "Бұлдыр": "Бұлдыр",
    "amount_mismatch": "Тексеру керек",
    "тексеру керек": "Тексеру керек",
    "Тексеру керек": "Тексеру керек",
    "manual": "Қолмен тексеру",
    "қолмен тексеру": "Қолмен тексеру",
    "Қолмен тексеру": "Қолмен тексеру",
}


def _normalize_check_status(value: str | None) -> str:
    if value is None:
        return "Қолмен тексеру"
    return _CHECK_STATUS_ALIASES.get(str(value).strip(), str(value).strip())

# ----------------------------GROUPS

def create_or_update_group(
    group_name: str,
    group_type: str,
    max_cap: int | None = None,
    is_active: bool = True,
    birth_years: list[int] | None = None,
    location: str | None = None,
    level: str | list[str] | None = None,
    levels: list[str] | None = None,
    age_min: int | None = None,
    age_max: int | None = None,
    shift: str | None = None,
    trainer: str | None = None,
    audience: str | None = None,
) -> int:
    if levels is None and level is not None:
        levels = [level] if isinstance(level, str) else level
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                INSERT INTO academy_groups
                    (group_name, group_type, max_cap, is_active, birth_years, location, level, age_min, age_max, shift, trainer, audience)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, COALESCE(%s, 'child'))
                ON CONFLICT (group_name, group_type)
                DO UPDATE SET
                    max_cap = EXCLUDED.max_cap,
                    is_active = EXCLUDED.is_active,
                    birth_years = COALESCE(EXCLUDED.birth_years, academy_groups.birth_years),
                    location = COALESCE(EXCLUDED.location, academy_groups.location),
                    level = COALESCE(EXCLUDED.level, academy_groups.level),
                    age_min = COALESCE(EXCLUDED.age_min, academy_groups.age_min),
                    age_max = COALESCE(EXCLUDED.age_max, academy_groups.age_max),
                    shift = COALESCE(EXCLUDED.shift, academy_groups.shift),
                    trainer = COALESCE(EXCLUDED.trainer, academy_groups.trainer),
                    audience = COALESCE(%s, academy_groups.audience)
                RETURNING id
                """,
                (group_name, group_type, max_cap, is_active, birth_years, location, levels, age_min, age_max, shift, trainer,
                 audience, audience),
            )

            row = cur.fetchone()
            return row["id"]

def on_manual_group_edit(
        group_id: int,
        group_name: str | None = None,
        max_cap : str | None = None,
        level: str | list[str] | None = None,
        levels: list[str] | None = None,
        age_min: int | None = None,
        age_max: int | None = None,
        shift: str | None = None,
        is_active: bool | None = None,
        trainer: str | None = None,
        audience: str | None = None,
) -> dict:
    fields = []
    values = []

    if group_name is not None:
        fields.append("group_name = %s")
        values.append(group_name)
    if max_cap is not None:
        fields.append("max_cap = %s")
        values.append(max_cap)
    if levels is None and level is not None:
        levels = [level] if isinstance(level, str) else level
    if levels is not None:
        if not isinstance(levels, list) or any(v not in {"Beginner", "Intermediate", "Advanced"} for v in levels):
            return {
                'ok': False,
                'code': 'INVALID_LEVEL',
                'message': 'levels must contain only Beginner, Intermediate, or Advanced'
            }
        fields.append("level = %s")
        values.append(levels)
    if age_min is not None:
        fields.append("age_min = %s")
        values.append(age_min)
    if age_max is not None:
        fields.append("age_max = %s")
        values.append(age_max)
    if shift is not None:
        fields.append("shift = %s")
        values.append(shift)
    if is_active is not None:
        fields.append("is_active = %s")
        values.append(is_active)
    if trainer is not None:
        fields.append("trainer = %s")
        values.append(trainer)
    if audience is not None:
        fields.append("audience = %s")
        values.append(audience)

    if not fields:
        return {
            'ok': False,
            "code": "NO_FIELDS",
            "message": "No fields to update"
        }

    values.append(group_id)

    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                f"""
                UPDATE academy_groups 
                SET {", ".join(fields)},
                updated_at = NOW() 
                WHERE id = %s
                RETURNING id
                """, values,
            )

            row = cur.fetchone()

            if not row:
                return {
                    'ok': False,
                    'code': 'NOT FOUND',
                    'message': 'Group not found'
                }

            return {
                'ok': True,
                'group_id': row['id']
            }


def on_manual_group_schedule_edit(
        group_id: int,
        training_day: int,
        new_training_day: int | None = None,
        time_start: str | None = None,
        time_end: str | None = None,
        field: int | None = None,
        field_provided: bool = False,
) -> dict:
    fields = []
    values = []

    if new_training_day is not None:
        fields.append("training_day = %s")
        values.append(new_training_day)
    if time_start is not None:
        fields.append("time_start = %s")
        values.append(time_start)
    if time_end is not None:
        fields.append("time_end = %s")
        values.append(time_end)
    if field_provided:
        fields.append("field = %s")
        values.append(field)

    if not fields:
        return {
            'ok': False,
            'code': 'NO_FIELDS',
            'message': 'No schedule fields to update'
        }

    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT id, time_start, time_end
                FROM academy_group_schedules
                WHERE group_id = %s
                  AND training_day = %s
                FOR UPDATE
                """,
                (group_id, training_day)
            )
            rows = cur.fetchall()

            if not rows:
                return {
                    'ok': False,
                    'code': 'SCHEDULE_NOT_FOUND',
                    'message': 'Group schedule not found'
                }

            if len(rows) > 1:
                return {
                    'ok': False,
                    'code': 'AMBIGUOUS_SCHEDULE',
                    'message': 'Multiple schedules found for this group and training day'
                }

            existing = rows[0]
            next_training_day = new_training_day if new_training_day is not None else training_day
            next_start = time_start if time_start is not None else str(existing['time_start'])[:5]
            next_end = time_end if time_end is not None else str(existing['time_end'])[:5]
            if next_training_day < 0 or next_training_day > 6:
                return {
                    'ok': False,
                    'code': 'INVALID_WEEKDAY',
                    'message': 'training_day must be between 0 and 6'
                }
            if datetime.strptime(str(next_start)[:5], "%H:%M") >= datetime.strptime(str(next_end)[:5], "%H:%M"):
                return {
                    'ok': False,
                    'code': 'INVALID_TIME',
                    'message': 'time_start must be before time_end'
                }

            cur.execute(
                """
                SELECT id
                FROM academy_group_schedules
                WHERE group_id = %s
                  AND training_day = %s
                  AND time_start = %s
                  AND time_end = %s
                  AND id <> %s
                """,
                (group_id, next_training_day, next_start, next_end, existing['id'])
            )
            if cur.fetchone():
                return {
                    'ok': False,
                    'code': 'SCHEDULE_CONFLICT',
                    'message': 'A schedule with this weekday and time already exists'
                }

            values.extend([group_id, training_day])
            cur.execute(
                f"""
                UPDATE academy_group_schedules
                SET {", ".join(fields)},
                    updated_at = NOW()
                WHERE group_id = %s
                  AND training_day = %s
                RETURNING id, group_id, training_day, time_start, time_end, field
                """,
                values,
            )
            row = cur.fetchone()
            return {
                'ok': True,
                'group_id': row['group_id'],
                'schedule_id': row['id'],
                'training_day': row['training_day'],
                'time_start': row['time_start'],
                'time_end': row['time_end'],
                'field': row['field'],
            }


def setting_training_time(group_id: int, training_day: int, time_start: str, time_end: str, field: int | None = None):
    if training_day < 0 or training_day > 6:
        raise ValueError("training_day must be between 0 and 6")
    if datetime.strptime(str(time_start)[:5], "%H:%M") >= datetime.strptime(str(time_end)[:5], "%H:%M"):
        raise ValueError("time_start must be before time_end")
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                INSERT INTO academy_group_schedules (group_id, training_day, time_start, time_end, field)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (group_id, training_day, time_start, time_end) DO UPDATE SET group_id     = EXCLUDED.group_id,
                                                                                         training_day = EXCLUDED.training_day,
                                                                                         time_start   = EXCLUDED.time_start,
                                                                                         time_end     = EXCLUDED.time_end,
                                                                                         field        = EXCLUDED.field,
                                                                                         updated_at   = NOW()
                    RETURNING id

                """, (group_id, training_day, time_start, time_end, field,)
            )
            row = cur.fetchone()
            return row["id"] if row else None


def replace_group_schedules(group_id: int, schedules: list[dict]) -> list[dict] | None:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT id FROM academy_groups WHERE id = %s FOR UPDATE",
                (group_id,),
            )
            if not cur.fetchone():
                return None

            cur.execute(
                "DELETE FROM academy_group_schedules WHERE group_id = %s",
                (group_id,),
            )

            rows = []
            for schedule in schedules:
                cur.execute(
                    """
                    INSERT INTO academy_group_schedules (group_id, training_day, time_start, time_end, field)
                    VALUES (%s, %s, %s, %s, %s)
                    RETURNING id, group_id, training_day, time_start, time_end, field
                    """,
                    (
                        group_id,
                        schedule["training_day"],
                        schedule["time_start"],
                        schedule["time_end"],
                        schedule.get("field"),
                    ),
                )
                rows.append(dict(cur.fetchone()))

            return rows


def bot_group_type(bot_name: str) -> str:
    return "boxing" if bot_name == "dopsy_boxing" else "football"


def get_closed_dates(bot_name: str) -> dict:
    """{date: note} of this bot's upcoming days without training
    (academy_closed_dates; a row without group_type closes both academies)."""
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT closed_on, note FROM academy_closed_dates
                WHERE closed_on >= %s AND (group_type IS NULL OR group_type = %s)
                """, (today_almaty(), bot_group_type(bot_name))
            )
            return {row[0]: row[1] for row in cur.fetchall()}


def get_groups_info(bot_name: str, audience: str | None = None):
    """Every active training slot for this bot's curriculum.

    group_name/max_cap/curr_cap ride along so the LLM trial flow can name a
    class and reject a full one without a second round-trip per candidate.
    `audience` ('child' / 'adult') narrows to that kind of group; None = all.
    """
    group_type = bot_group_type(bot_name)
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT s.group_id, s.training_day, s.time_start, s.time_end, s.field,
                       g.group_name, g.group_type, g.max_cap, g.curr_cap,
                       g.birth_years, g.location, g.level, g.age_min, g.age_max,
                       g.shift, g.trainer, g.is_active, g.ignore_days
                FROM academy_group_schedules s
                JOIN academy_groups g ON g.id = s.group_id
                WHERE g.group_type = %s AND g.is_active = TRUE
                  AND (%s::text IS NULL OR g.audience = %s)
                """, (group_type, audience, audience)
            )
            return [dict(row) for row in cur.fetchall()]


def get_existing_trial_draft(phone: str, bot_name: str) -> dict | None:
    group_type = bot_group_type(bot_name)
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT t.*
                FROM academy_trials t
                LEFT JOIN academy_groups g ON g.id = t.group_id
                WHERE t.phone = ANY(%s)
                  AND t.state = 'draft'
                  AND (t.group_type = %s
                       -- Drafts created before group_type was filled in.
                       OR (t.group_type IS NULL AND (t.group_id IS NULL OR g.group_type = %s)))
                ORDER BY t.updated_at DESC, t.id DESC
                LIMIT 1
                """,
                (phone_variants(phone), group_type, group_type),
            )
            row = cur.fetchone()
            return dict(row) if row else None


def get_groups_for_refresh(group_type: str) -> list[dict]:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT g.id, g.group_name, g.max_cap, g.curr_cap, g.birth_years, g.location, g.level,
                       g.age_min, g.age_max, g.shift, g.trainer, g.is_active, g.audience,
                       s.id AS schedule_id, s.training_day, s.time_start AS time_start, s.time_end AS time_end, s.field
                FROM academy_groups g
                LEFT JOIN academy_group_schedules s
                ON s.group_id = g.id
                WHERE g.group_type = %s
                  AND g.is_active = TRUE
                ORDER BY g.id, s.training_day, s.time_start
                """,
                (group_type,)
            )

            return [dict(row) for row in cur.fetchall()]


def get_all_groups_for_frontend() -> list[dict]:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT g.id, g.group_name, g.group_type, g.max_cap, g.curr_cap,
                       g.birth_years, g.location, g.level, g.age_min, g.age_max,
                       g.shift, g.trainer, g.is_active, g.audience,
                       s.id AS schedule_id, s.training_day, s.time_start AS time_start, s.time_end AS time_end, s.field
                FROM academy_groups g
                LEFT JOIN academy_group_schedules s
                  ON s.group_id = g.id
                ORDER BY g.group_type, g.id, s.training_day, s.time_start
                """
            )
            return [dict(row) for row in cur.fetchall()]


def get_groups_by_type_for_frontend(group_type: str) -> list[dict]:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT g.id, g.group_name, g.group_type, g.max_cap, g.curr_cap,
                       g.birth_years, g.location, g.level, g.age_min, g.age_max,
                       g.shift, g.trainer, g.is_active, g.audience,
                       g.trainer_id, tr.full_name AS trainer_full_name,
                       g.assistant_trainer_id, at.full_name AS assistant_trainer_full_name,
                       s.id AS schedule_id, s.training_day, s.time_start AS time_start, s.time_end AS time_end, s.field
                FROM academy_groups g
                LEFT JOIN academy_group_schedules s
                  ON s.group_id = g.id
                LEFT JOIN academy_trainers tr ON tr.id = g.trainer_id
                LEFT JOIN academy_trainers at ON at.id = g.assistant_trainer_id
                WHERE g.group_type = %s
                ORDER BY g.id, s.training_day, s.time_start
                """,
                (group_type,),
            )
            return [dict(row) for row in cur.fetchall()]


def get_group_by_id(group_id: int) -> dict | None:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT * FROM academy_groups WHERE id = %s
                """,
                (group_id,)
            )
            row = cur.fetchone()
            return dict(row) if row else None


def deactivate_group_repo(group_id: int) -> dict:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                UPDATE academy_groups
                SET is_active = false,
                    updated_at = NOW()
                WHERE id = %s
                RETURNING id
                """,
                (group_id,),
            )
            row = cur.fetchone()
            if not row:
                return {"ok": False, "code": "NOT_FOUND", "message": "Group not found"}
            return {"ok": True, "group_id": row["id"]}


def get_trial(trial_id: int) -> dict | None:
    """Return a single trial with full detail, or None."""
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                        SELECT *
                        FROM academy_trials
                        WHERE id = %s
                        """, (trial_id,))
            row = cur.fetchone()
            return dict(row) if row else None


def get_trials_by_curriculum(curriculum: str) -> list[dict] | None:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT *
                FROM academy_trials
                WHERE curriculum = %s
                """, (curriculum,)
            )
            trials = cur.fetchall()
            return [dict(trial) for trial in trials]


def get_all_user_trials(user_id: int) -> list[dict] | None:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT t.id,
                       t.child_name,
                       t.child_birth_year,
                       t.language,
                       t.phone,
                       t.group_id,
                       t.trial_day,
                       t.start_time,
                       t.end_time,
                       t.state,
                       t.notes,
                       t.attended,
                       t.subscribed
                FROM academy_users u
                JOIN academy_trials t
                  ON t.group_id = u.assigned_group_id
                 AND (
                     t.phone = u.parent_phone
                     OR lower(t.child_name) = lower(u.child_name)
                 )
                WHERE u.id = %s
                ORDER BY t.trial_day, t.start_time, t.id
                """, (user_id,)
            )
            trials = cur.fetchall()
            return [dict(trial) for trial in trials]


def get_trials_by_type(group_type: str):
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT t.id,
                       t.child_name,
                       t.child_birth_year,
                       t.language,
                       t.phone,
                       t.group_id,
                       t.trial_day,
                       t.start_time,
                       t.end_time,
                       t.state,
                       t.notes,
                       t.attended,
                       t.subscribed,
                       t.audience
                FROM academy_trials t
                         JOIN academy_groups g ON t.group_id = g.id
                WHERE NOT t.is_test
                  AND g.group_type = %s
                  AND t.state = 'confirmed'

                """, (group_type,)
            )
            trials = cur.fetchall()
            return [dict(trial) for trial in trials]


def get_users_by_assigned_group(group_id: int) -> list[dict]:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT u.id,
                       u.child_name,
                       u.child_birth_year,
                       u.parent_phone,
                       u.total_trials,
                       u.assigned_group_id,
                       u.subscribed,
                       u.experience,
                       u.school_shift,
                       g.group_name AS assigned_group_name,
                       g.group_type AS assigned_group_type
                FROM academy_users u
                LEFT JOIN academy_groups g ON g.id = u.assigned_group_id
                WHERE NOT u.is_test AND u.assigned_group_id = %s
                ORDER BY u.child_name, u.id
                """,
                (group_id,)
            )
            return [dict(row) for row in cur.fetchall()]


def get_user_by_id(user_id: int) -> dict | None:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT u.id,
                       u.child_name,
                       u.child_birth_year,
                       u.parent_phone,
                       u.total_trials,
                       u.assigned_group_id,
                       u.subscribed,
                       u.experience,
                       u.school_shift,
                       u.parent_name,
                       u.child_birth_date,
                       u.archived_at,
                       g.group_name AS assigned_group_name,
                       g.group_type AS assigned_group_type
                FROM academy_users u
                LEFT JOIN academy_groups g ON g.id = u.assigned_group_id
                WHERE u.id = %s
                """,
                (user_id,)
            )
            row = cur.fetchone()
            return dict(row) if row else None


def create_user(
    *,
    child_name: str,
    assigned_group_id: int | None = None,
    child_birth_year: int | None = None,
    parent_phone: str | None = None,
    total_trials: int = 0,
    subscribed: bool = False,
    experience: str | None = None,
    school_shift: str | None = None,
) -> dict:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                INSERT INTO academy_users (
                    child_name,
                    child_birth_year,
                    parent_phone,
                    total_trials,
                    assigned_group_id,
                    subscribed,
                    experience,
                    school_shift
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    child_name,
                    child_birth_year,
                    normalize_phone(parent_phone) or None,
                    total_trials,
                    assigned_group_id,
                    subscribed,
                    experience,
                    school_shift,
                ),
            )
            user_id = cur.fetchone()["id"]

    return get_user_by_id(user_id)


def update_user(user_id: int, **patch) -> dict | None:
    allowed = {
        "child_name",
        "child_birth_year",
        "parent_phone",
        "total_trials",
        "assigned_group_id",
        "subscribed",
        "experience",
        "school_shift",
    }
    fields = []
    values = []
    for key, value in patch.items():
        if key not in allowed:
            continue
        if key == "parent_phone":
            value = normalize_phone(value) or None
        fields.append(f"{key} = %s")
        values.append(value)

    if not fields:
        return get_user_by_id(user_id)

    values.append(user_id)
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                f"""
                UPDATE academy_users
                SET {", ".join(fields)},
                    updated_at = NOW()
                WHERE id = %s
                RETURNING id,
                          child_name,
                          child_birth_year,
                          parent_phone,
                          total_trials,
                          assigned_group_id,
                          subscribed,
                          experience,
                          school_shift
                """,
                values,
            )
            user = cur.fetchone()
            if not user:
                return None

            if "subscribed" in patch:
                cur.execute(
                    """
                    UPDATE academy_trials
                    SET subscribed = %s,
                        updated_at = NOW()
                    WHERE group_id = %s
                      AND (
                          phone = ANY(%s)
                          OR lower(child_name) = lower(%s)
                      )
                    """,
                    (
                        user["subscribed"],
                        user["assigned_group_id"],
                        phone_variants(user["parent_phone"]),
                        user["child_name"],
                    ),
                )
            return dict(user)


def _identity_clause(alias: str = "u") -> str:
    return f"""
        (
            ({alias}.parent_phone IS NOT NULL AND {alias}.parent_phone <> '' AND {alias}.parent_phone = ANY(%s))
            OR lower({alias}.child_name) = lower(%s)
        )
    """


def _current_group_type(cur, group_id: int | None) -> str | None:
    if group_id is None:
        return None
    cur.execute("SELECT group_type FROM academy_groups WHERE id = %s", (group_id,))
    row = cur.fetchone()
    return row["group_type"] if row else None


def assign_user_to_group(user_id: int, group_id: int) -> dict | None:
    """Assign a child identity to a group, allowing one assignment per sport.

    If the selected row is already assigned to another sport, a sibling
    academy_users row is created for the new sport so the same child can belong
    to both football and boxing without losing the existing assignment.
    """
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT * FROM academy_users WHERE id = %s FOR UPDATE", (user_id,))
            user = cur.fetchone()
            if not user:
                return None

            cur.execute("SELECT id, group_type FROM academy_groups WHERE id = %s", (group_id,))
            group = cur.fetchone()
            if not group:
                raise ValueError("GROUP_NOT_FOUND")
            target_type = group["group_type"]
            current_type = _current_group_type(cur, user["assigned_group_id"])

            cur.execute(
                f"""
                SELECT u.id
                FROM academy_users u
                JOIN academy_groups g ON g.id = u.assigned_group_id
                WHERE u.id <> %s
                  AND g.group_type = %s
                  AND {_identity_clause("u")}
                ORDER BY u.id
                LIMIT 1
                """,
                (user_id, target_type, phone_variants(user["parent_phone"]), user["child_name"]),
            )
            sibling = cur.fetchone()
            if sibling:
                cur.execute(
                    """
                    UPDATE academy_users
                    SET assigned_group_id = %s,
                        updated_at = NOW()
                    WHERE id = %s
                    RETURNING id
                    """,
                    (group_id, sibling["id"]),
                )
                target_user_id = cur.fetchone()["id"]
            elif current_type is None or current_type == target_type:
                cur.execute(
                    """
                    UPDATE academy_users
                    SET assigned_group_id = %s,
                        updated_at = NOW()
                    WHERE id = %s
                    RETURNING id
                    """,
                    (group_id, user_id),
                )
                target_user_id = cur.fetchone()["id"]
            else:
                cur.execute(
                    """
                    INSERT INTO academy_users (
                        child_name,
                        child_birth_year,
                        parent_phone,
                        total_trials,
                        assigned_group_id,
                        subscribed,
                        experience,
                        school_shift
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        user["child_name"],
                        user["child_birth_year"],
                        normalize_phone(user["parent_phone"]) or None,
                        user["total_trials"],
                        group_id,
                        user["subscribed"],
                        user["experience"],
                        user["school_shift"],
                    ),
                )
                target_user_id = cur.fetchone()["id"]

    return get_user_by_id(target_user_id)


def deassign_user_from_group(user_id: int, group_type: str | None = None) -> dict | None:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT * FROM academy_users WHERE id = %s FOR UPDATE", (user_id,))
            user = cur.fetchone()
            if not user:
                return None

            target_user_id = user_id
            if group_type is not None:
                current_type = _current_group_type(cur, user["assigned_group_id"])
                if current_type != group_type:
                    cur.execute(
                        f"""
                        SELECT u.id
                        FROM academy_users u
                        JOIN academy_groups g ON g.id = u.assigned_group_id
                        WHERE g.group_type = %s
                          AND {_identity_clause("u")}
                        ORDER BY u.id
                        LIMIT 1
                        """,
                        (group_type, phone_variants(user["parent_phone"]), user["child_name"]),
                    )
                    sibling = cur.fetchone()
                    if not sibling:
                        return dict(user)
                    target_user_id = sibling["id"]

            cur.execute(
                """
                UPDATE academy_users
                SET assigned_group_id = NULL,
                    updated_at = NOW()
                WHERE id = %s
                RETURNING id
                """,
                (target_user_id,),
            )
            row = cur.fetchone()
            if not row:
                return None

    return get_user_by_id(target_user_id)


def user_belongs_to_type(user_id: int, group_type: str) -> bool:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM academy_users u
                    JOIN academy_groups g ON g.id = u.assigned_group_id
                    WHERE u.id = %s
                      AND g.group_type = %s
                )
                """,
                (user_id, group_type),
            )
            return bool(cur.fetchone()["exists"])


_TRIAL_WITH_USER_SELECT = """
    SELECT t.id,
           t.child_name,
           t.child_birth_year,
           t.language,
           t.phone,
           t.group_id,
           t.trial_day,
           t.start_time,
           t.end_time,
           t.state,
           t.notes,
           t.attended,
           t.attendance_state,
           t.subscribed,
           t.created_at,
           t.school_shift,
           t.preferred_time_start,
           t.preferred_time_end,
           t.audience,
           u.id AS user_id,
           u.child_name AS user_child_name,
           u.child_birth_year AS user_child_birth_year,
           u.parent_phone AS user_parent_phone,
           u.total_trials AS user_total_trials,
           u.assigned_group_id AS user_assigned_group_id,
           u.subscribed AS user_subscribed,
           u.experience AS user_experience,
           u.school_shift AS user_school_shift,
           u.assigned_group_name AS user_assigned_group_name,
           u.assigned_group_type AS user_assigned_group_type
    FROM academy_trials t
    LEFT JOIN LATERAL (
        SELECT au.*,
               ag.group_name AS assigned_group_name,
               ag.group_type AS assigned_group_type
        FROM academy_users au
        LEFT JOIN academy_groups ag ON ag.id = au.assigned_group_id
        WHERE au.assigned_group_id = t.group_id
          AND (
              au.parent_phone = t.phone
              OR lower(au.child_name) = lower(t.child_name)
          )
        ORDER BY
          CASE WHEN au.parent_phone = t.phone THEN 0 ELSE 1 END,
          au.id
        LIMIT 1
    ) u ON TRUE
"""


def get_trials_with_users_by_group(group_id: int) -> list[dict]:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                _TRIAL_WITH_USER_SELECT + """
                WHERE NOT t.is_test
                  AND t.group_id = %s
                  AND t.state = 'confirmed'
                ORDER BY t.trial_day, t.start_time, t.id
                """,
                (group_id,)
            )
            return [dict(row) for row in cur.fetchall()]


def get_trials_with_users_by_type(group_type: str | None = None) -> list[dict]:
    where = ["NOT t.is_test", "t.state = 'confirmed'"]
    params: list = []
    if group_type is not None:
        where.append("g.group_type = %s")
        params.append(group_type)

    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                _TRIAL_WITH_USER_SELECT + f"""
                JOIN academy_groups g ON g.id = t.group_id
                WHERE {" AND ".join(where)}
                ORDER BY g.group_type, t.trial_day, t.start_time, t.id
                """,
                params,
            )
            return [dict(row) for row in cur.fetchall()]


def get_trial_with_user_by_id(trial_id: int) -> dict | None:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                _TRIAL_WITH_USER_SELECT + """
                WHERE t.id = %s
                """,
                (trial_id,)
            )
            row = cur.fetchone()
            return dict(row) if row else None


def trial_belongs_to_type(trial_id: int, group_type: str) -> bool:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM academy_trials t
                    JOIN academy_groups g ON g.id = t.group_id
                    WHERE t.id = %s
                      AND g.group_type = %s
                )
                """,
                (trial_id, group_type),
            )
            return bool(cur.fetchone()["exists"])


def get_users_by_type(group_type: str | None = None) -> list[dict]:
    where = ["NOT u.is_test"]
    params: list = []
    if group_type is not None:
        where.append("g.group_type = %s")
        params.append(group_type)

    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                f"""
                SELECT u.id,
                       u.child_name,
                       u.child_birth_year,
                       u.parent_phone,
                       u.total_trials,
                       u.assigned_group_id,
                       u.subscribed,
                       u.experience,
                       u.school_shift,
                       u.parent_name,
                       u.child_birth_date,
                       u.archived_at,
                       g.group_name AS assigned_group_name,
                       g.group_type AS assigned_group_type
                FROM academy_users u
                LEFT JOIN academy_groups g ON g.id = u.assigned_group_id
                {where_sql}
                ORDER BY g.group_type, u.child_name, u.id
                """,
                params,
            )
            return [dict(row) for row in cur.fetchall()]


def assign_user_to_group_for_sport(user_id: int, group_id: int, group_type: str | None = None) -> dict | None:
    """Assign a user to a group, optionally validating the group's sport.

    Unlike assign_user_to_group(), this does a plain overwrite of
    assigned_group_id with no sibling-per-sport awareness — only use this
    where the caller already scopes the operation to a single sport itself.
    """
    group_filter = "AND group_type = %s" if group_type is not None else ""
    group_params = [group_id]
    if group_type is not None:
        group_params.append(group_type)

    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                f"""
                SELECT id
                FROM academy_groups
                WHERE id = %s
                  {group_filter}
                """,
                group_params,
            )
            if not cur.fetchone():
                return None

            cur.execute(
                """
                UPDATE academy_users
                SET assigned_group_id = %s,
                    updated_at = NOW()
                WHERE id = %s
                RETURNING id
                """,
                (group_id, user_id),
            )
            if not cur.fetchone():
                return None

    return get_user_by_id(user_id)


def get_academy_customers(group_type: str) -> list[dict]:
    """Distinct academy contacts for one sport, with latest known activity."""
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                WITH contacts AS (
                    SELECT
                        t.phone,
                        t.child_name AS customer_name,
                        GREATEST(t.created_at, COALESCE(t.updated_at, t.created_at)) AS last_at
                    FROM academy_trials t
                    JOIN academy_groups g ON g.id = t.group_id
                    WHERE NOT t.is_test
                      AND g.group_type = %s
                      AND t.phone IS NOT NULL
                      AND t.phone <> ''

                    UNION ALL

                    SELECT
                        u.parent_phone AS phone,
                        u.child_name AS customer_name,
                        GREATEST(u.created_at, COALESCE(u.updated_at, u.created_at)) AS last_at
                    FROM academy_users u
                    JOIN academy_groups g ON g.id = u.assigned_group_id
                    WHERE NOT u.is_test
                      AND g.group_type = %s
                      AND u.parent_phone IS NOT NULL
                      AND u.parent_phone <> ''
                )
                SELECT
                    phone,
                    MAX(customer_name) FILTER (WHERE customer_name <> '') AS customer_name,
                    MAX(last_at) AS last_at
                FROM contacts
                GROUP BY phone
                """,
                (group_type, group_type),
            )
            return [dict(row) for row in cur.fetchall()]


def update_trial_attended(trial_id: int, attended: bool) -> dict | None:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                UPDATE academy_trials
                SET attended = %s,
                    attendance_state = %s,
                    updated_at = NOW()
                WHERE id = %s
                RETURNING id
                """,
                (attended, "attended" if attended else "missed", trial_id)
            )
            row = cur.fetchone()
            if not row:
                return None

    return get_trial_with_user_by_id(trial_id)


def update_trial_attendance_state(trial_id: int, attendance_state: str) -> dict | None:
    if attendance_state not in {"pending", "attended", "missed"}:
        raise ValueError("attendance_state must be pending, attended, or missed")

    attended = True if attendance_state == "attended" else False
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                UPDATE academy_trials
                SET attendance_state = %s,
                    attended = %s,
                    updated_at = NOW()
                WHERE id = %s
                RETURNING id
                """,
                (attendance_state, attended, trial_id),
            )
            row = cur.fetchone()
            if not row:
                return None

    return get_trial_with_user_by_id(trial_id)


def _find_or_create_user_for_trial(cur, trial: dict, create: bool = True) -> int | None:
    """The trial's academy user: same group and phone (preferred) or name.

    With `create`, a missing user is inserted unsubscribed, counting the
    child's trials in that group. Returns the user id, or None.
    """
    cur.execute(
        """
        SELECT au.id
        FROM academy_users au
        WHERE au.assigned_group_id = %s
          -- Never match across the sandbox boundary: the child_name
          -- predicate below would otherwise let a console trial flip
          -- `subscribed` on a real student with the same name.
          AND au.is_test = %s
          AND (
              au.parent_phone = ANY(%s)
              OR lower(au.child_name) = lower(%s)
          )
        ORDER BY
          CASE WHEN au.parent_phone = ANY(%s) THEN 0 ELSE 1 END,
          au.id
        LIMIT 1
        """,
        (
            trial["group_id"],
            bool(trial.get("is_test")),
            phone_variants(trial["phone"]),
            trial["child_name"],
            phone_variants(trial["phone"]),
        )
    )
    row = cur.fetchone()
    if row or not create:
        return row["id"] if row else None
    cur.execute(
        """
        INSERT INTO academy_users (
            child_name,
            child_birth_year,
            parent_phone,
            total_trials,
            assigned_group_id,
            subscribed,
            is_test
        )
        SELECT %s, %s, %s, COUNT(*), %s, FALSE, %s
        FROM academy_trials
        WHERE group_id = %s
          AND (
              phone = ANY(%s)
              OR lower(child_name) = lower(%s)
          )
        RETURNING id
        """,
        (
            trial["child_name"],
            trial["child_birth_year"],
            normalize_phone(trial["phone"]) or None,
            trial["group_id"],
            # Inherit the sandbox flag from the trial, so a test
            # conversation never creates a production academy user.
            bool(trial.get("is_test")),
            trial["group_id"],
            phone_variants(trial["phone"]),
            trial["child_name"],
        )
    )
    return cur.fetchone()["id"]


def find_or_create_user_for_trial(trial_id: int) -> int | None:
    """Find or create the trial's student without touching `subscribed`. None if no trial."""
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT * FROM academy_trials WHERE id = %s FOR UPDATE", (trial_id,))
            trial = cur.fetchone()
            return _find_or_create_user_for_trial(cur, trial) if trial else None


def update_trial_subscribed(trial_id: int, subscribed: bool) -> dict | None:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT *
                FROM academy_trials
                WHERE id = %s
                FOR UPDATE
                """,
                (trial_id,)
            )
            trial = cur.fetchone()
            if not trial:
                return None

            # Only a subscribe creates a missing student; an unsubscribe just clears an existing one.
            user_id = _find_or_create_user_for_trial(cur, trial, create=subscribed)
            if user_id is not None:
                cur.execute(
                    "UPDATE academy_users SET subscribed = %s, updated_at = NOW() WHERE id = %s",
                    (subscribed, user_id),
                )

            cur.execute(
                """
                UPDATE academy_trials
                SET subscribed = %s,
                    updated_at = NOW()
                WHERE id = %s
                RETURNING id
                """,
                (subscribed, trial_id)
            )
            row = cur.fetchone()
            if not row:
                return None

    return get_trial_with_user_by_id(trial_id)


def update_user_subscribed(user_id: int, subscribed: bool) -> dict | None:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                UPDATE academy_users
                SET subscribed = %s,
                    updated_at = NOW()
                WHERE id = %s
                RETURNING id,
                          child_name,
                          child_birth_year,
                          parent_phone,
                          total_trials,
                          assigned_group_id,
                          subscribed
                """,
                (subscribed, user_id)
            )
            user = cur.fetchone()
            if not user:
                return None

            cur.execute(
                """
                UPDATE academy_trials
                SET subscribed = %s,
                    updated_at = NOW()
                WHERE group_id = %s
                  AND (
                      phone = ANY(%s)
                      OR lower(child_name) = lower(%s)
                  )
                """,
                (
                    subscribed,
                    user["assigned_group_id"],
                    phone_variants(user["parent_phone"]),
                    user["child_name"],
                )
            )
            return dict(user)


def list_academy_payments(group_type: str) -> list[dict]:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT id AS payment_id,
                       child_name,
                       parent_phone,
                       discount,
                       amount,
                       sender_bank,
                       receiver_bank,
                       check_number,
                       payment_date,
                       due_date,
                       created_at,
                       check_status,
                       is_active,
                       confirmed,
                       notes,
                       check_url
                FROM academy_payments
                WHERE group_type = %s
                ORDER BY created_at DESC, id DESC
                """,
                (group_type,),
            )
            rows = []
            for row in cur.fetchall():
                item = dict(row)
                item["check_status"] = _normalize_check_status(item.get("check_status"))
                rows.append(item)
            return rows


def update_academy_payment_confirmed(payment_id: int, group_type: str, confirmed: bool) -> dict | None:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                UPDATE academy_payments
                SET confirmed = %s,
                    updated_at = NOW()
                WHERE id = %s
                  AND group_type = %s
                RETURNING id AS payment_id, confirmed
                """,
                (confirmed, payment_id, group_type),
            )
            row = cur.fetchone()
            return dict(row) if row else None


def update_academy_payment(payment_id: int, group_type: str, **patch) -> dict | None:
    allowed = {"due_date", "is_active", "notes", "check_status"}
    fields = {k: v for k, v in patch.items() if k in allowed}
    if "check_status" in fields:
        fields["check_status"] = _normalize_check_status(fields["check_status"])
    if not fields:
        return get_academy_payment(payment_id, group_type)

    set_clause = ", ".join(f"{key} = %s" for key in fields)
    values = list(fields.values()) + [payment_id, group_type]
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                f"""
                UPDATE academy_payments
                SET {set_clause},
                    updated_at = NOW()
                WHERE id = %s
                  AND group_type = %s
                RETURNING id AS payment_id,
                          due_date,
                          is_active,
                          notes,
                          check_status
                """,
                values,
            )
            row = cur.fetchone()
            if row:
                item = dict(row)
                item["check_status"] = _normalize_check_status(item.get("check_status"))
                return item
    return None


def get_academy_payment(payment_id: int, group_type: str) -> dict | None:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                SELECT id AS payment_id,
                       due_date,
                       is_active,
                       notes,
                       check_status
                FROM academy_payments
                WHERE id = %s
                  AND group_type = %s
                """,
                (payment_id, group_type),
            )
            row = cur.fetchone()
            if not row:
                return None
            item = dict(row)
            item["check_status"] = _normalize_check_status(item.get("check_status"))
            return item


def get_bot_content(group_type: str) -> dict:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT content FROM academy_bot_content WHERE group_type = %s",
                (group_type,),
            )
            row = cur.fetchone()
            if not row:
                return dict(_BOT_CONTENT_DEFAULT)
            content = dict(row["content"] or {})
            merged = dict(_BOT_CONTENT_DEFAULT)
            merged.update(content)
            prices = dict(_BOT_CONTENT_DEFAULT["prices"])
            prices.update(content.get("prices") or {})
            merged["prices"] = prices
            merged["faq"] = content.get("faq") or []
            return merged


def save_bot_content(group_type: str, content: dict) -> dict:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                INSERT INTO academy_bot_content (group_type, content)
                VALUES (%s, %s)
                ON CONFLICT (group_type)
                DO UPDATE SET content = EXCLUDED.content,
                              updated_at = NOW()
                RETURNING group_type
                """,
                (group_type, psycopg2.extras.Json(content)),
            )
            cur.fetchone()
            return {"saved": True}


def confirm_trial(trial_id: int) -> bool:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT * FROM academy_trials WHERE id = %s FOR UPDATE", (trial_id,))
            trial = cur.fetchone()
            if not trial:
                return False

            cur.execute(
                """
                INSERT INTO academy_users
                    (child_name, child_birth_year, parent_phone, total_trials,
                     assigned_group_id, experience, school_shift, is_test)
                VALUES (%s, %s, %s, 1, %s, %s, %s, %s)
                ON CONFLICT (parent_phone, child_name, assigned_group_id)
                DO UPDATE SET
                    child_birth_year = EXCLUDED.child_birth_year,
                    experience = EXCLUDED.experience,
                    school_shift = EXCLUDED.school_shift,
                    total_trials = academy_users.total_trials + 1,
                    updated_at = NOW()
                RETURNING id
                """,
                (trial["child_name"], trial["child_birth_year"],
                 normalize_phone(trial["phone"]) or None,
                 trial["group_id"], trial["experience"], trial["school_shift"],
                 bool(trial.get("is_test"))),
            )
            user_id = cur.fetchone()["id"]
            cur.execute(
                """UPDATE academy_trials
                   SET state = 'confirmed', user_id = %s
                   WHERE id = %s""", (user_id, trial_id)
            )
            return True


def get_all_active_trials(sender_phone: str, bot_name: str) -> list[dict] | None:
    """Return at most one row: the client interacts with one trial at a time.

    A confirmed trial whose date has already passed, or a draft that reached
    slot-selection and whose picked date has passed without being confirmed,
    is stale — cancel it here rather than show it, so the next signup starts
    clean instead of resuming (or displaying) a dead row. A draft with no
    trial_day yet (still mid-intake) has no date to judge staleness by, so it
    is left alone and simply shown as-is.

    Preference order when both exist: the nearest upcoming confirmed trial,
    else the single most recently touched draft — never a batch of either.
    """
    group_type = "boxing" if bot_name == 'dopsy_boxing' else "football"
    phones = phone_variants(sender_phone)
    today = today_almaty()
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                """
                UPDATE academy_trials t
                   SET state = 'cancelled', updated_at = NOW()
                 WHERE t.phone = ANY(%s)
                   AND t.state IN ('confirmed', 'draft')
                   AND t.trial_day IS NOT NULL
                   AND t.trial_day < %s
                   AND (
                        t.group_id IS NULL
                        OR EXISTS (SELECT 1 FROM academy_groups g
                                    WHERE g.id = t.group_id AND g.group_type = %s)
                   )
                """,
                (phones, today, group_type),
            )

            cur.execute(
                """
                SELECT t.*
                FROM academy_trials t
                LEFT JOIN academy_groups g ON g.id = t.group_id
                WHERE t.phone = ANY(%s)
                  AND (t.group_id IS NULL OR g.group_type = %s)
                  AND (
                        (t.state = 'confirmed' AND t.trial_day >= %s)
                        OR t.state = 'draft'
                  )
                ORDER BY
                    (t.state = 'confirmed') DESC,
                    t.trial_day ASC NULLS LAST,
                    t.updated_at DESC
                LIMIT 1
                """,
                (phones, group_type, today),
            )
            row = cur.fetchone()
            return [dict(row)] if row else []


def cancel_all_trials(trial_ids: list) -> None:
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                f"""DELETE FROM academy_trials WHERE id = ANY(%s) and state IN ('draft', 'confirmed')""", (trial_ids,)
            )


def check_trial_limits(bot_name: str, phone: str, child_name: str | None = None) -> bool:
    """True while the phone may take another trial. With child_name, only that
    child's trials count — siblings share a phone but each has their own quota."""
    group_type = "boxing" if bot_name == 'dopsy_boxing' else "football"
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                        SELECT limit_row.quantity IS NULL
                               OR COUNT(at.id) < limit_row.quantity AS can_take_trial
                        FROM academy_trials at
                        JOIN academy_groups ag ON ag.id = at.group_id
                        LEFT JOIN LATERAL (
                            SELECT quantity
                            FROM trial_limits
                            WHERE group_type = %s
                            LIMIT 1
                        ) limit_row ON TRUE
                        WHERE at.phone = ANY(%s)
                          AND ag.group_type = %s
                          AND at.state = 'confirmed'
                          AND at.attended IS TRUE
                          AND (%s::text IS NULL OR lower(btrim(at.child_name)) = lower(btrim(%s)))
                        GROUP BY limit_row.quantity
                        """, (group_type, phone_variants(phone), group_type, child_name, child_name))

            row = cur.fetchone()
            return bool(row["can_take_trial"]) if row else True


def has_active_trial(bot_name: str, phone: str, child_name: str | None = None) -> bool:
    """True when the phone already holds a trial booking that has not happened yet.

    With child_name, only that child's booking counts: a parent signing up a
    second child from the same phone must not be blocked by the first one's.
    The name is compared with same_child_name, so «Әлихан» after «Алихан» is
    the same child and doesn't get a second booking.

    Only UPCOMING trials block a new signup. Without the date bound this
    returned True for any confirmed row ever written, so a client whose trial
    took place months ago could never book again and every attempt died on
    HAS_ACTIVE_TRIAL before a draft was created — a permanent dead end with no
    new row to show for it.

    `today` is anchored to BOOKING_TIMEZONE, not the database's CURRENT_DATE:
    the container runs in UTC, which rolls over at 19:00 Almaty and would start
    treating today's trials as past.
    """
    group_type = "boxing" if bot_name == 'dopsy_boxing' else "football"
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("""
                        SELECT at.child_name
                        FROM academy_trials at
                                 JOIN academy_groups ag ON ag.id = at.group_id
                        WHERE at.phone = ANY(%s)
                          AND ag.group_type = %s
                          AND at.state = 'confirmed'
                          AND at.trial_day >= %s
                        """, (phone_variants(phone), group_type, today_almaty()))
            names = [row["child_name"] for row in cur.fetchall()]
    if child_name is None:
        return bool(names)
    return any(same_child_name(child_name, name) for name in names)
