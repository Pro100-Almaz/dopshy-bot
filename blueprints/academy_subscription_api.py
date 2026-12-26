"""Academy subscriptions, catalogs and comments (sport-scoped, behind the backend proxy).

The backend enforces roles/permissions and injects `actor` (and `actor_is_admin`);
this blueprint trusts them because the request carries the service X-API-Key.
"""

from flask import Blueprint, jsonify, request

from blueprints.academy_api import _serialize
from blueprints.manager_api import _authenticate
from integrations.repo import academy_subscription_repo as repo

academy_subscription_api = Blueprint("academy_subscription_api", __name__)
academy_subscription_api.before_request(_authenticate)

_SPORTS = ("football", "boxing")


def _ok(data, status: int = 200):
    return jsonify({"ok": True, "data": data}), status


def _err(code: str, message: str, status: int):
    return jsonify({"ok": False, "code": code, "message": message}), status


def _validation(message: str):
    return _err("VALIDATION", message, 422)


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


# kind -> {field: (validator, error message)}; `required` fields must be present on create.
_RULES = {
    "trainers": {
        "full_name": (_nonempty_str, "full_name must be a non-empty string."),
        "is_active": (lambda v: isinstance(v, bool), "is_active must be a boolean."),
    },
    "subscription_types": {
        "name": (_nonempty_str, "name must be a non-empty string."),
        "audience": (lambda v: v in ("child", "adult"), "audience must be 'child' or 'adult'."),
        "duration_months": (lambda v: _is_int(v) and v >= 1, "duration_months must be an integer >= 1."),
        "price": (lambda v: _is_int(v) and v >= 0, "price must be an integer >= 0."),
        "perks": (lambda v: v is None or isinstance(v, str), "perks must be a string."),
        "is_active": (lambda v: isinstance(v, bool), "is_active must be a boolean."),
        "sort_order": (_is_int, "sort_order must be an integer."),
    },
    "discount_types": {
        "name": (_nonempty_str, "name must be a non-empty string."),
        "amount": (lambda v: _is_int(v) and v > 0, "amount must be an integer > 0."),
        "is_active": (lambda v: isinstance(v, bool), "is_active must be a boolean."),
        "sort_order": (_is_int, "sort_order must be an integer."),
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
        return _ok([_serialize(r) for r in list_fn(sport, include_inactive=_flag("include_inactive"))])

    def do_create(sport: str):
        if err := _bad_sport(sport):
            return err
        fields, message = _catalog_fields(kind, _body(), creating=True)
        if message:
            return _validation(message)
        return _ok(_serialize(create_fn(sport, **fields)), 201)

    def do_update(sport: str, item_id: int):
        if err := _bad_sport(sport):
            return err
        fields, message = _catalog_fields(kind, _body(), creating=False)
        if message:
            return _validation(message)
        row = update_fn(item_id, sport, **fields)
        return _ok(_serialize(row)) if row else _not_found()

    academy_subscription_api.add_url_rule(f"/api/<string:sport>/{path}", f"list_{kind}", do_list, methods=["GET"])
    academy_subscription_api.add_url_rule(f"/api/<string:sport>/{path}", f"create_{kind}", do_create, methods=["POST"])
    academy_subscription_api.add_url_rule(
        f"/api/<string:sport>/{path}/<int:item_id>", f"update_{kind}", do_update, methods=["PATCH"]
    )


_catalog_routes("trainers", "trainers")
_catalog_routes("subscription_types", "subscription-types")
_catalog_routes("discount_types", "discount-types")
