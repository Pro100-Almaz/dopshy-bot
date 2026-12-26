"""Sport-scoped academy API consumed by the frontend gateway."""

from datetime import date, datetime
from decimal import Decimal
import uuid

import psycopg2.errors
from flask import Blueprint, jsonify, request

from blueprints.academy_user_payload import normalize_user_payload
from blueprints.manager_api import _authenticate
from integrations.repo import academy_repo, academy_subscription_repo
from integrations.sheets.trial_sheets import WEEKDAY_RU, refresh_all_groups, refresh_all_trials


academy_api = Blueprint("academy_api", __name__)
academy_api.before_request(_authenticate)


def _ok(data):
    return jsonify({"ok": True, "data": data}), 200


def _invalid(message: str):
    return jsonify({"ok": False, "code": "INVALID", "message": message}), 400


def _not_found(message: str):
    return jsonify({"ok": False, "code": "NOT_FOUND", "message": message}), 404


def _unprocessable(message: str, field: str | None = None):
    body = {"ok": False, "code": "VALIDATION", "message": message}
    if field := field or academy_subscription_repo.field_of(message):
        body["field"] = field
    return jsonify(body), 422


def _conflict(message: str):
    return jsonify({"ok": False, "code": "CONFLICT", "message": message}), 409


def _serialize_value(value):
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    if hasattr(value, "isoformat"):
        return str(value)[:5]
    return value


def _serialize(row: dict) -> dict:
    return {key: _serialize_value(value) for key, value in row.items()}


def _sport_arg(sport: str) -> tuple[str | None, tuple | None]:
    if sport not in {"football", "boxing"}:
        return None, _invalid("sport must be football or boxing.")
    return sport, None


def _subscribed_filter(rows: list[dict]) -> list[dict]:
    raw = request.args.get("subscribed")
    if raw in (None, ""):
        return rows
    value = raw.strip().lower()
    if value not in {"true", "false", "1", "0"}:
        return rows
    expected = value in {"true", "1"}
    return [row for row in rows if bool(row.get("subscribed")) is expected]


def _shift_label(value: str | None) -> str | None:
    if value == "morning":
        return "Таңертең"
    if value == "afternoon":
        return "Түстен кейін"
    if value == "kindergarten":
        return "Балабақша"
    return value


def _school_time(row: dict) -> str | None:
    start = row.get("preferred_time_start")
    end = row.get("preferred_time_end")
    if start and end:
        return f"{str(start)[:5]}-{str(end)[:5]}"
    return None


def _normalize_group_schedules(body: dict) -> tuple[list[dict] | None, tuple | None]:
    raw = body.get("training_days")
    if raw is None:
        raw = body.get("schedules")
    if raw is None:
        raw = [{
            "training_day": body.get("training_day"),
            "training_day_value": body.get("training_day_value"),
            "start_time": body.get("start_time"),
            "end_time": body.get("end_time"),
            "time_start": body.get("time_start"),
            "time_end": body.get("time_end"),
            "field": body.get("field"),
        }]

    if not isinstance(raw, list) or not raw:
        return None, _invalid("at least one training day is required.")

    schedules = []
    seen = set()
    for item in raw:
        if not isinstance(item, dict):
            return None, _invalid("each training day must be an object.")

        training_day = item.get("training_day_value", item.get("training_day"))
        time_start = item.get("start_time", item.get("time_start"))
        time_end = item.get("end_time", item.get("time_end"))
        field = item.get("field")

        try:
            training_day = int(training_day)
            time_start = str(time_start)[:5]
            time_end = str(time_end)[:5]
            field = int(field) if field not in (None, "") else None
            if training_day < 0 or training_day > 6:
                raise ValueError("weekday")
            if field is not None and (field < 1 or field > 3):
                raise ValueError("field")
            if datetime.strptime(time_start, "%H:%M") >= datetime.strptime(time_end, "%H:%M"):
                raise ValueError("time")
        except (TypeError, ValueError):
            return None, _invalid("invalid training day/time.")

        key = (training_day, time_start, time_end)
        if key in seen:
            return None, _invalid("duplicate training day/time.")
        seen.add(key)
        schedules.append({
            "training_day": training_day,
            "time_start": time_start,
            "time_end": time_end,
            "field": field,
        })

    return schedules, None


_AUDIENCES = ("child", "adult")
_TRAINER_KEYS = ("trainer_id", "assistant_trainer_id")


