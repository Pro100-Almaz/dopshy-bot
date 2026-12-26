"""Academy subscriptions, catalogs (trainers / subscription types / discount types)
and student comments. All SQL for the 2026-12 academy-subscriptions feature."""

import psycopg2.extras

from integrations.repo.postgres import _conn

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


def _create(kind: str, sport: str, fields: dict) -> dict:
    table, cols, _, _ = _CATALOGS[kind]
    data = {k: v for k, v in fields.items() if k in cols}
    data["sport"] = sport
    names = ", ".join(data)
    marks = ", ".join(["%s"] * len(data))
    with _conn() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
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
