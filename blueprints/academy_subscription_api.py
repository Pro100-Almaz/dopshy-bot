"""Academy subscriptions, catalogs and comments (sport-scoped, behind the backend proxy).

The backend enforces roles/permissions and injects `actor` (and `actor_is_admin`);
this blueprint trusts them because the request carries the service X-API-Key.
"""

from datetime import date
from io import BytesIO

from flask import Blueprint, jsonify, request, send_file

from blueprints.academy_api import _serialize
from blueprints.manager_api import _authenticate
from integrations.repo import academy_repo
from integrations.repo import academy_subscription_repo as repo

academy_subscription_api = Blueprint("academy_subscription_api", __name__)
academy_subscription_api.before_request(_authenticate)

_SPORTS = ("football", "boxing")


def _ok(data, status: int = 200):
    return jsonify({"ok": True, "data": data}), status


def _err(code: str, message: str, status: int, field: str | None = None):
    body = {"ok": False, "code": code, "message": message}
    if field:
        body["field"] = field  # the form field the frontend highlights
    return jsonify(body), status


def _exc(exc: repo.SubscriptionError):
    return _err(exc.code, exc.message, exc.status, exc.field)


def _validation(message: str):
    return _err("VALIDATION", message, 422, repo.field_of(message))


def _not_found(message: str = "Not found."):
    return _err("NOT_FOUND", message, 404)


def _body() -> dict:
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else {}


def _bad_sport(sport: str):
    return None if sport in _SPORTS else _err("INVALID", "sport must be football or boxing.", 400)


def _flag(name: str) -> bool:
    return (request.args.get(name) or "").strip().lower() in {"true", "1"}


# ---------------------------------------------------------------- catalogs


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _nonempty_str(v) -> bool:
    return isinstance(v, str) and bool(v.strip())


def _is_int4(v) -> bool:
    return _is_int(v) and -(2**31) <= v < 2**31


_MONEY_MAX = 10_000_000

# kind -> {field: (validator, error message)}; `required` fields must be present on create.
_RULES = {
    "trainers": {
        "full_name": (_nonempty_str, "full_name must be a non-empty string."),
        "is_active": (lambda v: isinstance(v, bool), "is_active must be a boolean."),
    },
    "subscription_types": {
        "name": (_nonempty_str, "name must be a non-empty string."),
        "audience": (lambda v: v in ("child", "adult"), "audience must be 'child' or 'adult'."),
        "duration_months": (lambda v: _is_int(v) and 1 <= v <= 36, "duration_months must be an integer 1..36."),
        "price": (lambda v: _is_int(v) and 0 <= v <= _MONEY_MAX, f"price must be an integer 0..{_MONEY_MAX}."),
        "perks": (lambda v: v is None or isinstance(v, str), "perks must be a string."),
        "is_active": (lambda v: isinstance(v, bool), "is_active must be a boolean."),
        "sort_order": (_is_int4, "sort_order must be a 32-bit integer."),
    },
    "discount_types": {
        "name": (_nonempty_str, "name must be a non-empty string."),
        "amount": (lambda v: _is_int(v) and 0 < v <= _MONEY_MAX, f"amount must be an integer 1..{_MONEY_MAX}."),
        "is_active": (lambda v: isinstance(v, bool), "is_active must be a boolean."),
        "sort_order": (_is_int4, "sort_order must be a 32-bit integer."),
    },
}
_REQUIRED = {
    "trainers": ("full_name",),
    "subscription_types": ("name", "duration_months", "price"),
    "discount_types": ("name", "amount"),
}
_REPO = {
    "trainers": (repo.list_trainers, repo.create_trainer, repo.update_trainer),
    "subscription_types": (repo.list_subscription_types, repo.create_subscription_type, repo.update_subscription_type),
    "discount_types": (repo.list_discount_types, repo.create_discount_type, repo.update_discount_type),
}