def _trainer_ref(trainer_id, full_name) -> dict | None:
    return {"id": trainer_id, "full_name": full_name} if trainer_id is not None else None


def _trainer_fields(body: dict, group_type: str, current: dict | None = None) -> tuple[dict, tuple | None]:
    """Validate trainer_id / assistant_trainer_id: active and of this sport (or any sport).

    A value equal to the group's `current` one is kept even if that trainer is now inactive.
    """
    fields = {}
    for key in _TRAINER_KEYS:
        if key not in body:
            continue
        value = body[key]
        if value is None and key == "assistant_trainer_id":
            fields[key] = None
            continue
        if not isinstance(value, int) or isinstance(value, bool):
            return {}, _unprocessable(f"{key} must be an integer.")
        if current is not None and value == current.get(key):
            fields[key] = value
            continue
        trainer = academy_subscription_repo.get_trainer(value, group_type)
        if not trainer or not trainer["is_active"]:
            return {}, _unprocessable(f"{key}: trainer not found, inactive or of another sport.")
        fields[key] = value
    return fields, None


def _group(row: dict) -> dict:
    training_day = row.get("training_day")
    training_day_label = WEEKDAY_RU.get(training_day, "") if training_day is not None else ""
    return _serialize({
        "id": row.get("schedule_id") or f"{row.get('id')}-{training_day}-{str(row.get('time_start'))[:5]}",
        "group_id": row.get("id"),
        "group_name": row.get("group_name"),
        "group_type": row.get("group_type"),
        "max_cap": row.get("max_cap"),
        "curr_cap": row.get("curr_cap", 0),
        "birth_years": row.get("birth_years") or [],
        "location": row.get("location"),
        "level": row.get("level") or [],
        "trainer": _trainer_ref(row.get("trainer_id"), row.get("trainer_full_name")),
        "assistant_trainer": _trainer_ref(row.get("assistant_trainer_id"), row.get("assistant_trainer_full_name")),
        "trainer_name": row.get("trainer"),
        "field": row.get("field"),
        "training_day": training_day_label,
        "training_day_value": training_day,
        "training_day_label": training_day_label,
        "start_time": row.get("time_start"),
        "end_time": row.get("time_end"),
        "age_min": row.get("age_min"),
        "age_max": row.get("age_max"),
        "shift": row.get("shift"),
        "is_active": row.get("is_active"),
        "audience": row.get("audience") or "child",
    })


def _trial(row: dict) -> dict:
    return _serialize({
        "trial_id": row.get("id"),
        "child_name": row.get("child_name"),
        "child_birth_year": row.get("child_birth_year"),
        "parent_phone": row.get("phone"),
        "phone": row.get("phone"),
        "group_id": row.get("group_id"),
        "trial_day": row.get("trial_day"),
        "trial_date": row.get("trial_day"),
        "start_time": row.get("start_time"),
        "end_time": row.get("end_time"),
        "state": row.get("state"),
        "notes": row.get("notes"),
        "attended": row.get("attended"),
        "attendance_state": row.get("attendance_state") or ("attended" if row.get("attended") else "pending"),
        "subscribed": row.get("subscribed"),
        "created_at": row.get("created_at"),
        "shift": _shift_label(row.get("school_shift")),
        "school_time": _school_time(row),
        "audience": row.get("audience") or "child",
    })


def _student(row: dict) -> dict:
    assigned_group_id = row.get("assigned_group_id")
    assigned_group_name = row.get("assigned_group_name")
    return _serialize({
        "student_id": row.get("id"),
        "id": row.get("id"),
        "child_name": row.get("child_name"),
        "name": row.get("child_name"),
        "child_birth_year": row.get("child_birth_year"),
        "birth_year": row.get("child_birth_year"),
        "parent_phone": row.get("parent_phone"),
        "total_trials": row.get("total_trials"),
        "assigned_group_id": assigned_group_id,
        "assigned_group_name": assigned_group_name,
        "assigned_group": assigned_group_name,
        "subscribed": row.get("subscribed"),
        "experience": row.get("experience"),
        "school_shift": row.get("school_shift"),
        "parent_name": row.get("parent_name"),
        "child_birth_date": row.get("child_birth_date"),
        "archived_at": row.get("archived_at"),
    })