def _catalog_fields(kind: str, body: dict, creating: bool) -> tuple[dict, str | None]:
    rules = _RULES[kind]
    if creating:
        missing = [f for f in _REQUIRED[kind] if f not in body]
        if missing:
            return {}, f"{', '.join(missing)} required."
    fields = {}
    for key, (check, message) in rules.items():
        if key in body:
            if not check(body[key]):
                return {}, message
            value = body[key]
            fields[key] = value.strip() if isinstance(value, str) else value
    if not creating and not fields:
        return {}, "No fields to update."
    return fields, None


def _catalog_routes(kind: str, path: str) -> None:
    list_fn, create_fn, update_fn = _REPO[kind]

    def do_list(sport: str):
        if err := _bad_sport(sport):
            return err
        return _ok({kind: [_serialize(r) for r in list_fn(sport, include_inactive=_flag("include_inactive"))]})

    def do_create(sport: str):
        if err := _bad_sport(sport):
            return err
        fields, message = _catalog_fields(kind, _body(), creating=True)
        if message:
            return _validation(message)
        return _repo_call(create_fn, sport, **fields, status=201)

    def do_update(sport: str, item_id: int):
        if err := _bad_sport(sport):
            return err
        fields, message = _catalog_fields(kind, _body(), creating=False)
        if message:
            return _validation(message)
        try:
            row = update_fn(item_id, sport, **fields)
        except repo.SubscriptionError as exc:
            return _exc(exc)
        return _ok(_serialize(row)) if row else _not_found()

    academy_subscription_api.add_url_rule(f"/api/<string:sport>/{path}", f"list_{kind}", do_list, methods=["GET"])
    academy_subscription_api.add_url_rule(f"/api/<string:sport>/{path}", f"create_{kind}", do_create, methods=["POST"])
    academy_subscription_api.add_url_rule(
        f"/api/<string:sport>/{path}/<int:item_id>", f"update_{kind}", do_update, methods=["PATCH"]
    )


_catalog_routes("trainers", "trainers")
_catalog_routes("subscription_types", "subscription-types")
_catalog_routes("discount_types", "discount-types")


# ---------------------------------------------------------------- subscriptions


def _repo_call(fn, *args, status: int = 200, **kwargs):
    try:
        return _ok(_serialize_deep(fn(*args, **kwargs)), status)
    except repo.SubscriptionError as exc:
        return _exc(exc)


def _serialize_deep(value):
    if isinstance(value, list):
        return [_serialize_deep(v) for v in value]
    if isinstance(value, dict):
        return {k: _serialize_deep(v) for k, v in _serialize(value).items()}
    return value


def _date(body: dict, key: str, required: bool = True) -> date | None:
    raw = body.get(key)
    if raw in (None, "") and not required:
        return None
    try:
        value = date.fromisoformat(raw)
    except (TypeError, ValueError):
        raise repo.SubscriptionError("VALIDATION", f"{key} must be a YYYY-MM-DD date.", 422) from None
    if not repo.YEAR_MIN <= value.year <= repo.YEAR_MAX:
        raise repo.SubscriptionError("VALIDATION", f"{key} must be in years {repo.YEAR_MIN}..{repo.YEAR_MAX}.", 422)
    return value


def _opt_int(body: dict, key: str) -> int | None:
    value = body.get(key)
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool):
        raise repo.SubscriptionError("VALIDATION", f"{key} must be an integer.", 422)
    return value


def _custom_discount(body: dict) -> int | None:
    """Only an admin (flag set by the backend) may send a manual discount."""
    amount = _opt_int(body, "custom_discount_amount")
    if amount is not None and body.get("actor_is_admin") is not True:
        raise repo.SubscriptionError("FORBIDDEN", "custom_discount_amount is admin-only.", 403)
    return amount


def _admin_start_date(body: dict) -> date | None:
    """The term counts from the payment date (spec §5.2); only an admin may set the start (onboarding).

    A start_date from anyone else is dropped silently, like the price fields.
    """
    return _date(body, "start_date", required=False) if body.get("actor_is_admin") is True else None