def _validate_student_group(patch: dict, group_type: str) -> tuple[dict | None, tuple | None]:
    group_id = patch.get("assigned_group_id")
    if group_id is None:
        return None, None
    group = academy_repo.get_group_by_id(group_id)
    if not group or group.get("group_type") != group_type:
        return None, _not_found("Group not found.")
    return group, None


def _required_int_body(field: str) -> tuple[int | None, tuple | None]:
    body = request.get_json(silent=True) or {}
    value = body.get(field)
    try:
        value = int(value)
    except (TypeError, ValueError):
        return None, _invalid(f"{field} must be an integer.")
    return value, None


@academy_api.get("/api/<string:sport>/groups")
def list_groups(sport: str):
    group_type, error = _sport_arg(sport)
    if error:
        return error
    rows = academy_repo.get_groups_by_type_for_frontend(group_type)
    trainer_id = request.args.get("trainer_id", type=int)
    if trainer_id is not None:
        rows = [r for r in rows if trainer_id in (r.get("trainer_id"), r.get("assistant_trainer_id"))]
    return _ok({"groups": [_group(row) for row in rows]})


@academy_api.post("/api/<string:sport>/groups")
def create_group(sport: str):
    group_type, error = _sport_arg(sport)
    if error:
        return error
    body = request.get_json(silent=True) or {}
    if not body.get("group_name") or body.get("max_cap") is None:
        return _invalid("group_name and max_cap are required.")

    schedules, error = _normalize_group_schedules(body)
    if error:
        return error

    try:
        max_cap = int(body["max_cap"])
        age_min = int(body["age_min"]) if body.get("age_min") is not None else None
        age_max = int(body["age_max"]) if body.get("age_max") is not None else None
    except (TypeError, ValueError):
        return _invalid("max_cap, age_min, and age_max must be integers when provided.")
    if "is_active" in body and not isinstance(body.get("is_active"), bool):
        return _invalid("is_active must be a boolean.")
    if body.get("audience") not in (None, *_AUDIENCES):
        return _invalid("audience must be 'child' or 'adult'.")
    trainer_fields, error = _trainer_fields(body, group_type)
    if error:
        return error

    group_id = academy_repo.create_or_update_group(
        group_name=body["group_name"],
        group_type=group_type,
        max_cap=max_cap,
        is_active=body.get("is_active", True),
        level=body.get("level"),
        levels=body.get("levels"),
        age_min=age_min,
        age_max=age_max,
        shift=body.get("shift"),
        trainer=body.get("trainer"),
        audience=body.get("audience"),
    )
    schedule_rows = academy_repo.replace_group_schedules(group_id, schedules) or []
    academy_subscription_repo.set_group_trainers(group_id, **trainer_fields)
    refresh_all_groups()
    return jsonify({"ok": True, "data": {
        "group_id": group_id,
    }}), 201


@academy_api.patch("/api/<string:sport>/groups/<int:group_id>")
def patch_group(sport: str, group_id: int):
    group_type, error = _sport_arg(sport)
    if error:
        return error
    group = academy_repo.get_group_by_id(group_id)
    if not group or group.get("group_type") != group_type:
        return _not_found("Group not found.")

    body = request.get_json(silent=True) or {}
    group_fields = {key for key in (
        "group_name", "max_cap", "level", "levels", "age_min", "age_max", "shift", "trainer", "is_active",
        "audience",
    ) if key in body}
    schedules_present = "training_days" in body or "schedules" in body
    trainer_present = any(key in body for key in _TRAINER_KEYS)
    if not group_fields and not schedules_present and not trainer_present:
        return _invalid("No fields to update.")
    trainer_fields, error = _trainer_fields(body, group_type, current=group)
    if error:
        return error

    if group_fields:
        if "is_active" in body and not isinstance(body.get("is_active"), bool):
            return _invalid("is_active must be a boolean.")
        if "audience" in body and body.get("audience") not in _AUDIENCES:
            return _invalid("audience must be 'child' or 'adult'.")
        try:
            max_cap = int(body["max_cap"]) if "max_cap" in body and body.get("max_cap") is not None else None
            age_min = int(body["age_min"]) if "age_min" in body and body.get("age_min") is not None else None
            age_max = int(body["age_max"]) if "age_max" in body and body.get("age_max") is not None else None
        except (TypeError, ValueError):
            return _invalid("max_cap, age_min, and age_max must be integers when provided.")
        res = academy_repo.on_manual_group_edit(
            group_id=group_id,
            group_name=body.get("group_name") if "group_name" in body else None,
            max_cap=max_cap,
            level=body.get("level") if "level" in body else None,
            levels=body.get("levels") if "levels" in body else None,
            age_min=age_min,
            age_max=age_max,
            shift=body.get("shift") if "shift" in body else None,
            trainer=body.get("trainer") if "trainer" in body else None,
            is_active=body.get("is_active") if "is_active" in body else None,
            audience=body.get("audience") if "audience" in body else None,
        )
        if not res["ok"]:
            return jsonify(res), 400 if res.get("code") == "INVALID_LEVEL" else 404

    schedule_rows = None
    if schedules_present:
        schedules, error = _normalize_group_schedules(body)
        if error:
            return error
        schedule_rows = academy_repo.replace_group_schedules(group_id, schedules)
        if schedule_rows is None:
            return _not_found("Group not found.")

    academy_subscription_repo.set_group_trainers(group_id, **trainer_fields)
    refresh_all_groups()
    return _ok({
        "group_id": group_id,
    })


@academy_api.delete("/api/<string:sport>/groups/<int:group_id>")
def delete_group(sport: str, group_id: int):
    group_type, error = _sport_arg(sport)
    if error:
        return error
    group = academy_repo.get_group_by_id(group_id)
    if not group or group.get("group_type") != group_type:
        return _not_found("Group not found.")
    res = academy_repo.deactivate_group_repo(group_id)
    if not res["ok"]:
        return jsonify(res), 404
    refresh_all_groups()
    return jsonify({"ok": True}), 200


@academy_api.post("/api/<string:sport>/groups/<int:group_id>/students")
def assign_student_to_group(sport: str, group_id: int):
    group_type, error = _sport_arg(sport)
    if error:
        return error
    body = request.get_json(silent=True) or {}
    if body.get("student_id") is None:
        return _invalid("student_id is required.")
    try:
        student_id = int(body["student_id"])
    except (TypeError, ValueError):
        return _invalid("student_id must be an integer.")

    student = academy_repo.assign_user_to_group_for_sport(student_id, group_id, group_type)
    if not student:
        return _not_found("Student or group not found.")
    refresh_all_trials()
    return jsonify({"ok": True}), 200


@academy_api.get("/api/<string:sport>/trials")
def list_trials(sport: str):
    group_type, error = _sport_arg(sport)
    if error:
        return error
    rows = academy_repo.get_trials_with_users_by_type(group_type)
    return _ok({"trials": [_trial(row) for row in _subscribed_filter(rows)]})


@academy_api.get("/api/<string:sport>/students")
def list_students(sport: str):
    group_type, error = _sport_arg(sport)
    if error:
        return error
    archived = (request.args.get("archived") or "").strip().lower() in {"true", "1"}
    rows = [row for row in academy_repo.get_users_by_type(group_type) if bool(row.get("archived_at")) is archived]
    rows = _subscribed_filter(rows)
    current = academy_subscription_repo.current_subscriptions([row["id"] for row in rows])
    students = []
    for row in rows:
        student = _student(row)
        sub = dict(current.get(row["id"]) or {})
        renewal = sub.pop("pending_renewal", None)
        student["current_subscription"] = _serialize(sub) if sub else None
        student["pending_renewal"] = _serialize(renewal) if renewal else None
        students.append(student)
    return _ok({"students": students})


@academy_api.post("/api/<string:sport>/students")
def create_student(sport: str):
    group_type, error = _sport_arg(sport)
    if error:
        return error
    body = request.get_json(silent=True) or {}
    patch, payload_error = normalize_user_payload(body, creating=True)
    if payload_error:
        return _invalid(payload_error)
    if patch.get("assigned_group_id") is None:
        return _invalid("assigned_group_id is required for sport-scoped student creation.")
    _, group_error = _validate_student_group(patch, group_type)
    if group_error:
        return group_error

    try:
        student = academy_repo.create_user(**patch)
    except psycopg2.errors.UniqueViolation:
        return _conflict("Student already exists for this phone, name, and group.")

    refresh_all_trials()
    return jsonify({"ok": True, "data": {"student": _student(student)}}), 201