@academy_subscription_api.post("/api/<string:sport>/subscriptions/quote")
def quote_subscription(sport: str):
    if err := _bad_sport(sport):
        return err
    body = _body()

    def run():
        result = repo.quote(
            sport,
            _opt_int(body, "type_id"),
            _opt_int(body, "discount_type_id"),
            _custom_discount(body),
            student_id=_opt_int(body, "student_id"),
            start_date=_admin_start_date(body),
        )
        keys = ("base_price", "discount_amount", "final_price", "start_date", "end_date", "is_renewal")
        return {k: result[k] for k in keys}

    return _repo_call(run)


@academy_subscription_api.post("/api/<string:sport>/subscriptions")
def create_subscription(sport: str):
    if err := _bad_sport(sport):
        return err
    body = _body()

    def run():
        for key in ("student_id", "group_id", "type_id"):
            if _opt_int(body, key) is None:
                raise repo.SubscriptionError("VALIDATION", f"{key} is required.", 422)
        for key in ("comment", "custom_discount_reason", "start_date_reason"):
            if body.get(key) is not None and not isinstance(body[key], str):
                raise repo.SubscriptionError("VALIDATION", f"{key} must be a string.", 422)
        # Price fields (base_price, final_price, discount_amount) and end_date are never read from the body.
        return {"subscription": repo.create_subscription(
            sport,
            student_id=body["student_id"],
            group_id=body["group_id"],
            type_id=body["type_id"],
            start_date=_admin_start_date(body),
            start_date_reason=body.get("start_date_reason"),
            payment_method=body.get("payment_method"),
            actor=body.get("actor"),
            discount_type_id=_opt_int(body, "discount_type_id"),
            custom_discount_amount=_custom_discount(body),
            custom_discount_reason=body.get("custom_discount_reason"),
            comment=body.get("comment"),
        )}

    return _repo_call(run, status=201)


@academy_subscription_api.get("/api/<string:sport>/students/<int:student_id>/subscriptions")
def student_subscriptions(sport: str, student_id: int):
    if err := _bad_sport(sport):
        return err
    if not academy_repo.user_belongs_to_type(student_id, sport):
        return _not_found("Student not found.")
    return _ok({"subscriptions": _serialize_deep(repo.list_student_subscriptions(student_id, sport))})


@academy_subscription_api.get("/api/<string:sport>/subscriptions")
def list_subscriptions(sport: str):
    if err := _bad_sport(sport):
        return err
    status = request.args.get("status") or None
    if status is not None and status not in repo.STATUSES:
        return _err("INVALID", f"status must be one of {', '.join(repo.STATUSES)}.", 400)
    return _ok({"subscriptions": _serialize_deep(repo.list_subscriptions(sport, status))})


_ACTIONS = {
    "confirm-payment": lambda sid, body: repo.confirm_payment(sid, body.get("actor"), body.get("payment_method")),
    "cancel": lambda sid, body: repo.cancel(sid, body.get("reason"), body.get("actor")),
    "extend": lambda sid, body: repo.extend(sid, body.get("days"), body.get("reason"), body.get("actor")),
    "freeze": lambda sid, body: repo.freeze(
        sid, _date(body, "from_date"), _date(body, "to_date"), body.get("reason"), body.get("actor")
    ),
}


@academy_subscription_api.post("/api/<string:sport>/subscriptions/<int:subscription_id>/<string:action>")
def subscription_action(sport: str, subscription_id: int, action: str):
    if err := _bad_sport(sport):
        return err
    if action not in _ACTIONS:
        return _not_found()
    existing = repo.get_subscription(subscription_id)
    if not existing or existing["sport"] != sport:
        return _not_found("Subscription not found.")
    return _repo_call(lambda: {"subscription": _ACTIONS[action](subscription_id, _body())})