@academy_api.patch("/api/<string:sport>/students/<int:student_id>/assignment")
def assign_student(sport: str, student_id: int):
    group_type, error = _sport_arg(sport)
    if error:
        return error
    group_id, body_error = _required_int_body("group_id")
    if body_error:
        return body_error
    _, group_error = _validate_student_group({"assigned_group_id": group_id}, group_type)
    if group_error:
        return group_error

    try:
        student = academy_repo.assign_user_to_group(student_id, group_id)
    except ValueError as exc:
        if str(exc) == "GROUP_NOT_FOUND":
            return _not_found("Group not found.")
        raise
    except psycopg2.errors.UniqueViolation:
        return _conflict("Student already exists for this phone, name, and group.")
    if not student:
        return _not_found("Student not found.")

    refresh_all_trials()
    return _ok({"student": _student(student)})


@academy_api.delete("/api/<string:sport>/students/<int:student_id>/assignment")
def deassign_student(sport: str, student_id: int):
    group_type, error = _sport_arg(sport)
    if error:
        return error

    student = academy_repo.deassign_user_from_group(student_id, group_type)
    if not student:
        return _not_found("Student not found.")

    refresh_all_trials()
    return _ok({"student": _student(student)})


@academy_api.patch("/api/<string:sport>/trials/<int:trial_id>/attended")
def patch_trial_attended(sport: str, trial_id: int):
    group_type, error = _sport_arg(sport)
    if error:
        return error
    if not academy_repo.trial_belongs_to_type(trial_id, group_type):
        return _not_found("Trial not found.")

    body = request.get_json(silent=True) or {}
    if "attendance_state" in body:
        state = body.get("attendance_state")
        if state not in {"pending", "attended", "missed"}:
            return _invalid("attendance_state must be pending, attended, or missed.")
        trial = academy_repo.update_trial_attendance_state(trial_id, state)
    elif isinstance(body.get("attended"), bool):
        trial = academy_repo.update_trial_attended(trial_id, body["attended"])
    else:
        return _invalid("attended boolean or attendance_state is required.")

    if not trial:
        return _not_found("Trial not found.")
    refresh_all_trials()
    return _ok({"trial": _trial(trial)})


@academy_api.patch("/api/<string:sport>/trials/<int:trial_id>/subscribed")
def patch_trial_subscribed(sport: str, trial_id: int):
    group_type, error = _sport_arg(sport)
    if error:
        return error
    if not academy_repo.trial_belongs_to_type(trial_id, group_type):
        return _not_found("Trial not found.")
    body = request.get_json(silent=True) or {}
    if not isinstance(body.get("subscribed"), bool):
        return _invalid("subscribed must be a boolean.")
    trial = academy_repo.update_trial_subscribed(trial_id, body["subscribed"])
    if not trial:
        return _not_found("Trial not found.")
    refresh_all_trials()
    return _ok({"trial": _trial(trial)})


_PROFILE_KEYS = ("parent_name", "child_birth_date")


def _profile_fields(body: dict) -> tuple[dict, tuple | None]:
    """parent_name / child_birth_date (YYYY-MM-DD, or null to clear)."""
    fields = {}
    try:
        if "parent_name" in body:
            fields["parent_name"] = academy_subscription_repo.clean_parent_name(body["parent_name"])
    except academy_subscription_repo.SubscriptionError as exc:
        return {}, _unprocessable(exc.message)
    if "child_birth_date" in body:
        raw = body["child_birth_date"]
        try:
            value = date.fromisoformat(raw) if raw not in (None, "") else None
        except (TypeError, ValueError):
            return {}, _unprocessable("child_birth_date must be a YYYY-MM-DD date.")
        if value is not None and not 1900 <= value.year <= 2100:
            return {}, _unprocessable("child_birth_date must be between 1900 and 2100.")
        fields["child_birth_date"] = value
    return fields, None


def _first_parent_phone(rest: dict, current: str | None):
    """PATCH students may only set the first phone; changing one goes through PATCH /clients/{phone}.

    Rewrites rest["parent_phone"] to the canonical spelling (an unchanged value stays as stored).
    """
    raw = rest["parent_phone"]
    if raw is not None and not isinstance(raw, str):
        return _unprocessable("parent_phone must be a string.")
    new_key = academy_subscription_repo.kz_phone_key(raw) if raw and raw.strip() else None
    if current:
        if new_key == academy_subscription_repo.kz_phone_key(current):
            rest["parent_phone"] = current
            return None
        return _unprocessable("parent_phone: change the phone via the client card (PATCH /clients/{phone}).")
    if new_key is None:
        rest["parent_phone"] = None
        return None
    if not 11 <= len(new_key) <= 15:
        return _unprocessable("parent_phone must be a phone number.")
    if academy_subscription_repo.phone_taken(new_key):
        return jsonify({"ok": False, "code": "PHONE_TAKEN", "message": "This phone already belongs to another client.",
                        "field": "parent_phone"}), 409
    rest["parent_phone"] = new_key
    return None