# ---------------------------------------------------------------- trial -> student


@academy_subscription_api.post("/api/<string:sport>/trials/<int:trial_id>/student")
def trial_to_student(sport: str, trial_id: int):
    """Find or create the trial's student for the subscription modal; `subscribed` is untouched."""
    if err := _bad_sport(sport):
        return err
    if not academy_repo.trial_belongs_to_type(trial_id, sport):
        return _not_found("Trial not found.")
    student_id = academy_repo.find_or_create_user_for_trial(trial_id)
    return _ok({"student_id": student_id}) if student_id is not None else _not_found("Trial not found.")


# ---------------------------------------------------------------- comments (append-only)


@academy_subscription_api.get("/api/<string:sport>/students/<int:student_id>/comments")
def list_comments(sport: str, student_id: int):
    if err := _bad_sport(sport):
        return err
    if not academy_repo.user_belongs_to_type(student_id, sport):
        return _not_found("Student not found.")
    return _ok({"comments": _serialize_deep(repo.list_comments(student_id))})


@academy_subscription_api.post("/api/<string:sport>/students/<int:student_id>/comments")
def add_comment(sport: str, student_id: int):
    if err := _bad_sport(sport):
        return err
    if not academy_repo.user_belongs_to_type(student_id, sport):
        return _not_found("Student not found.")
    body = _body()
    return _repo_call(repo.add_comment, student_id, body.get("text"), body.get("actor"), body.get("attachment"),
                      status=201)


@academy_subscription_api.get("/api/<string:sport>/comments/<int:comment_id>/attachment")
def comment_attachment(sport: str, comment_id: int):
    if err := _bad_sport(sport):
        return err
    found = repo.get_attachment(comment_id, sport)
    if not found:
        return _not_found("Attachment not found.")
    data, mime, name = found
    return send_file(BytesIO(data), mimetype=mime, download_name=name, as_attachment=False)


# ---------------------------------------------------------------- archive / restore / delete


@academy_subscription_api.post("/api/<string:sport>/students/<int:student_id>/archive", defaults={"archived": True})
@academy_subscription_api.post("/api/<string:sport>/students/<int:student_id>/restore", defaults={"archived": False})
def archive_student(sport: str, student_id: int, archived: bool):
    if err := _bad_sport(sport):
        return err
    if not academy_repo.user_belongs_to_type(student_id, sport):
        return _not_found("Student not found.")
    row = repo.set_archived(student_id, archived, _body().get("actor"))
    return _ok(_serialize(row)) if row else _not_found("Student not found.")


@academy_subscription_api.delete("/api/<string:sport>/students/<int:student_id>")
def delete_student(sport: str, student_id: int):
    if err := _bad_sport(sport):
        return err
    if not academy_repo.user_belongs_to_type(student_id, sport):
        return _not_found("Student not found.")
    try:
        repo.delete_student(student_id, actor_is_admin=_body().get("actor_is_admin") is True)
    except repo.SubscriptionError as exc:
        return _exc(exc)
    return "", 204


# ---------------------------------------------------------------- academy clients


@academy_subscription_api.patch("/api/<string:sport>/clients/<string:phone>")
def patch_client(sport: str, phone: str):
    if err := _bad_sport(sport):
        return err
    body = _body()
    fields = {k: body[k] for k in ("parent_name", "new_phone") if k in body}
    return _repo_call(repo.update_client, sport, phone, body.get("actor"), **fields)


# ---------------------------------------------------------------- cash log


@academy_subscription_api.get("/api/<string:sport>/payments-log")
def payments_log(sport: str):
    """Payments entered on one Almaty day (default today) with totals per method, for the admin's cash check."""
    if err := _bad_sport(sport):
        return err
    try:
        day = _date(dict(request.args), "date", required=False) or repo.today()
    except repo.SubscriptionError as exc:
        return _exc(exc)
    return _ok(_serialize_deep(repo.payments_log(sport, day)))