@academy_api.patch("/api/<string:sport>/students/<int:student_id>")
def patch_student(sport: str, student_id: int):
    group_type, error = _sport_arg(sport)
    if error:
        return error
    if not academy_repo.user_belongs_to_type(student_id, group_type):
        return _not_found("Student not found.")
    body = request.get_json(silent=True) or {}
    profile, error = _profile_fields(body)
    if error:
        return error
    rest = {k: v for k, v in body.items() if k not in (*_PROFILE_KEYS, "actor", "actor_is_admin")}
    before = academy_subscription_repo.student_snapshot(student_id) or {}
    if "parent_phone" in rest:
        error = _first_parent_phone(rest, before.get("parent_phone"))
        if error:
            return error

    if rest or not profile:
        patch, payload_error = normalize_user_payload(rest, creating=False)
        if payload_error:
            return _invalid(payload_error)
        _, group_error = _validate_student_group(patch, group_type)
        if group_error:
            return group_error
        try:
            student = academy_repo.update_user(student_id, **patch)
        except psycopg2.errors.UniqueViolation:
            return _conflict("Student already exists for this phone, name, and group.")
        if not student:
            return _not_found("Student not found.")
    academy_subscription_repo.update_student_profile(student_id, **profile)
    academy_subscription_repo.log_student_changes(student_id, before, body.get("actor"))

    refresh_all_trials()
    return _ok({"student": _student(academy_repo.get_user_by_id(student_id))})


@academy_api.patch("/api/<string:sport>/students/<int:student_id>/subscribed")
def patch_student_subscribed(sport: str, student_id: int):
    group_type, error = _sport_arg(sport)
    if error:
        return error
    if not academy_repo.user_belongs_to_type(student_id, group_type):
        return _not_found("Student not found.")
    body = request.get_json(silent=True) or {}
    if not isinstance(body.get("subscribed"), bool):
        return _invalid("subscribed must be a boolean.")
    student = academy_repo.update_user_subscribed(student_id, body["subscribed"])
    if not student:
        return _not_found("Student not found.")
    refresh_all_trials()
    return _ok({"student": _student(student)})


@academy_api.get("/api/<string:sport>/payments")
def list_payments(sport: str):
    group_type, error = _sport_arg(sport)
    if error:
        return error
    return _ok({"payments": [_serialize(row) for row in academy_repo.list_academy_payments(group_type)]})


@academy_api.patch("/api/<string:sport>/payments/<int:payment_id>/confirmed")
def patch_payment_confirmed(sport: str, payment_id: int):
    group_type, error = _sport_arg(sport)
    if error:
        return error
    body = request.get_json(silent=True) or {}
    if not isinstance(body.get("confirmed"), bool):
        return _invalid("confirmed must be a boolean.")
    payment = academy_repo.update_academy_payment_confirmed(payment_id, group_type, body["confirmed"])
    if not payment:
        return _not_found("Payment not found.")
    return _ok({"payment": _serialize(payment)})


@academy_api.patch("/api/<string:sport>/payments/<int:payment_id>")
def patch_payment(sport: str, payment_id: int):
    group_type, error = _sport_arg(sport)
    if error:
        return error
    body = request.get_json(silent=True) or {}
    patch = {key: body[key] for key in ("due_date", "is_active", "notes", "check_status") if key in body}
    if "is_active" in patch and not isinstance(patch["is_active"], bool):
        return _invalid("is_active must be a boolean.")
    payment = academy_repo.update_academy_payment(payment_id, group_type, **patch)
    if not payment:
        return _not_found("Payment not found.")
    return _ok({"payment": _serialize(payment)})


@academy_api.get("/api/<string:sport>/bot-content")
def get_bot_content(sport: str):
    group_type, error = _sport_arg(sport)
    if error:
        return error
    return _ok(academy_repo.get_bot_content(group_type))


@academy_api.put("/api/<string:sport>/bot-content")
def put_bot_content(sport: str):
    group_type, error = _sport_arg(sport)
    if error:
        return error
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return _invalid("body must be an object.")
    return _ok(academy_repo.save_bot_content(group_type, body))
