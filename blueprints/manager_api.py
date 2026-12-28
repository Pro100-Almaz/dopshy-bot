"""Manager API blueprint — endpoints the Google Apps Script manager UI calls.

Auth: X-API-Key header matched against config.X_SERVICE_TOKEN.
Rate limit: config.MANAGER_RATE_LIMIT requests/min per client IP.

All responses use the service envelope: {"ok": bool, "data"/"code"/"message"}.

POST body contract (simpler than spec-02's ISO form; the Apps Script in this
repo emits it):
    {field: int, date: "YYYY-MM-DD", time_start: "HH:MM", time_end: "HH:MM",
     customer: str, notes: str, client_token: str}
"""

import logging
import psycopg2
import threading
import time
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from flask import Blueprint, jsonify, request
from werkzeug.exceptions import HTTPException

import config
from integrations import apipay_client, apipay_service, booking_refunds, booking_service, client_notify, contract_billing
from integrations import consent_flow, test_context
from integrations.apipay_client import ApiPayError, KaspiClientMissing
from integrations.repo import academy_repo
from integrations.repo.academy_repo import deactivate_group_repo, setting_training_time, get_group_by_id, \
    create_or_update_group, on_manual_group_edit, on_manual_group_schedule_edit
from integrations.sheets.booking_sheets import refresh_week_sheet, _single_table_write, _single_table_erase, \
    upsert_booking_row
from integrations.repo import booking_repo as repo, postgres, history_repo
from integrations.repo import customer_discount_repo
from integrations.repo.bot_pause_repo import get_statuses, normalize_phone, set_bot_paused
from chat.conversation import list_contacts as _list_conversation_contacts
from integrations.sheets.trial_sheets import refresh_all_trials, refresh_all_groups

logger = logging.getLogger(__name__)

_LOCAL_TZ = ZoneInfo(config.BOOKING_TIMEZONE)

manager_api = Blueprint("manager_api", __name__)


@manager_api.errorhandler(HTTPException)
def _manager_http_exception(exc: HTTPException):
    """Keep errors raised inside manager routes in the service JSON envelope."""
    return jsonify({
        "ok": False,
        "code": exc.name.upper().replace(" ", "_"),
        "message": exc.description,
    }), exc.code


@manager_api.errorhandler(Exception)
def _manager_unhandled_exception(exc: Exception):
    """Never leak Flask's HTML error page to the JSON-only proxy backend."""
    error_id = str(uuid.uuid4())
    logger.exception("[MANAGER_API] Unhandled error id=%s", error_id)

    if isinstance(exc, (psycopg2.errors.UndefinedTable,
                        psycopg2.errors.UndefinedColumn)):
        code = "DATABASE_SCHEMA_OUTDATED"
        message = "Database schema is not up to date. Apply pending migrations."
        status = 503
    elif isinstance(exc, (psycopg2.OperationalError, psycopg2.InterfaceError)):
        code = "DATABASE_UNAVAILABLE"
        message = "Database is temporarily unavailable."
        status = 503
    else:
        code = "INTERNAL_ERROR"
        message = "Unexpected manager API error."
        status = 500

    return jsonify({
        "ok": False,
        "code": code,
        "message": message,
        "error_id": error_id,
    }), status

# States in which a booking no longer occupies a slot on the week sheet.
_TERMINAL_BOOKING_STATES = {"cancelled", "unpaid", "failed"}

# Manager status changes the client is told about, and what they are told.
# 'failed' and 'draft' are absent on purpose: the first is our own bookkeeping
# for a booking that never became one, the second was never visible to anybody.
_STATE_NOTIFICATIONS = {
    "confirmed": "manager_confirmed",
    "cancelled": "manager_cancelled",
    "unpaid": "manager_unpaid",
}

_CONTACT_BOT_TYPES = {
    "arena": {
        "ycloud_bot_name": "arena",
        "app_bot_name": "dopsy_bot",
        "phone_number_id": config.WHATSAPP_PHONE_NUMBER_ID_BOT_1,
        "group_type": None,
    },
    "football_academy": {
        "ycloud_bot_name": "football_academy",
        "app_bot_name": "dopsy_fs_school",
        "phone_number_id": config.WHATSAPP_PHONE_NUMBER_ID_BOT_2,
        "group_type": "football",
    },
    "boxing_academy": {
        "ycloud_bot_name": "boxing_academy",
        "app_bot_name": "dopsy_boxing",
        "phone_number_id": config.WHATSAPP_PHONE_NUMBER_ID_BOT_3,
        "group_type": "boxing",
    },
}

_rate_lock = threading.Lock()
_rate_hits: dict[str, list[float]] = {}


def _rate_limited(ip: str) -> bool:
    now = time.monotonic()
    with _rate_lock:
        hits = [t for t in _rate_hits.get(ip, []) if now - t < 60]
        if len(hits) >= config.MANAGER_RATE_LIMIT:
            _rate_hits[ip] = hits
            return True
        hits.append(now)
        _rate_hits[ip] = hits
    return False


def _serialize(b: dict) -> dict:
    out = dict(b)
    for k, v in out.items():
        if isinstance(v, (date, datetime)):
            out[k] = v.isoformat()
        elif isinstance(v, Decimal):
            out[k] = float(v)
        elif isinstance(v, uuid.UUID):  # e.g. group_transition
            out[k] = str(v)
        elif hasattr(v, "isoformat"):  # time
            out[k] = str(v)[:5]
        elif v is None:
            out[k] = ""
    return out


def _manager_request_token() -> str:
    bearer = request.headers.get("Authorization", "")
    if bearer.lower().startswith("bearer "):
        return bearer[7:].strip()
    return request.headers.get("X-API-Key", "")


@manager_api.before_request
def _authenticate():
    if request.method == "OPTIONS":
        return None

    if not config.X_SERVICE_TOKEN:
        return jsonify({"ok": False, "code": "NOT_CONFIGURED",
                        "message": "Manager API is not configured."}), 503
    if _manager_request_token() != config.X_SERVICE_TOKEN:
        return jsonify({"ok": False, "code": "UNAUTHORIZED", "message": "Bad API key."}), 401
    if _rate_limited(request.remote_addr or "unknown"):
        return jsonify({"ok": False, "code": "RATE_LIMITED",
                        "message": "Too many requests."}), 429
    return None


def _combine_bookings_payments(bookings: list[dict], payments: list[dict]) -> list[dict]:
    """Attach aggregated payment info to each booking row.

    `paid_api` is the SUM of every accepted payment on the booking, matched on
    payments.booking_id — WhatsApp receipts and ApiPay avans alike. A booking
    settled in several parts reports its full total, and one with no payments
    at all reports 0 rather than omitting the key.
    """
    totals: dict[int, Decimal] = {}
    latest_receipt: dict[int, datetime] = {}
    for payment in payments:
        bid = payment["booking_id"]
        totals[bid] = totals.get(bid, Decimal(0)) + Decimal(str(payment.get("amount") or 0))
        rd = payment.get("receipt_date")
        if rd and (latest_receipt.get(bid) is None or rd > latest_receipt[bid]):
            latest_receipt[bid] = rd

    for booking in bookings:
        bid = booking["id"]
        booking["paid_api"] = totals.get(bid, Decimal(0))
        booking["last_receipt_date"] = latest_receipt.get(bid)
        for p in ("paid_kaspi_qr", "paid_cash", "paid_avans"):
            booking[p] = booking.get(p) or 0
        # Money that really arrived (owner answers 1-2): the avans counts only
        # once received, never twice with its ApiPay payment; plus what is left
        # to collect and whether the ended game still needs closing.
        booking.update(booking_refunds.money(booking, booking["paid_api"],
                                             booking.get("refunded_total") or 0))
        booking["avans_received"] = booking.get("avans_received_at") is not None
        if booking.get("is_fs_dopsy"):
            booking["phone"] = None  # the hidden system customer is never shown
    return bookings


def _api_key_actor() -> str:
    return "manager:" + (config.X_SERVICE_TOKEN[:6] if config.X_SERVICE_TOKEN else "?")


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@manager_api.get("/api/manager/bookings")
def list_bookings():
    today = date.today()
    start = request.args.get("from", str(today))
    end = request.args.get("to", str(today + timedelta(days=30)))
    rows = repo.get_bookings_in_range(
        # start, end, states=("draft", "awaiting_payment", "confirmed", "unpaid")
        start, end, states=("awaiting_consent", "awaiting_payment", "confirmed", "unpaid")
    )
    payments = booking_service.get_payments()
    rows = _combine_bookings_payments(rows, payments)
    return jsonify({"ok": True, "data": [_serialize(r) for r in rows]}), 200


@manager_api.get("/api/manager/bookings/all")
def list_all_bookings():
    """Every booking (all non-terminal states), deduped, with aggregated
    payment info. Consumed by the backend's staff `GET /bookings`
    (bookings:list-all). Mirrors `list_bookings` but without a date window.
    """
    page = request.args.get("page", type=int)
    search = request.args.get("search", type=str)
    if page is not None and page < 1:
        return jsonify({
            "ok": False,
            "code": "INVALID",
            "message": "page must be a positive integer."
        }), 400

    rows = repo.get_all_bookings(page=page, search=search)
    payments = booking_service.get_payments()
    rows = _combine_bookings_payments(rows, payments)
    return jsonify({"ok": True, "data": [_serialize(r) for r in rows]}), 200


@manager_api.get("/api/manager/bookings/<int:booking_id>")
def get_booking(booking_id: int):
    """Full detail for a single booking, with aggregated payment info.

    Mirrors the list endpoints: the raw booking row is enriched with the total
    of all accepted payments (`paid_api`), the latest receipt date
    (`last_receipt_date`) and the manual payment buckets, so a manager can see
    everything about one booking in a single round trip.
    """
    row = repo.get_booking(booking_id)
    if not row:
        return jsonify({"ok": False, "code": "NOT_FOUND", "message": "Бронь не найдена."}), 404
    payments = booking_service.get_payments()
    row = _combine_bookings_payments([row], payments)[0]
    return jsonify({"ok": True, "data": _serialize(row)}), 200


@manager_api.get("/api/manager/bookings/range/<string:start_date>/<string:end_date>")
def get_bookings_in_range(start_date: str, end_date: str):
    # field omitted from the URL → None → all fields in the range.
    page = request.args.get("page", type=int)
    field = request.args.get("field", type=int)
    search = request.args.get("search", type=str)

    if page is not None and page < 1:
        return jsonify({
            "ok": False,
            "code": "INVALID",
            "message": "page must be a positive integer."
        }), 400


    if field is not None and not 1 <= field <= 3:
        return jsonify({
            "ok": False,
            "code": "INVALID_FIELD",
            "message": "field must be between 1 and 3.",
        }), 400

    rows = repo.get_bookings_in_range(
        start_date, end_date, states=("draft", "awaiting_consent", "awaiting_payment", "confirmed", "unpaid"),
        field=field, page=page, search=search
    )
    payments = booking_service.get_payments()
    rows = _combine_bookings_payments(rows, payments)
    return jsonify({
        "ok": True,
        "data": [_serialize(r) for r in rows]
    }), 200


def _page_args() -> tuple[int, int, int]:
    """Parse ?page and ?page_size into (page, page_size, offset).

    page is 1-based; page_size defaults to config.PAGE_SIZE and is capped at 100.
    Invalid values fall back to defaults rather than erroring.
    """
    try:
        page = max(1, int(request.args.get("page", 1)))
    except (TypeError, ValueError):
        page = 1
    try:
        page_size = int(request.args.get("page_size", config.PAGE_SIZE))
    except (TypeError, ValueError):
        page_size = config.PAGE_SIZE
    page_size = max(1, min(page_size, 100))
    return page, page_size, (page - 1) * page_size


def _contact_bot_type_arg() -> tuple[dict | None, tuple | None]:
    bot_type = request.args.get("bot_type")
    if bot_type is None or bot_type == "":
        return None, None
    cfg = _CONTACT_BOT_TYPES.get(bot_type)
    if cfg is None:
        return None, (jsonify({
            "ok": False,
            "code": "INVALID",
            "message": "bot_type must be arena, football_academy, or boxing_academy.",
        }), 400)
    return cfg, None


def _bot_type_config(bot_type: str | None) -> tuple[dict | None, tuple | None]:
    bot_type = bot_type or "arena"
    cfg = _CONTACT_BOT_TYPES.get(bot_type)
    if cfg is None:
        return None, (jsonify({
            "ok": False,
            "code": "INVALID",
            "message": "bot_type must be arena, football_academy, or boxing_academy.",
        }), 400)
    return cfg, None


def _paginated(rows: list[dict], total: int, page: int, page_size: int):
    return jsonify({
        "ok": True,
        "data": [_serialize(r) for r in rows],
        "page": page,
        "page_size": page_size,
        "total": total,
        "total_pages": (total + page_size - 1) // page_size,
    }), 200


@manager_api.get("/api/manager/history")
def list_history():
    """Booking change history (newest first), paginated.

    Optional filters:
      ?source=<exact>            exact source (a bot source such as 'whatsapp',
                                 'chatbot:Бот' or 'bot:ApiPay', or a manager id/email)
      ?channel=whatsapp|manager  bot-driven (incl. 'bot:*') vs manager-driven
    Pagination: ?page=<1-based> &page_size=<n> (default config.PAGE_SIZE, max 100).
    Without a filter, returns every history row.
    """
    page, page_size, offset = _page_args()
    source = request.args.get("source")
    channel = request.args.get("channel")
    if source:
        rows, total = history_repo.get_history_by_source(source, page_size, offset)
    elif channel == "whatsapp":
        rows, total = history_repo.get_whatsapp_history(page_size, offset)
    elif channel == "manager":
        rows, total = history_repo.get_manager_history(limit=page_size, offset=offset)
    else:
        rows, total = history_repo.get_all_history(page_size, offset)
    return _paginated(rows, total, page, page_size)


@manager_api.get("/api/manager/history/range/<string:start_date>/<string:end_date>")
def get_history_in_range(start_date: str, end_date: str):
    """History rows with created_at in [start_date, end_date] (inclusive), paginated.

    Bare dates ('YYYY-MM-DD') expand the end to end-of-day so the whole
    end date is included; full timestamps are passed through unchanged.
    Pagination: ?page=<1-based> &page_size=<n> (default config.PAGE_SIZE, max 100).
    """
    page, page_size, offset = _page_args()
    end = end_date if len(end_date) > 10 else f"{end_date} 23:59:59.999999"
    rows, total = history_repo.get_history_between(start_date, end, page_size, offset)
    return _paginated(rows, total, page, page_size)


@manager_api.get("/api/manager/history/source/<string:source>")
def get_history_by_source(source: str):
    """History rows from one exact source (a bot source such as 'whatsapp',
    'chatbot:Бот' or 'bot:ApiPay', or a manager id/email), newest first, paginated.

    Pagination: ?page=<1-based> &page_size=<n> (default config.PAGE_SIZE, max 100).
    """
    page, page_size, offset = _page_args()
    rows, total = history_repo.get_history_by_source(source, page_size, offset)
    return _paginated(rows, total, page, page_size)


@manager_api.get("/api/manager/bookings/<int:booking_id>/history")
def get_booking_history(booking_id: int):
    """Chronological change history for a single booking (oldest first), paginated.

    Pagination: ?page=<1-based> &page_size=<n> (default config.PAGE_SIZE, max 100).
    """
    page, page_size, offset = _page_args()
    rows, total = history_repo.get_history_for_booking(booking_id, page_size, offset)
    return _paginated(rows, total, page, page_size)


@manager_api.get("/api/manager/fields")
def get_fields_info():
    prices = repo.get_field_prices()  # list of BotPriceRow
    fields = repo.get_fields_info()   # list of BotFieldRow
    return jsonify({"ok": True, "data": {
        "prices": [_serialize(p) for p in prices],
        "fields": [_serialize(f) for f in fields],
    }}), 200


def _validate_contract_body(body: dict, creating: bool = False) -> dict | None:
    required = ("customer_name", "start_date", "end_date", "price")
    # Price is manual and may be any numeric amount, including zero. The other
    # required values must remain non-empty.
    missing = [k for k in required if k not in body or body[k] is None]
    empty_text = [k for k in required[:-1] if not body.get(k)]
    if creating and (missing or empty_text):
        return {"code": "INVALID", "message": "customer_name, start_date, end_date and price are required."}
    status = body.get("status")
    if status and status not in booking_service._CONTRACT_STATES:
        return {"code": "INVALID_STATUS", "message": "Недопустимый статус договора."}
    if "has_signed_contract" in body and not isinstance(body["has_signed_contract"], bool):
        return {"code": "INVALID", "message": "has_signed_contract must be a boolean."}
    return None


@manager_api.get("/api/manager/contracts")
def list_contracts():
    page = request.args.get("page", type=int)
    search = request.args.get("search", type=str)
    if page is not None and page < 1:
        return jsonify({"ok": False, "code": "INVALID",
                        "message": "page must be a positive integer."}), 400
    rows = repo.get_contracts(page=page, search=search)
    return jsonify({"ok": True, "data": [_serialize(r) for r in rows]}), 200


@manager_api.get("/api/manager/contracts/<int:contract_id>")
def get_contract(contract_id: int):
    row = repo.get_contract(contract_id)
    if not row:
        return jsonify({"ok": False, "code": "NOT_FOUND", "message": "Договор не найден."}), 404
    return jsonify({"ok": True, "data": _serialize(row)}), 200


@manager_api.post("/api/manager/contracts")
def create_contract():
    body = request.get_json(silent=True) or {}
    invalid = _validate_contract_body(body, creating=True)
    if invalid:
        return jsonify({"ok": False, **invalid}), 400
    res = booking_service.create_contract(
        customer_name=body["customer_name"],
        phone=body.get("phone"),
        start_date=body["start_date"],
        end_date=body["end_date"],
        price=body["price"],
        status=body.get("status") or "confirmed",
        notes=body.get("notes"),
        source=body.get("source") or body.get("updated_by") or "contract",
        slots=body.get("slots"),
        actor_id=_api_key_actor(),
        payment_plan=body.get("payment_plan"),
        has_signed_contract=body.get("has_signed_contract", False),
    )
    if res["ok"]:
        for bid in (res.get("data") or {}).get("booking_ids", []):
            booking_row = repo.get_booking(bid)
            if booking_row:
                _single_table_write(booking_row)
    return jsonify(_jsonable(res)), _contract_status_code(res)


@manager_api.patch("/api/manager/contracts/<int:contract_id>")
def patch_contract(contract_id: int):
    body = request.get_json(silent=True) or {}
    invalid = _validate_contract_body(body)
    if invalid:
        return jsonify({"ok": False, **invalid}), 400
    patch = {k: body[k] for k in (
        "customer_name", "phone", "start_date", "end_date", "price", "status", "notes", "source",
        "has_signed_contract"
    ) if k in body}
    res = booking_service.update_contract(contract_id, actor_id=_api_key_actor(), **patch)
    if res["ok"] and "status" in patch:
        refresh_week_sheet()
    return jsonify(res), _contract_status_code(res)


@manager_api.delete("/api/manager/contracts/<int:contract_id>")
def delete_contract(contract_id: int):
    res = booking_service.cancel_contract(contract_id, actor_id=_api_key_actor())
    if res["ok"]:
        refresh_week_sheet()
    return jsonify(res), (200 if res["ok"] else 404)


@manager_api.post("/api/manager/contracts/<int:contract_id>/bookings/batch")
def create_contract_bookings_batch(contract_id: int):
    body = request.get_json(silent=True) or {}
    slots = body.get("slots")
    res = booking_service.add_contract_bookings(
        contract_id, slots, actor_id=_api_key_actor(),
        source=body.get("source") or body.get("updated_by") or "contract",
    )
    if res["ok"]:
        for bid in (res.get("data") or {}).get("booking_ids", []):
            booking_row = repo.get_booking(bid)
            if booking_row:
                _single_table_write(booking_row)
    status_code = 200 if res["ok"] else (409 if res.get("code") == "SLOT_TAKEN" else 400)
    if res.get("code") == "NOT_FOUND":
        status_code = 404
    return jsonify(res), status_code


@manager_api.patch("/api/manager/contracts/<int:contract_id>/bookings/batch")
def patch_contract_bookings_batch(contract_id: int):
    body = request.get_json(silent=True) or {}
    items = body.get("bookings")
    if not isinstance(items, list) or not items:
        return jsonify({"ok": False, "code": "INVALID",
                        "message": "bookings must be a non-empty list."}), 400
    try:
        booking_ids = [
            int(item.get("booking_id") or item.get("id"))
            for item in items
            if isinstance(item, dict) and (item.get("booking_id") or item.get("id"))
        ]
    except (TypeError, ValueError):
        return jsonify({"ok": False, "code": "INVALID",
                        "message": "all bookings must include a numeric booking_id."}), 400
    if len(booking_ids) != len(items) or not repo.contract_owns_bookings(contract_id, booking_ids):
        return jsonify({"ok": False, "code": "INVALID",
                        "message": "all bookings must belong to this contract."}), 400
    updated = []
    for item in items:
        patch = dict(item)
        bid = int(patch.pop("booking_id")) if "booking_id" in patch else int(patch.pop("id"))
        res = booking_service.manager_update_booking(bid, actor_id=_api_key_actor(), **patch)
        if not res["ok"]:
            return jsonify(res), (409 if res.get("code") == "SLOT_TAKEN" else 404)
        updated.append(bid)
        booking_row = repo.get_booking(bid)
        if booking_row:
            upsert_booking_row(booking_row)
            _single_table_write(booking_row)
    return jsonify({"ok": True, "data": {"contract_id": contract_id, "updated_ids": updated}}), 200


@manager_api.delete("/api/manager/contracts/<int:contract_id>/bookings/batch")
def delete_contract_bookings_batch(contract_id: int):
    body = request.get_json(silent=True) or {}
    booking_ids = body.get("booking_ids")
    if booking_ids is not None and (not isinstance(booking_ids, list) or not all(isinstance(x, int) for x in booking_ids)):
        return jsonify({"ok": False, "code": "INVALID",
                        "message": "booking_ids must be a list of integers."}), 400
    if booking_ids and not repo.contract_owns_bookings(contract_id, booking_ids):
        return jsonify({"ok": False, "code": "INVALID",
                        "message": "all bookings must belong to this contract."}), 400
    res = booking_service.cancel_contract_bookings(
        contract_id, booking_ids=booking_ids, actor_id=_api_key_actor(),
    )
    if res["ok"]:
        refresh_week_sheet()
    return jsonify(res), (200 if res["ok"] else 404)


# ---------------------------------------------------------------------------
# Contract payment plans (integrations/contract_billing.py, docs/contract_payments.md)
# ---------------------------------------------------------------------------

def _jsonable(value):
    """JSON-safe copy that keeps None as null (unlike `_serialize`, which is
    flat and turns None into "" for the sheet)."""
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    return value


def _contract_status_code(res: dict) -> int:
    if res.get("ok"):
        return 200
    return {"SLOT_TAKEN": 409, "NOT_FOUND": 404,
            "PAYMENT_PROVIDER_ERROR": 502}.get(res.get("code"), 400)


@manager_api.post("/api/manager/contracts/check-slots")
def check_contract_slots():
    """Which of these slots are already taken? Writes nothing.

    Body: ``{slots: [...], start_date?, end_date?}``. Answers every conflicting
    occurrence, so the modal can show them all before the manager submits.
    """
    body = request.get_json(silent=True) or {}
    slots, err = booking_service._normalize_contract_slots(body.get("slots"))
    if err:
        return jsonify(err), 400
    if body.get("start_date") and body.get("end_date") and not \
            booking_service._contract_slots_in_range(slots, body["start_date"], body["end_date"]):
        return jsonify({"ok": False, "code": "INVALID",
                        "message": "contract booking slots must be within start_date and end_date."}), 400
    conflicts = booking_service.find_slot_conflicts(slots)
    return jsonify({"ok": True, "data": {
        "free": not conflicts,
        "conflicts": conflicts,
        "occurrences": booking_service.count_slot_occurrences(slots),
    }}), 200


@manager_api.post("/api/manager/contracts/payment-plan/preview")
def preview_contract_payment_plan():
    """The installments a plan would create — for step 5 of the modal. Writes nothing."""
    body = request.get_json(silent=True) or {}
    if body.get("slots"):
        slots, err = booking_service._normalize_contract_slots(body["slots"])
        if err:
            return jsonify(err), 400
    else:
        slots = []
    res = contract_billing.preview_plan(
        body.get("payment_plan"), price=body.get("price"),
        start_date=body.get("start_date"), end_date=body.get("end_date"),
        phone=body.get("phone"), slots=slots)
    return jsonify(_jsonable(res)), _contract_status_code(res)


@manager_api.get("/api/manager/contracts/<int:contract_id>/payments")
def get_contract_payments(contract_id: int):
    res = contract_billing.get_plan(contract_id)
    return jsonify(_jsonable(res)), _contract_status_code(res)


@manager_api.put("/api/manager/contracts/<int:contract_id>/payment-plan")
def put_contract_payment_plan(contract_id: int):
    body = request.get_json(silent=True) or {}
    res = contract_billing.replace_plan(contract_id, body.get("payment_plan", body))
    return jsonify(_jsonable(res)), _contract_status_code(res)


@manager_api.delete("/api/manager/contracts/<int:contract_id>/payment-plan")
def delete_contract_payment_plan(contract_id: int):
    res = contract_billing.stop_plan(contract_id)
    return jsonify(_jsonable(res)), _contract_status_code(res)


@manager_api.patch("/api/manager/contracts/<int:contract_id>/installments/<int:installment_id>")
def patch_contract_installment(contract_id: int, installment_id: int):
    body = request.get_json(silent=True) or {}
    fields = {k: body[k] for k in ("amount", "due_date") if k in body}
    if not fields:
        return jsonify({"ok": False, "code": "INVALID",
                        "message": "Передайте amount и/или due_date."}), 400
    res = contract_billing.update_installment(contract_id, installment_id, fields)
    return jsonify(_jsonable(res)), _contract_status_code(res)


@manager_api.post("/api/manager/contracts/<int:contract_id>/installments/<int:installment_id>/mark-paid")
def mark_contract_installment_paid(contract_id: int, installment_id: int):
    body = request.get_json(silent=True) or {}
    res = contract_billing.mark_installment_paid(
        contract_id, installment_id, amount=body.get("amount"),
        note=body.get("note") or f"manual:{_api_key_actor() or 'manager'}")
    return jsonify(_jsonable(res)), _contract_status_code(res)


@manager_api.post("/api/manager/contracts/<int:contract_id>/installments/<int:installment_id>/send")
def send_contract_installment(contract_id: int, installment_id: int):
    res = contract_billing.send_installment_now(contract_id, installment_id)
    return jsonify(_jsonable(res)), _contract_status_code(res)


@manager_api.post("/api/manager/bookings")
def create_booking():
    body = request.get_json(silent=True) or {}
    required = ("field", "date", "time_start", "time_end")
    repeat = body.get("repeat", "none")
    end_date = body.get("end_date")
    if not all(body.get(k) for k in required) or (repeat != "none" and not end_date):
        return jsonify({"ok": False, "code": "INVALID",
                        "message": "field, date, time_start, time_end are required."}), 400
    if body.get("fs_dopsy"):
        return jsonify({"ok": False, "code": "INVALID",
                        "message": "FS Dopsy бронь создаётся через /api/manager/bookings/batch."}), 400

    # AVANS: with ApiPay on, a one-off booking for a client with a phone is
    # billed an avans. The admin books on the client's behalf, so the offer
    # counts as accepted — no WhatsApp consent dialog: the Kaspi invoice (or
    # the payment link) goes out at once, exactly as for a one-slot batch, and
    # the client's "booking created" message states the offer. Repeating or
    # phone-less bookings carry no avans and are created as before.
    hold_without_payment = body.get("hold_without_payment", False)
    if not isinstance(hold_without_payment, bool):
        return jsonify({"ok": False, "code": "INVALID",
                        "message": "hold_without_payment must be a boolean."}), 400

    if not hold_without_payment and config.APIPAY_ENABLED and repeat == "none" \
            and body.get("phone"):
        payload, status = _create_bookings_batch({
            "slots": [{k: body[k] for k in ("field", "date", "time_start", "time_end")}],
            **{k: body[k] for k in ("customer", "phone", "kaspi_phone", "notes",
                                    "price_total", "prepayment", "discount_id",
                                    "customer_id", "lang") if k in body},
            "source": body.get("updated_by", "Неизвестен"),
        })
        if payload.get("ok") and payload.get("booking_ids"):
            # The single endpoint's own shape: `data.booking_id`.
            payload["data"]["booking_id"] = payload["booking_ids"][-1]
        return jsonify(payload), status

    state = "confirmed"
    reserved_until = body.get("reserved_until")
    consent_hook = None
    if hold_without_payment:
        state = "awaiting_payment"
        reserved_until = 24 * 60
        consent_hook = _hold_without_payment_hook(
            body.get("source") or body.get("updated_by") or "manager")

    res = booking_service.manager_create_booking(
        field=int(body["field"]),
        repeat=repeat,
        date=body["date"],
        end_date=end_date or body["date"],
        time_start=body["time_start"],
        time_end=body["time_end"],
        customer=body.get("customer"),
        phone=body.get("phone"),
        notes=body.get("notes"),
        price_total=body.get("price_total"),
        prepayment=0 if hold_without_payment else body.get("prepayment"),
        discount_id=body.get("discount_id"),
        customer_id=body.get("customer_id"),
        client_token=body.get("client_token"),
        actor_id=_api_key_actor(),
        reserved_until=reserved_until,
        updated_by=body.get("updated_by", "Неизвестен"),
        state=state,
        on_created=consent_hook,
        force_reserved_until=hold_without_payment,
    )

    if res["ok"] and res.get("data", {}).get("booking_id"):
        booking_row = repo.get_booking(res["data"]["booking_id"])
        _single_table_write(booking_row)

    return jsonify(res), (200 if res["ok"] else 409)


def _hold_without_payment_hook(source: str):
    """Mark newly created rows as explicit admin holds and audit them."""
    def hook(cur, ctx) -> dict:
        booking_ids = ctx["booking_ids"] if isinstance(ctx, dict) else ctx
        cur.execute(
            "UPDATE bookings SET payment_method = 'hold_without_payment', "
            "paid_avans = 0, updated_at = NOW() WHERE id = ANY(%s)",
            (list(booking_ids),),
        )
        for booking_id in booking_ids:
            history_repo._record_history(
                cur, booking_id, source,
                description="Слот 24 сағатқа төлемсіз ұсталды (админ)",
            )
        return {"hold_without_payment": True}

    return hook


def _fs_dopsy_hook(source: str):
    """ТЗ item 2: flag the new rows as the club's own «FS Dopsy» use and audit it."""
    def hook(cur, ctx: dict) -> dict:
        cur.execute(
            "UPDATE bookings SET is_fs_dopsy = TRUE, paid_avans = 0, reserved_until = NULL, updated_at = NOW() "
            "WHERE id = ANY(%s)", (list(ctx["booking_ids"]),))
        for booking_id in ctx["booking_ids"]:
            history_repo._record_history(
                cur, booking_id, source,
                description="Бронь FS Dopsy (внутренняя, 0 ₸): без аванса, счёта и сообщений клиенту")
        return {"fs_dopsy": True}
    return hook


def _site_link_hook(consent: dict, kaspi_phone: str, consent_channel: str = "site"):
    """Website/admin booking whose payment number cannot get a Kaspi invoice:
    the consent is stored and the bookings wait for a payment by link."""
    def hook(cur, ctx: dict) -> dict:
        if ctx["chargeable_count"] == 0:
            return {}
        consent_flow.record_consent(cur, ctx["booking_ids"], consent_channel,
                                    offer_version=consent.get("offer_version"),
                                    text_version=consent.get("text_version"))
        consent_flow.mark_link(cur, ctx["chargeable_booking_ids"])
        amount = ctx.get("prepayment") or ctx["chargeable_count"] * config.APIPAY_AVANS_PER_BOOKING
        return {"link": {"amount": amount, "booking_ids": ctx["chargeable_booking_ids"],
                         "payment_phone": kaspi_phone}}
    return hook


def _notify_site_booking(phone, data: dict, key: str, **fields) -> None:
    """WhatsApp the website client about their new booking (as a template when
    they have not written to the bot in 24h). Off-thread; never raises."""
    rows = repo.get_bookings(data.get("booking_ids") or [])
    client_notify.send_async(phone, key, slots=client_notify.fmt_slots(rows), **fields)


@manager_api.post("/api/manager/kaspi/check")
def check_kaspi_number():
    """Does Kaspi know this number? The admin form calls it before booking.

    Body: `{"phone": "+7 701 555 12 12"}`. 200 `{ok, has_kaspi, phone,
    client_name, checked}` — `has_kaspi: false` is an answer, not an error.
    400 INVALID: not a Kazakh number. 502 KASPI_CHECK_FAILED: ApiPay could not
    be asked, so nothing is known — the caller must not treat it as valid.
    `checked: false` means ApiPay is off or APIPAY_CHECK_CLIENT is disabled:
    there is nothing to verify, and booking does not require it either.
    """
    body = request.get_json(silent=True) or {}
    phone = body.get("phone")
    if not phone or not isinstance(phone, str):
        return jsonify({"ok": False, "code": "INVALID",
                        "message": "phone обязателен."}), 400
    if not (config.APIPAY_ENABLED and config.APIPAY_CHECK_CLIENT):
        return jsonify({"ok": True, "has_kaspi": True, "checked": False,
                        "phone": phone, "client_name": None}), 200
    try:
        normalized = apipay_client.normalize_phone(phone)
    except ApiPayError as exc:
        return jsonify({"ok": False, "code": "INVALID", "message": str(exc)}), 400
    try:
        result = apipay_client.check_client(normalized)
    except ApiPayError as exc:
        logger.error("[MANAGER_API] Проверка номера %s в Kaspi не удалась: %s", normalized, exc)
        return jsonify({"ok": False, "code": "KASPI_CHECK_FAILED",
                        "message": "Не удалось проверить номер в Kaspi. Попробуйте ещё раз."}), 502
    return jsonify({"ok": True, "has_kaspi": bool(result.get("has_kaspi")), "checked": True,
                    "phone": normalized, "client_name": result.get("client_name")}), 200


@manager_api.post("/api/manager/bookings/batch")
def create_bookings_batch():
    """Create bookings for a single customer from a list of (repeating) slots.

    Body: {slots: [{field, date, time_start, time_end,
                    repeat_mode?, repeat_until?}, ...],
           customer?, phone?, notes?, prepayment?, updated_by?}
    (`reserved_until` is ignored: holds are PAYMENT_TTL_SECONDS, 24h for
    `hold_without_payment`.)
    Each slot is one merged interval; the backend expands `repeat_mode`
    (none|daily|weekly|monthly, until `repeat_until`) into one booking per
    occurrence. Creation is atomic: a single conflict rejects the whole batch.
    See booking_service.manager_create_bookings_batch.

    AVANS: when ApiPay is configured, ONE invoice is created for the whole
    batch — APIPAY_AVANS_PER_BOOKING (10 000 ₸) x the number of non-repeating
    slots. Repeating slots carry no avans. No invoice is ever raised before
    the client agreed to the offer:

      * WEBSITE (`consent` present, or `channel: "site"`): the client ticked
        the offer checkbox. `consent` must be `{accepted: true, offer_version?,
        text_version?}`, else 400 CONSENT_REQUIRED. The consent is stored on the
        bookings (channel 'site') and the invoice goes to `kaspi_phone`
        (default `phone`) at once, in the same transaction as the bookings.
      * MANAGER (no `consent`): the admin books on the client's behalf, so
        the offer counts as accepted (consent channel 'admin') — no WhatsApp
        consent dialog. The invoice goes to `kaspi_phone`, else the client's
        last Kaspi number, else `phone`, at once. If it cannot be sent, the
        bookings are kept and the client pays by the Kaspi link instead.

    Either way the client gets one WhatsApp message: the booking, how to pay,
    and that booking means accepting the offer (OFFER_URL).
    """
    payload, status = _create_bookings_batch(request.get_json(silent=True) or {})
    return jsonify(payload), status


def _create_bookings_batch(body: dict) -> tuple[dict, int]:
    """`create_bookings_batch` minus the HTTP layer; also used by the single
    booking endpoint for a one-off ApiPay booking. Returns (payload, status)."""
    hold_without_payment = body.get("hold_without_payment", False)
    if not isinstance(hold_without_payment, bool):
        return {"ok": False, "code": "INVALID",
                "message": "hold_without_payment must be a boolean."}, 400
    fs_dopsy = body.get("fs_dopsy", False)
    if not isinstance(fs_dopsy, bool):
        return {"ok": False, "code": "INVALID", "message": "fs_dopsy must be a boolean."}, 400
    if fs_dopsy:
        if hold_without_payment or body.get("consent") is not None or body.get("channel") == "site":
            return {"ok": False, "code": "INVALID",
                    "message": "FS Dopsy бронь не может быть удержанием или бронью с сайта."}, 400
        # The club's own use of the field: always the system customer, free,
        # no avans/discount — whatever client fields the caller sent.
        slots = body.get("slots")
        body = {
            "slots": [{k: v for k, v in s.items() if k != "discount_id"} if isinstance(s, dict) else s
                      for s in slots] if isinstance(slots, list) else slots,
            "customer": config.FS_DOPSY_NAME, "phone": config.FS_DOPSY_PHONE,
            "notes": body.get("notes"), "price_total": 0, "prepayment": 0,
            "source": body.get("source") or body.get("updated_by") or "Неизвестен",
        }
    consent = body.get("consent")
    is_site = consent is not None or body.get("channel") == "site"
    if not hold_without_payment and is_site and not (
        isinstance(consent, dict) and consent.get("accepted") is True
    ):
        return {"ok": False, "code": "CONSENT_REQUIRED",
                "message": "Для брони необходимо согласиться с офертой."}, 400
    slots = body.get("slots")
    if not isinstance(slots, list) or not slots:
        return {"ok": False, "code": "INVALID",
                "message": "slots must be a non-empty list."}, 400

    valid_modes = ("none", "daily", "weekly", "monthly")
    total_occurrences = 0
    for s in slots:
        if not isinstance(s, dict) or not all(s.get(k) for k in ("field", "date", "time_start", "time_end")):
            return {"ok": False, "code": "INVALID",
                    "message": "each slot needs field, date, time_start, time_end."}, 400
        mode = s.get("repeat_mode") or "none"
        if mode not in valid_modes:
            return {"ok": False, "code": "INVALID",
                    "message": f"repeat_mode must be one of {valid_modes}."}, 400
        until = s.get("repeat_until")
        if mode != "none":
            if not until:
                return {"ok": False, "code": "INVALID",
                        "message": "repeat_until is required when repeat_mode != none."}, 400
            if str(until) < str(s["date"]):
                return {"ok": False, "code": "INVALID",
                        "message": "repeat_until must be >= date."}, 400
        try:
            total_occurrences += len(booking_service.occurrence_dates(
                str(s["date"]), str(until or s["date"]), mode))
        except (ValueError, TypeError):
            return {"ok": False, "code": "INVALID",
                    "message": "invalid date or repeat_until."}, 400

    if total_occurrences > 1000:
        return {"ok": False, "code": "INVALID",
                "message": "too many occurrences (max 1000); shorten the repeat range."}, 400

    # ── Avans invoice (ApiPay) ────────────────────────────────────────────────
    # Only non-repeating slots are charged, so a batch of pure repeats needs no
    # phone. Validate the number here, before anything is inserted: a phone
    # ApiPay would reject with a 422 must not cost us a rolled-back batch.
    phone = body.get("phone")
    kaspi_phone = body.get("kaspi_phone") or phone
    chargeable_slots = sum(1 for s in slots if (s.get("repeat_mode") or "none") == "none")
    invoice_hook = None
    avans_per_booking = None
    link_reason = None
    consent_channel = "site"
    state = "awaiting_payment"
    # Owner answer 3: every unpaid site/admin booking is held 15 minutes, set
    # here — a client's reserved_until is ignored. Only the admin's explicit
    # 24h hold is longer.
    reserved_until = max(1, config.PAYMENT_TTL_SECONDS // 60)
    if hold_without_payment:
        # A 24-hour administrative hold is intentionally detached from ApiPay.
        reserved_until = 24 * 60
        invoice_hook = _hold_without_payment_hook(
            body.get("source") or body.get("updated_by") or "manager")
    elif fs_dopsy:
        # Confirmed at once: never billed, never swept (get_expired_bookings).
        state = "confirmed"
        invoice_hook = _fs_dopsy_hook(body["source"])
    elif config.APIPAY_ENABLED and chargeable_slots:
        if not phone:
            return {"ok": False, "code": "INVALID",
                    "message": "phone обязателен: на него выставляется аванс."}, 400
        if not is_site:
            # Admin booking: the admin booked on the client's behalf, so the
            # offer counts as accepted — no WhatsApp consent dialog. The client
            # is told so in the "booking created" message.
            if not client_notify.normalize_recipient(phone):
                return {"ok": False, "code": "INVALID",
                        "message": "Некорректный номер телефона."}, 400
            if body.get("kaspi_phone") and not consent_flow.parse_phone(body["kaspi_phone"]):
                return {"ok": False, "code": "INVALID",
                        "message": "Некорректный номер для оплаты (Kaspi)."}, 400
            kaspi_phone = body.get("kaspi_phone") or _last_kaspi_phone(phone) or phone
            consent = {}
            consent_channel = "admin"
        try:
            apipay_client.normalize_phone(kaspi_phone)
        except ApiPayError as exc:
            return {"ok": False, "code": "INVALID", "message": str(exc)}, 400
        # And ask Kaspi whether it knows the number at all. An invoice to an
        # unknown one is accepted and only dies later as a webhook, so the
        # manager would get a 200 here and never hear that it failed — while the
        # dead invoice still counts against the daily creation quota.
        # A payment number Kaspi does not know (or a check that fails) no
        # longer refuses the booking: the client pays by the Kaspi payment link
        # and an admin confirms the payment by its receipt.
        # Exception — the ADMIN booking: it is refused instead. A booking paid
        # by link is confirmed only from a receipt the bot has to read, and
        # while it waits the slot is held (or released and rebooked by someone
        # else). The admin must fix the number (see /api/manager/kaspi/check).
        try:
            apipay_service.ensure_kaspi_client(kaspi_phone)
        except KaspiClientMissing as exc:
            if not is_site:
                logger.warning("[MANAGER_API] %s — бронь админа отклонена", exc)
                return {"ok": False, "code": "NO_KASPI", "message": str(exc)}, 422
            logger.warning("[MANAGER_API] %s — оплата по ссылке", exc)
            link_reason = "no_kaspi"
        except ApiPayError as exc:
            if not is_site:
                logger.error("[MANAGER_API] Проверка номера в Kaspi не удалась: %s — "
                             "бронь админа отклонена", exc)
                return {"ok": False, "code": "KASPI_CHECK_FAILED",
                        "message": "Не удалось проверить номер в Kaspi. "
                                   "Брони не созданы, попробуйте ещё раз."}, 502
            logger.error("[MANAGER_API] Проверка номера в Kaspi не удалась: %s — оплата по ссылке", exc)
            link_reason = "check_failed"
        if link_reason:
            invoice_hook = _site_link_hook(consent, kaspi_phone, consent_channel)
        else:
            invoice_hook = apipay_service.batch_invoice_hook(kaspi_phone, body.get("customer"),
                                                             consent=consent,
                                                             consent_channel=consent_channel)
        avans_per_booking = config.APIPAY_AVANS_PER_BOOKING

    try:
        res = booking_service.manager_create_bookings_batch(
            slots,
            customer=body.get("customer"),
            phone=phone,
            notes=body.get("notes"),
            price_total=body.get("price_total"),
            prepayment=0 if hold_without_payment else body.get("prepayment"),
            actor_id=_api_key_actor(),
            reserved_until=reserved_until,
            updated_by=body.get("source", "Неизвестен"),
            on_created=invoice_hook,
            avans_per_booking=avans_per_booking,
            discount_id=body.get("discount_id"),
            customer_id=body.get("customer_id"),
            state=state,
            force_reserved_until=hold_without_payment,
        )
    except ApiPayError as exc:
        # Only reachable before the invoice row is written (a phone ApiPay
        # rejects outright); the batch transaction was rolled back.
        logger.error("[MANAGER_API] ApiPay отклонил счёт, пакет отменён: %s", exc)
        return {"ok": False, "code": "PAYMENT_PROVIDER_ERROR",
                "message": f"Не удалось выставить аванс: {exc}. "
                           "Брони не созданы, попробуйте ещё раз."}, 502

    if res["ok"]:
        # Bookings and invoice row are committed — now ask ApiPay to push it.
        # Website: no invoice means no bookings — the whole batch is taken back
        # (repeating slots included — one request, one outcome) and the failure
        # is reported with ApiPay's own wording, so the client can retry.
        # Admin: the bookings stay and the client pays by the Kaspi link.
        queued = (res.get("data") or {}).get("invoice")
        if queued:
            try:
                res["data"]["invoice"] = apipay_service.send_invoice(queued)
            except ApiPayError as exc:
                if not is_site:
                    link = apipay_service.fallback_failed_send_to_link(queued, str(exc))
                    if link is not None:
                        logger.error("[MANAGER_API] ApiPay не выставил счёт, брони %s "
                                     "переведены на оплату по ссылке: %s",
                                     queued["booking_ids"], exc)
                        res["data"]["invoice"] = None
                        res["data"]["link"] = {**link, "payment_phone": kaspi_phone}
                        link_reason = "check_failed"
                    # else: a webhook shows the send landed after all — the
                    # invoice is live, the bookings stay as they are.
                    return _batch_success(body, res, phone, kaspi_phone, link_reason, reserved_until)
                cancelled = apipay_service.rollback_failed_send(
                    queued, str(exc),
                    booking_ids=(res.get("data") or {}).get("booking_ids") or [],
                )
                logger.error("[MANAGER_API] ApiPay не выставил счёт, брони %s "
                             "отменены: %s", cancelled, exc)
                return {
                    "ok": False,
                    "code": "PAYMENT_PROVIDER_ERROR",
                    "error": "apipay_error",
                    "error_message": str(exc),
                    "message": f"Не удалось выставить аванс: {exc}. "
                               "Брони отменены — попробуйте ещё раз.",
                    "cancelled_booking_ids": cancelled,
                }, 502

        return _batch_success(body, res, phone, kaspi_phone, link_reason, reserved_until)

    # Conflict ->  409 with the precise collision list the FE renders.
    if res.get("error") == "conflict":
        return {"ok": False, "error": "conflict",
                "conflicts": res.get("conflicts", []),
                "code": res.get("code"),
                "message": res.get("message")}, 409

    return res, 409


def _batch_success(body: dict, res: dict, phone, kaspi_phone, link_reason,
                   ttl_minutes: int) -> tuple[dict, int]:
    """Sheet write, the client's WhatsApp message and the 200 payload for a
    committed batch. The message says how to pay and that booking means
    accepting the offer (website and admin bookings have no consent dialog)."""
    for r in res.get("data", {}).get("created", []):
        if r.get("booking_id"):
            booking_row = repo.get_booking(r["booking_id"])
            _single_table_write(booking_row)
    data = res.get("data") or {}
    payment = None
    invoice = data.get("invoice")
    if invoice and invoice.get("id"):
        consent_flow.remember_kaspi_phone(phone, invoice["phone"], name=body.get("customer"))
        payment = {"method": "kaspi_invoice", "phone": invoice["phone"],
                   "amount": invoice["amount"]}
        _notify_site_booking(phone, data, "booking_created_invoice_offer",
                             amount=client_notify.fmt_amount(invoice["amount"]),
                             kaspi_phone=consent_flow.display_phone(invoice["phone"]),
                             ttl=ttl_minutes)
    elif data.get("link"):
        payment = {"method": "link", "url": config.KASPI_PAYMENT_URL,
                   "amount": data["link"]["amount"], "reason": link_reason}
        reason_text = ("На номере {} не найден Kaspi — счёт выставить нельзя."
                       if link_reason == "no_kaspi" else
                       "Не удалось выставить счёт в Kaspi на номер {}.")
        _notify_site_booking(phone, data, "payment_link_offer",
                             amount=client_notify.fmt_amount(data["link"]["amount"]),
                             link=config.KASPI_PAYMENT_URL,
                             reason=reason_text.format(consent_flow.display_phone(kaspi_phone)))
        rows = repo.get_bookings(data["link"]["booking_ids"])
        test_context.spawn_thread(consent_flow.alert_admin_link, rows, phone, kaspi_phone,
                                  link_reason, data["link"]["amount"])
    return {"ok": True,
            "created_count": data.get("created_count", 0),
            "booking_ids": data.get("booking_ids", []),
            # Present only when an avans was charged; the client
            # confirms in their Kaspi app, we get a webhook.
            "invoice": invoice,
            # How the client pays: Kaspi invoice or link.
            "payment": payment,
            "hold_without_payment": bool(data.get("hold_without_payment")),
            "fs_dopsy": bool(data.get("fs_dopsy")),
            "data": data}, 200


def _last_kaspi_phone(phone: str) -> str | None:
    """The client's Kaspi number from last time, if any. Never raises."""
    try:
        return consent_flow.last_kaspi_phone(phone)
    except Exception:  # noqa: BLE001
        logger.exception("[MANAGER_API] Не удалось прочитать kaspi_phone клиента %s", phone)
        return None


@manager_api.post("/api/manager/bookings/<int:booking_id>/request-payment")
def request_payment_for_hold(booking_id: int):
    """Send the Kaspi invoice for an admin's 24h no-payment hold.

    No WhatsApp consent dialog: the admin manages the booking, so the offer
    counts as accepted (consent channel 'admin') — the same as an admin-created
    booking. Body: `{phone?, kaspi_phone?}`. The invoice goes to `kaspi_phone`,
    else the client's last Kaspi number, else the booking's phone. No Kaspi on
    that number, or a failed check/send → the client pays by the Kaspi link.
    The client gets the informational "booking created" message (with the
    offer note); the response has the same `payment` as booking creation.
    """
    body = request.get_json(silent=True) or {}
    if not config.APIPAY_ENABLED:
        return jsonify({"ok": False, "code": "NOT_CONFIGURED",
                        "message": "ApiPay не настроен."}), 503
    booking = repo.get_booking(booking_id)
    if not booking:
        return jsonify({"ok": False, "code": "NOT_FOUND", "message": "Бронь не найдена."}), 404
    if booking.get("is_fs_dopsy"):  # before any ApiPay call: nothing to bill
        return jsonify({"ok": False, "code": "NOT_A_HOLD",
                        "message": "Бронь FS Dopsy не оплачивается."}), 409
    phone = body.get("phone") or booking.get("phone")
    contact = consent_flow.canonical_phone(phone)
    if len(contact) != 11 or not contact.startswith("7"):
        return jsonify({"ok": False, "code": "PHONE_REQUIRED",
                        "message": "Для отправки счёта нужен номер клиента."}), 400
    if body.get("kaspi_phone") and not consent_flow.parse_phone(body["kaspi_phone"]):
        return jsonify({"ok": False, "code": "INVALID",
                        "message": "Некорректный номер для оплаты (Kaspi)."}), 400
    kaspi_phone = body.get("kaspi_phone") or _last_kaspi_phone(contact) or contact
    try:
        apipay_client.normalize_phone(kaspi_phone)
    except ApiPayError as exc:
        return jsonify({"ok": False, "code": "INVALID", "message": str(exc)}), 400

    link_reason = None
    try:
        apipay_service.ensure_kaspi_client(kaspi_phone)
    except KaspiClientMissing as exc:
        logger.warning("[MANAGER_API] %s — оплата по ссылке", exc)
        link_reason = "no_kaspi"
    except ApiPayError as exc:
        logger.error("[MANAGER_API] Проверка номера в Kaspi не удалась: %s — оплата по ссылке", exc)
        link_reason = "check_failed"

    try:
        result = consent_flow.bill_hold(
            booking_id, phone=contact, kaspi_phone=kaspi_phone, link_reason=link_reason,
            customer=booking.get("customer_name"),
            source=body.get("source") or _api_key_actor() or "manager")
    except ApiPayError as exc:
        logger.error("[MANAGER_API] Счёт для удержания #%s не поставлен: %s", booking_id, exc)
        return jsonify({"ok": False, "code": "PAYMENT_PROVIDER_ERROR",
                        "message": f"Не удалось выставить аванс: {exc}"}), 502
    if not result["ok"]:
        status = 404 if result["code"] == "NOT_FOUND" else 409
        return jsonify(result), status

    data = {"booking_ids": result["booking_ids"],
            "created": [{"booking_id": bid} for bid in result["booking_ids"]],
            "invoice": result.get("invoice"), "link": result.get("link")}
    queued = data["invoice"]
    if queued:
        try:
            data["invoice"] = apipay_service.send_invoice(queued)
        except ApiPayError as exc:
            # The hold was the admin's promise: keep it, pay by link instead.
            link = apipay_service.fallback_failed_send_to_link(queued, str(exc))
            if link is not None:
                logger.error("[MANAGER_API] ApiPay не выставил счёт для удержания %s, "
                             "оплата по ссылке: %s", result["booking_ids"], exc)
                data["invoice"] = None
                data["link"] = link
                link_reason = "check_failed"
    payload, status = _batch_success({"customer": booking.get("customer_name")},
                                     {"data": data}, contact, kaspi_phone, link_reason,
                                     config.PAYMENT_TTL_SECONDS // 60)
    return jsonify(payload), status


@manager_api.post("/api/manager/bookings/<int:booking_id>/invoice")
def send_booking_invoice(booking_id: int):
    """Bill a held booking whose client already agreed to the offer.

    For the admin finishing a dialog the bot handed over (no Kaspi found on the
    client's numbers). Body: `{kaspi_phone?}` — default: the number last
    offered, else the client's own. There is no "force": a booking without
    `consent_at` is refused with 409 CONSENT_REQUIRED, and the guard in
    `apipay_service.queue_invoice` would refuse it anyway.
    """
    body = request.get_json(silent=True) or {}
    if not config.APIPAY_ENABLED:
        return jsonify({"ok": False, "code": "NOT_CONFIGURED",
                        "message": "ApiPay не настроен."}), 503
    req = consent_flow.get_billable_request_for_booking(booking_id)
    if not req:
        return jsonify({"ok": False, "code": "NOT_AWAITING_CONSENT",
                        "message": "Бронь не ожидает согласия или счёта."}), 409
    booking = repo.get_booking(booking_id)
    if not booking or not booking.get("consent_at"):
        return jsonify({"ok": False, "code": "CONSENT_REQUIRED",
                        "message": "Клиент ещё не согласился с офертой — счёт не выставляется."}), 409
    number = body.get("kaspi_phone") or req.get("kaspi_phone") or req.get("suggested_phone") or req["phone"]
    try:
        apipay_client.normalize_phone(number)
    except ApiPayError as exc:
        return jsonify({"ok": False, "code": "INVALID", "message": str(exc)}), 400
    try:
        apipay_service.ensure_kaspi_client(number)
    except KaspiClientMissing as exc:
        return jsonify({"ok": False, "code": "NO_KASPI", "error": "no_kaspi_client",
                        "message": str(exc)}), 400
    except ApiPayError as exc:
        return jsonify({"ok": False, "code": "PAYMENT_PROVIDER_ERROR",
                        "message": f"Не удалось проверить номер в Kaspi: {exc}"}), 502

    result = consent_flow.issue_invoice(req["id"], number)
    for b in result.get("bookings") or []:
        _single_table_write(b)
    if result["ok"]:
        if result.get("invoice"):
            consent_flow.notify_invoice_sent_async(req, result)
        return jsonify({"ok": True, "invoice": result.get("invoice"),
                        "booking_ids": [b["id"] for b in result.get("bookings") or []]}), 200
    status = {"PAYMENT_PROVIDER_ERROR": 502, "CONSENT_REQUIRED": 409}.get(result["code"], 409)
    return jsonify({"ok": False, "code": result["code"],
                    "message": result.get("message")}), status


@manager_api.patch("/api/manager/bookings/<int:booking_id>")
def patch_booking(booking_id: int):
    body = request.get_json(silent=True) or {}
    patch = {}
    if "source" in body:
        patch["source"] = body["source"]
    if "customer" in body:
        patch["customer_name"] = body["customer"]
    if "customer_name" in body:
        patch["customer_name"] = body["customer_name"]
    if "phone" in body:
        patch["phone"] = body["phone"]
    if "notes" in body:
        patch["notes"] = body["notes"]
    if "price_total" in body:
        patch["price_total"] = body["price_total"]
    if "status" in body:
        patch["state"] = body["status"]
    if "paid_kaspi_qr" in body:
        patch["paid_kaspi_qr"] = body["paid_kaspi_qr"]
    if "paid_cash" in body:
        patch["paid_cash"] = body["paid_cash"]
    if "paid_avans" in body:
        patch["paid_avans"] = body["paid_avans"]
    if "time_start" in body:
        patch["time_start"] = body["time_start"]
    if "time_end" in body:
        patch["time_end"] = body["time_end"]
    if "date" in body:
        patch["date"] = body["date"]
    if "end_date" in body:
        patch["end_date"] = body["end_date"]
    if "field_id" in body:
        patch["field"] = body["field_id"]
    if "updated_by" in body:
        patch["updated_by"] = body["updated_by"]
    if "discount_id" in body:
        patch["discount_id"] = body["discount_id"]
    if "customer_id" in body:
        patch["customer_id"] = body["customer_id"]

    # A 24h hold is edited like any other booking (status, payments, slot):
    # a client may pay cash after the match without any invoice.
    before = repo.get_booking(booking_id)
    res = booking_service.manager_update_booking(booking_id, actor_id=_api_key_actor(), **patch)

    if res["ok"]:
        booking_row = repo.get_booking(booking_id)
        if booking_row:
            _notify_if_rescheduled(before, booking_row)
            # The client is not in the room for a manager edit, so a status
            # change has to reach them — otherwise "confirmed" and "cancelled"
            # are known to everyone but the person they concern. Only a real
            # transition sends: re-saving the status a booking already had is a
            # manager's bookkeeping, not news. Off-thread, so the manager UI
            # never waits on WhatsApp.
            notification = _STATE_NOTIFICATIONS.get(patch.get("state"))
            if notification and patch["state"] != (res.get("data") or {}).get("old_state"):
                client_notify.notify_booking(booking_row, notification)
            if patch.get("state") == "confirmed" \
                    and (res.get("data") or {}).get("old_state") != "confirmed":
                # Paid some other way (cash, QR…): retire an invoice still open
                # in the client's Kaspi app, or they could pay twice. Never raises.
                apipay_service.cancel_invoices_for_bookings(
                    [booking_id], reason="confirmed_by_admin")

            upsert_booking_row(booking_row)
            # Sheet is a best-effort view; never fail the committed DB mutation on it.
            try:
                if booking_row.get("state") in _TERMINAL_BOOKING_STATES:
                    # Booking left the board. Rebuild the week sheet so this row —
                    # and any transitive partner the DB trigger moved to the same
                    # state — disappear, rather than repainting it as an active slot
                    # (which would also leave a stale merge behind).
                    refresh_week_sheet()
                else:
                    _single_table_write(booking_row)
            except Exception as exc:
                logger.error("[MANAGER_API] sheet sync failed for booking %s: %s", booking_id, exc)

    return jsonify(res), (200 if res["ok"] else
                          {"FS_DOPSY_LOCKED": 400, "BOOKING_CLOSED": 409}.get(res.get("code"), 404))


# HTTP status of the close / reopen / avans-received error codes.
_MONEY_STATUS = {"INVALID": 400, "AMOUNT_REQUIRED": 400, "NOT_FOUND": 404}


def _money_reply(booking_id: int, res: dict, notify_confirmed: bool = False):
    """Shared tail of close / reopen / avans-received: the re-read row."""
    if not res["ok"]:
        return jsonify(res), _MONEY_STATUS.get(res["code"], 409)
    data = res.get("data") or {}
    if data.get("old_state") != data.get("state") and data.get("state") == "confirmed":
        # Settled by a person: retire an invoice still open in Kaspi.
        apipay_service.cancel_invoices_for_bookings([booking_id], reason="confirmed_by_admin")
    row = repo.get_booking(booking_id)
    if notify_confirmed and data.get("changed") and data.get("old_state") != data.get("state"):
        client_notify.notify_booking(row, "manager_confirmed")
    try:
        upsert_booking_row(row)
        _single_table_write(row)
    except Exception as exc:  # the sheet is a best-effort view
        logger.error("[MANAGER_API] sheet sync failed for booking %s: %s", booking_id, exc)
    row = _combine_bookings_payments([row], booking_service.get_payments())[0]
    return jsonify({"ok": True, "code": res["code"], "data": _serialize(row)}), 200


@manager_api.post("/api/manager/bookings/<int:booking_id>/close")
def close_booking(booking_id: int):
    """Owner answer 2: after the game the manager records what was collected
    and closes the booking. Body: `{paid_cash, paid_kaspi_qr, comment?,
    avans_received?, source?}` — the amounts are ABSOLUTE bucket totals."""
    body = request.get_json(silent=True) or {}
    comment = body.get("comment")
    if (comment is not None and not isinstance(comment, str)) or len(comment or "") > 500 \
            or not isinstance(body.get("avans_received", False), bool):
        return jsonify({"ok": False, "code": "INVALID",
                        "message": "comment — строка до 500 символов, avans_received — boolean."}), 400
    res = booking_service.close_booking(
        booking_id, body.get("paid_cash"), body.get("paid_kaspi_qr"), comment=comment or None,
        avans_received=body.get("avans_received", False),
        source=body.get("source") or _api_key_actor())
    return _money_reply(booking_id, res)


@manager_api.post("/api/manager/bookings/<int:booking_id>/reopen")
def reopen_booking(booking_id: int):
    """Admin undo of a close. Body: `{reason?, source?}`. Money is untouched."""
    body = request.get_json(silent=True) or {}
    reason = body.get("reason")
    if reason is not None and not isinstance(reason, str):
        return jsonify({"ok": False, "code": "INVALID", "message": "reason — строка."}), 400
    res = booking_service.reopen_booking(booking_id, reason=reason or None,
                                         source=body.get("source") or _api_key_actor())
    return _money_reply(booking_id, res)


@manager_api.post("/api/manager/bookings/<int:booking_id>/avans-received")
def avans_received(booking_id: int):
    """«Аванс алдым»: the expected avans arrived outside ApiPay.
    Body: `{received: bool = true, amount?: number > 0, source?}`."""
    body = request.get_json(silent=True) or {}
    received = body.get("received", True)
    if not isinstance(received, bool):
        return jsonify({"ok": False, "code": "INVALID", "message": "received — boolean."}), 400
    res = booking_service.mark_avans_received(
        booking_id, amount=body.get("amount"), received=received,
        source=body.get("source") or _api_key_actor())
    return _money_reply(booking_id, res, notify_confirmed=True)


@manager_api.get("/api/manager/bookings/<int:booking_id>/refunds")
def get_booking_refunds(booking_id: int):
    """Refund history, what can be refunded through Kaspi (ApiPay) right now,
    and the 48-hour window flag. Unfinished refunds of this booking are
    reconciled with ApiPay first, so reopening the modal shows the real state."""
    try:
        booking_refunds.sweep(booking_id=booking_id)
    except Exception:  # reconciliation is best-effort; the summary still answers
        logger.exception("[MANAGER_API] refund sync failed for booking %s", booking_id)
    res = booking_refunds.get_summary(booking_id)
    if not res["ok"]:
        return jsonify(res), 404
    return jsonify({"ok": True, "data": _refund_json(res["data"])}), 200


@manager_api.post("/api/manager/bookings/<int:booking_id>/refunds")
def create_booking_refund(booking_id: int):
    """Refund through ApiPay. Body: `{amount, comment?, request_key?, source?}`.

    `request_key` (one per button press) makes the call idempotent: resending it
    returns the same refund. The answer is the refund's state — `processing`
    means accepted, the money moves when ApiPay confirms.
    """
    body = request.get_json(silent=True) or {}
    if "amount" not in body:
        return jsonify({"ok": False, "code": "INVALID_AMOUNT",
                        "message": "Укажите сумму возврата."}), 400
    res = booking_refunds.request_refund(
        booking_id, body.get("amount"), comment=body.get("comment"),
        request_key=body.get("request_key"),
        actor=body.get("source") or _api_key_actor(),
    )
    if res.get("data") is not None:
        res["data"] = _refund_json(res["data"])
    if res["ok"]:
        return jsonify(res), 200
    status = {"NOT_FOUND": 404, "INVALID_AMOUNT": 400, "INVALID": 400,
              "NOT_CONFIGURED": 503}.get(res["code"], 409)
    return jsonify(res), status


def _refund_json(data: dict) -> dict:
    out = _serialize(data)
    out["refunds"] = [_refund_row_json(r) for r in data.get("refunds") or []]
    if data.get("refund"):
        out["refund"] = _refund_row_json(data["refund"])
    # _serialize maps None → "", but "unknown" must stay distinguishable from False.
    out["within_window"] = data.get("within_window")
    out["blocked_reason"] = data.get("blocked_reason")
    out["invoice_id"] = data.get("invoice_id")
    return out


def _refund_row_json(row: dict) -> dict:
    out = _serialize(row)
    out["within_window"] = row.get("within_window")
    return out


# States in which a reschedule is news to the client.
_LIVE_BOOKING_STATES = {"awaiting_consent", "awaiting_payment", "confirmed"}


def _notify_if_rescheduled(before: dict | None, after: dict) -> None:
    """A manager moved the booking (date, time or field): tell the client what
    it was and what it is now — as the `booking_edited` template outside the
    24h window. Notes, prices and payments are bookkeeping and say nothing."""
    if not before or after.get("state") not in _LIVE_BOOKING_STATES:
        return
    keys = ("date", "time_start", "time_end", "field")
    if all(str(before.get(k)) == str(after.get(k)) for k in keys):
        return
    client_notify.send_async(after.get("phone"), "booking_edited",
                             old=client_notify.fmt_slot(before),
                             new=client_notify.fmt_slot(after))


@manager_api.delete("/api/manager/bookings/<int:booking_id>")
def delete_booking(booking_id: int):
    # NB: the parameter name must match the <int:booking_id> route variable —
    # Flask passes it by keyword.
    current = repo.get_booking(booking_id)
    if current and current.get("closed_at"):
        return jsonify({"ok": False, "code": "BOOKING_CLOSED",
                        "message": "Бронь закрыта — сначала её должен открыть администратор."}), 409
    res = postgres.cancel_booking_trial(bot_name="dopsy_bot",
        object_id=booking_id, actor_type="manager", actor_id=_api_key_actor(), reason="manager_cancel"
    )
    if res["ok"]:
        booking_row = repo.get_booking(booking_id)
        if booking_row:
            # Only when THIS call did the cancelling — a repeated DELETE also
            # answers ok, and must not send the client a second cancellation.
            if (res.get("data") or {}).get("cancelled"):
                client_notify.notify_booking(booking_row, "manager_cancelled")
            upsert_booking_row(booking_row)
            _single_table_erase(booking_row)

    return jsonify(res), (200 if res["ok"] else 404)

@manager_api.delete("/api/manager/bookings/all/<int:booking_id>")
def delete_repetitive_booking(booking_id: int):
    res = booking_service.cancel_all_bookings(
        booking_id, actor_type="manager", actor_id=_api_key_actor(), reason="manager_cancel"
    )
    if res["ok"]:
        # Every occurrence that came down, listed in one message — a client with
        # a weekly slot should not get eight separate cancellations.
        cancelled_ids = (res.get("data") or {}).get("cancelled_ids") or []
        rows = repo.get_bookings(cancelled_ids)
        if rows:
            client_notify.notify_bookings(rows, "manager_series_cancelled")

        booking_row = repo.get_booking(booking_id)
        if booking_row:
            upsert_booking_row(booking_row)

    refresh_week_sheet()
    return jsonify(res), (200 if res["ok"] else 404)

@manager_api.post("/api/manager/bookings/daily_refresh")
def daily_refresh():
    refresh_week_sheet()
    return jsonify({"ok": True}), 200

# --------------GROUPS

@manager_api.post("/api/manager/academy_groups/refresh_all")
def refresh_academy_groups():
    refresh_all_groups()
    return jsonify({"ok": True}), 200


def _normalize_academy_group_schedules(body: dict) -> tuple[list[dict] | None, tuple | None]:
    schedules = body.get("training_days")
    if schedules is None:
        schedules = body.get("schedules")
    if schedules is None:
        schedules = [{
            "training_day": body.get("training_day"),
            "training_day_value": body.get("training_day_value"),
            "time_start": body.get("time_start"),
            "time_end": body.get("time_end"),
            "start_time": body.get("start_time"),
            "end_time": body.get("end_time"),
            "field": body.get("field"),
        }]

    if not isinstance(schedules, list) or not schedules:
        return None, (jsonify({"ok": False, "code": "INVALID",
                               "message": "at least one training day is required."}), 400)

    normalized_schedules = []
    seen = set()
    for schedule in schedules:
        if not isinstance(schedule, dict):
            return None, (jsonify({"ok": False, "code": "INVALID",
                                   "message": "each training day must be an object."}), 400)
        try:
            training_day = int(schedule.get("training_day_value", schedule.get("training_day")))
            time_start = str(schedule.get("start_time", schedule.get("time_start")))[:5]
            time_end = str(schedule.get("end_time", schedule.get("time_end")))[:5]
            field = schedule.get("field")
            field = int(field) if field not in (None, "") else None
            if training_day < 0 or training_day > 6:
                raise ValueError("weekday")
            if field is not None and (field < 1 or field > 3):
                raise ValueError("field")
            if datetime.strptime(time_start, "%H:%M") >= datetime.strptime(time_end, "%H:%M"):
                raise ValueError("time")
        except (TypeError, ValueError):
            return None, (jsonify({"ok": False, "code": "INVALID",
                                   "message": "invalid training day/time."}), 400)
        key = (training_day, time_start, time_end)
        if key in seen:
            return None, (jsonify({"ok": False, "code": "INVALID",
                                   "message": "duplicate training day/time."}), 400)
        seen.add(key)
        normalized_schedules.append({
            "training_day": training_day,
            "time_start": time_start,
            "time_end": time_end,
            "field": field,
        })

    return normalized_schedules, None


@manager_api.post("/api/manager/academy_groups")
def create_academy_group_with_time():
    # make current capacity 0 by default
    # this function should receive the payload --> create a grouping and schedule row. Schedule should reveive
    # this group's id as a Foreign Key

    body = request.get_json(silent=True) or {}
    normalized_schedules, error = _normalize_academy_group_schedules(body)
    if error:
        return error

    required = ("group_type", "group_name", "max_cap")

    if not all(body.get(k) for k in required):
        return jsonify({"ok": False, "code": "INVALID",
                        "message": "group_type, group_name, max_cap and at least one schedule are required."}), 400

    group_id = create_or_update_group(
        group_name = body['group_name'],
        group_type = body['group_type'],
        max_cap = body['max_cap'],
        is_active = body.get('is_active', True),
        level=body.get("level"),
        levels=body.get("levels"),
        age_min=body.get("age_min"),
        age_max=body.get("age_max"),
        shift=body.get("shift"),
        trainer=body.get("trainer"),
    )

    if not group_id:
        return jsonify({
            "ok" : False,
            'code': 'CREATE_FAILED',
            'message': "Could not create group."
        }), 409

    created_schedules = []
    try:
        for schedule in normalized_schedules:
            schedule_id = setting_training_time(
                group_id,
                schedule["training_day"],
                schedule["time_start"],
                schedule["time_end"],
                schedule["field"],
            )
            created_schedules.append({"schedule_id": schedule_id, **schedule})
    except ValueError as exc:
        return jsonify({"ok": False, "code": "INVALID", "message": str(exc)}), 400

    refresh_all_groups()

    return jsonify({
        'ok' : True,
        'data' : {
            'group_id' : group_id,
        }
    }), 201


@manager_api.patch("/api/manager/academy_groups/<int:group_id>")
def edit_academy_group(group_id: int):
    body = request.get_json(silent=True) or {}

    max_cap = body.get("max_cap")
    group_name = body.get("group_name")
    level = body.get("level")
    levels = body.get("levels")
    training_day = body.get("training_day")
    previous_training_day = body.get("previous_training_day")
    time_start = body.get("time_start")
    time_end = body.get("time_end")
    field = body.get("field")
    age_min = body.get("age_min")
    age_max = body.get("age_max")
    shift = body.get("shift")
    trainer = body.get("trainer")
    is_active = body.get("is_active")
    replace_schedules = "training_days" in body or "schedules" in body

    if max_cap is not None:
        max_cap = int(max_cap)
    if age_min is not None:
        age_min = int(age_min)
    if age_max is not None:
        age_max = int(age_max)
    if is_active is not None and not isinstance(is_active, bool):
        return jsonify({
            "ok": False,
            "code": "INVALID",
            "message": "is_active must be a boolean."
        }), 400
    if field not in (None, ""):
        try:
            field = int(field)
            if field < 1 or field > 3:
                raise ValueError("field")
        except (TypeError, ValueError):
            return jsonify({
                "ok": False,
                "code": "INVALID",
                "message": "field must be between 1 and 3."
            }), 400

    group_res = None
    schedule_res = None

    if (
        group_name is not None or max_cap is not None or level is not None or levels is not None
        or age_min is not None or age_max is not None or shift is not None
        or trainer is not None or is_active is not None
    ):
        group_res = on_manual_group_edit(
            group_id=group_id,
            group_name=group_name,
            max_cap=max_cap,
            level=level,
            levels=levels,
            age_min=age_min,
            age_max=age_max,
            shift=shift,
            trainer=trainer,
            is_active=is_active,
        )
        if not group_res["ok"]:
            return jsonify(group_res), 400 if group_res.get("code") == "INVALID_LEVEL" else 404

    if replace_schedules:
        schedules, error = _normalize_academy_group_schedules(body)
        if error:
            return error
        rows = academy_repo.replace_group_schedules(group_id, schedules)
        if rows is None:
            return jsonify({"ok": False, "code": "NOT_FOUND", "message": "Group not found"}), 404
        schedule_res = {"ok": True, "schedules": rows}
    elif time_start is not None or time_end is not None or previous_training_day is not None or field is not None:
        if training_day is None and previous_training_day is None:
            return jsonify({
                "ok": False,
                "code": "INVALID",
                "message": "training_day is required when editing schedule fields."
            }), 400

        lookup_training_day = previous_training_day if previous_training_day is not None else training_day
        new_training_day = training_day if previous_training_day is not None else None
        schedule_res = on_manual_group_schedule_edit(
            group_id=group_id,
            training_day=int(lookup_training_day),
            new_training_day=int(new_training_day) if new_training_day is not None else None,
            time_start=time_start,
            time_end=time_end,
            field=field if field != "" else None,
            field_provided=field is not None,
        )
        if not schedule_res["ok"]:
            if schedule_res["code"] in {"AMBIGUOUS_SCHEDULE", "SCHEDULE_CONFLICT"}:
                status = 409
            elif schedule_res["code"] in {"INVALID_TIME", "INVALID_WEEKDAY"}:
                status = 400
            else:
                status = 404
            return jsonify(schedule_res), status

    if group_res is None and schedule_res is None:
        return jsonify({
            "ok": False,
            "code": "NO_FIELDS",
            "message": "No fields to update"
        }), 400

    refresh_all_groups()
    return jsonify({"ok": True, "data": {"group_id": group_id}}), 200


@manager_api.post("/api/manager/academy_groups/<int:group_id>")
def delete_academy_group(group_id: int):
    res = deactivate_group_repo(group_id)
    if res["ok"]:
        refresh_all_groups()

    if not res["ok"]:
        return jsonify(res), 404
    return jsonify({"ok": True}), 200


@manager_api.delete("/api/manager/academy_groups/<int:group_id>")
def delete_academy_group_delete(group_id: int):
    return delete_academy_group(group_id)


@manager_api.post("/api/manager/academy_groups/<int:group_id>/students")
def assign_academy_student_to_group(group_id: int):
    body = request.get_json(silent=True) or {}
    if body.get("student_id") is None:
        return jsonify({"ok": False, "code": "INVALID", "message": "student_id is required."}), 400
    try:
        student_id = int(body["student_id"])
    except (TypeError, ValueError):
        return jsonify({"ok": False, "code": "INVALID", "message": "student_id must be an integer."}), 400

    try:
        student = academy_repo.assign_user_to_group(student_id, group_id)
    except ValueError as exc:
        if str(exc) == "GROUP_NOT_FOUND":
            return jsonify({"ok": False, "code": "NOT_FOUND", "message": "Group not found."}), 404
        raise
    if not student:
        return jsonify({"ok": False, "code": "NOT_FOUND", "message": "Student or group not found."}), 404
    refresh_all_trials()
    return jsonify({"ok": True}), 200

# ------------TRIALS

@manager_api.get("/api/manager/academy_trials/refresh_all_trials")
def refresh_academy_trials():
    refresh_all_trials()
    return jsonify({"ok": True}), 200


# ------------BOT PAUSE (per-contact on/off switch)

@manager_api.get("/api/manager/bot_status/<string:phone>")
def bot_status(phone: str):
    status = get_statuses([phone])[phone]
    return jsonify({"phone": phone, **status}), 200


@manager_api.post("/api/manager/bot_status/batch")
def bot_status_batch():
    body = request.get_json(silent=True) or {}
    phones = body.get("phones")
    if not isinstance(phones, list):
        return jsonify({"ok": False, "code": "INVALID",
                        "message": "phones must be a list."}), 400
    return jsonify({"statuses": get_statuses(phones)}), 200


@manager_api.post("/api/manager/bot_status/<string:phone>/pause")
def bot_pause(phone: str):
    set_bot_paused(phone, True, reason="manual", paused_by=_api_key_actor())
    return jsonify({"phone": phone, "paused": True}), 200


@manager_api.post("/api/manager/bot_status/<string:phone>/resume")
def bot_resume(phone: str):
    set_bot_paused(phone, False, reason="manual", paused_by=_api_key_actor())
    return jsonify({"phone": phone, "paused": False}), 200


# ------------CONTACTS (unified customer list — WhatsApp texters + bookers)

def _integrity_error(exc: Exception):
    detail = getattr(getattr(exc, "diag", None), "constraint_name", None)
    return jsonify({
        "ok": False,
        "code": "CONFLICT",
        "message": "Запись конфликтует с существующими данными.",
        "constraint": detail,
    }), 409


@manager_api.get("/api/manager/customers")
def list_registered_customers():
    phone = request.args.get("phone")
    if phone is not None:
        row = customer_discount_repo.get_customer_by_phone(phone)
        return jsonify({"ok": True, "data": _serialize(row) if row else None}), 200
    rows = customer_discount_repo.list_customers(request.args.get("search"))
    # The «FS Dopsy» system customer is not a client (ТЗ item 2).
    rows = [r for r in rows if not config.is_fs_dopsy_phone(r.get("phone"))]
    return jsonify({"ok": True, "data": [_serialize(row) for row in rows]}), 200


@manager_api.get("/api/manager/customers/<int:customer_id>")
def get_registered_customer(customer_id: int):
    row = customer_discount_repo.get_customer(customer_id)
    if not row:
        return jsonify({"ok": False, "code": "NOT_FOUND", "message": "Клиент не найден."}), 404
    return jsonify({"ok": True, "data": _serialize(row)}), 200


@manager_api.post("/api/manager/customers")
def create_registered_customer():
    body = request.get_json(silent=True) or {}
    if not normalize_phone(body.get("phone")):
        return jsonify({"ok": False, "code": "INVALID", "message": "phone обязателен."}), 400
    try:
        row = customer_discount_repo.create_customer(
            body.get("name"), body["phone"], body.get("is_regular_customer", False),
            source=body.get("source") or _api_key_actor(),
        )
    except psycopg2.IntegrityError as exc:
        return _integrity_error(exc)
    return jsonify({"ok": True, "data": _serialize(row)}), 201


@manager_api.patch("/api/manager/customers/<int:customer_id>")
def patch_registered_customer(customer_id: int):
    body = request.get_json(silent=True) or {}
    fields = {key: body[key] for key in ("name", "phone", "is_regular_customer") if key in body}
    try:
        row = customer_discount_repo.update_customer(
            customer_id, **fields, source=body.get("source") or _api_key_actor()
        )
    except ValueError as exc:
        return jsonify({"ok": False, "code": "INVALID", "message": str(exc)}), 400
    except psycopg2.IntegrityError as exc:
        return _integrity_error(exc)
    if not row:
        return jsonify({"ok": False, "code": "NOT_FOUND", "message": "Клиент не найден."}), 404
    return jsonify({"ok": True, "data": _serialize(row)}), 200


@manager_api.delete("/api/manager/customers/<int:customer_id>")
def delete_registered_customer(customer_id: int):
    try:
        deleted = customer_discount_repo.delete_customer(customer_id, source=_api_key_actor())
    except psycopg2.IntegrityError:
        return jsonify({"ok": False, "code": "CUSTOMER_IN_USE",
                        "message": "Нельзя удалить клиента с бронями или скидками."}), 409
    if not deleted:
        return jsonify({"ok": False, "code": "NOT_FOUND", "message": "Клиент не найден."}), 404
    return jsonify({"ok": True, "data": {"customer_id": customer_id}}), 200


def _discount_status(value):
    # The frontend wording uses Canceled; the persisted workflow calls it rejected.
    return "rejected" if value == "canceled" else value


@manager_api.get("/api/manager/discounts")
def list_discounts():
    status = _discount_status(request.args.get("status"))
    if status is not None and status not in customer_discount_repo.DISCOUNT_STATUSES:
        return jsonify({"ok": False, "code": "INVALID_STATUS", "message": "Недопустимый статус."}), 400
    customer_id = request.args.get("customer_id", type=int)
    rows = customer_discount_repo.list_discounts(
        customer_id=customer_id,
        phone=request.args.get("phone"),
        status=status,
        available_only=request.args.get("available_only", "").lower() in ("1", "true", "yes"),
    )
    return jsonify({"ok": True, "data": [_serialize(row) for row in rows]}), 200


@manager_api.get("/api/manager/discounts/<int:discount_id>")
def get_discount(discount_id: int):
    row = customer_discount_repo.get_discount(discount_id)
    if not row:
        return jsonify({"ok": False, "code": "NOT_FOUND", "message": "Скидка не найдена."}), 404
    return jsonify({"ok": True, "data": _serialize(row)}), 200


@manager_api.post("/api/manager/discounts")
def create_discount():
    body = request.get_json(silent=True) or {}
    if body.get("customer_id") is None or body.get("discount_amount") is None:
        return jsonify({"ok": False, "code": "INVALID",
                        "message": "customer_id и discount_amount обязательны."}), 400
    try:
        row = customer_discount_repo.create_discount(
            int(body["customer_id"]), body["discount_amount"],
            condition=body.get("condition"),
            status=_discount_status(body.get("status") or "pending"),
            usage_limit=body.get("usage_limit", 5),
            source=body.get("source") or _api_key_actor(),
        )
    except (ValueError, TypeError, InvalidOperation) as exc:
        return jsonify({"ok": False, "code": "INVALID", "message": str(exc)}), 400
    except psycopg2.IntegrityError as exc:
        return _integrity_error(exc)
    return jsonify({"ok": True, "data": _serialize(row)}), 201


@manager_api.patch("/api/manager/discounts/<int:discount_id>")
def patch_discount(discount_id: int):
    body = request.get_json(silent=True) or {}
    fields = {key: body[key] for key in
              ("discount_amount", "condition", "status", "is_active", "usage_limit")
              if key in body}
    if "status" in fields:
        fields["status"] = _discount_status(fields["status"])
    try:
        row = customer_discount_repo.update_discount(
            discount_id, **fields, source=body.get("source") or _api_key_actor()
        )
    except (ValueError, TypeError, InvalidOperation) as exc:
        return jsonify({"ok": False, "code": "INVALID", "message": str(exc)}), 400
    except psycopg2.IntegrityError as exc:
        return _integrity_error(exc)
    if not row:
        return jsonify({"ok": False, "code": "NOT_FOUND", "message": "Скидка не найдена."}), 404
    return jsonify({"ok": True, "data": _serialize(row)}), 200


@manager_api.delete("/api/manager/discounts/<int:discount_id>")
def delete_discount(discount_id: int):
    try:
        deleted = customer_discount_repo.delete_discount(discount_id, source=_api_key_actor())
    except psycopg2.IntegrityError:
        deleted = False
    if not deleted:
        return jsonify({"ok": False, "code": "DISCOUNT_IN_USE",
                        "message": "Скидка не найдена или уже использовалась."}), 409
    return jsonify({"ok": True, "data": {"discount_id": discount_id}}), 200

_CONTACT_FILTERS = ("all", "texted", "booking", "paused")


def _contact_matches_search(contact: dict, search: str) -> bool:
    """Name substring (case-insensitive) or phone-digits substring."""
    if search.casefold() in (contact.get("name") or "").casefold():
        return True
    digits = "".join(ch for ch in search if ch.isdigit())
    if not digits:
        return False
    phone = contact.get("phone") or ""
    if digits in phone:
        return True
    # Managers often type the local form 8 7xx…, while phones are stored as 7 7xx….
    return len(digits) > 1 and digits[0] == "8" and ("7" + digits[1:]) in phone


@manager_api.get("/api/manager/contacts")
def list_contacts():
    """Every customer the bot knows, deduped by normalized phone.

    Merges two sources so the manager UI can see WhatsApp texters who have not
    booked yet (the primary case) alongside booking customers:
      - conversations (SQLite): anyone who has messaged the bot
      - bookings (Postgres): anyone with a booking on record
    Each contact carries its live pause status so the UI can render the toggle
    without a second round trip.

    Pagination: ?page=<1-based> &page_size=<n> (default config.PAGE_SIZE, max 100).
    For compatibility, requests without either pagination parameter still return
    the legacy bare list.

    Filtering (applied to the whole list, before pagination, so `total` counts matches):
      ?search=<text>  case-insensitive name substring, or phone digits substring
                      (a local '8…' prefix also matches the stored '7…' form)
      ?filter=all|texted|booking|paused
    """
    bot_cfg, error = _contact_bot_type_arg()
    if error:
        return error

    contact_filter = (request.args.get("filter") or "all").strip()
    if contact_filter not in _CONTACT_FILTERS:
        return jsonify({"ok": False, "code": "INVALID_FILTER",
                        "message": f"filter must be one of: {', '.join(_CONTACT_FILTERS)}"}), 400
    search = (request.args.get("search") or "").strip()

    wants_pagination = "page" in request.args or "page_size" in request.args
    page, page_size, offset = _page_args()
    contacts: dict[str, dict] = {}

    def _touch(phone: str) -> dict | None:
        key = normalize_phone(phone)
        if not key or config.is_fs_dopsy_phone(key):  # system customer, not a contact
            return None
        entry = contacts.get(key)
        if entry is None:
            entry = {
                "phone": key,
                "name": "",
                "texted": False,
                "has_booking": False,
                "last_activity": None,
                # Internal source markers.  The public registration flags are
                # derived only after the SQLite/Postgres merge is complete.
                "_exists_in_sqlite": False,
                "_exists_in_postgres": False,
                "_postgres_is_regular_customer": False,
            }
            contacts[key] = entry
        return entry

    def _as_dt(ts) -> datetime | None:
        #Force a timestamp to a tz-aware datetime in BOOKING_TIMEZONE.
        # Because sqlite time format does not include timezone
        try:
            if isinstance(ts, str):
                ts = datetime.fromisoformat(ts)
        except (TypeError, ValueError):
            return None
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=_LOCAL_TZ)
        return ts.astimezone(_LOCAL_TZ)

    def _bump_activity(entry: dict, ts) -> None:
        if not ts:
            return
        dt = _as_dt(ts)
        if dt is None:
            return
        cur = _as_dt(entry["last_activity"]) if entry["last_activity"] else None
        if cur is None or dt > cur:
            entry["last_activity"] = dt.isoformat()

    # WhatsApp texters — sender phone is the part after the last ':' in chat_id.
    phone_number_id = bot_cfg["phone_number_id"] if bot_cfg else None
    conversation_rows = (
        _list_conversation_contacts(phone_number_id)
        if phone_number_id
        else _list_conversation_contacts()
    )
    for row in conversation_rows:
        sender = str(row.get("chat_id", "")).rsplit(":", 1)[-1]
        entry = _touch(sender)
        if entry is None:
            continue
        entry["texted"] = True
        entry["_exists_in_sqlite"] = True
        _bump_activity(entry, row.get("updated_at"))

    # Customers persisted by the selected bot's domain tables.
    group_type = bot_cfg["group_type"] if bot_cfg else None
    db_rows = (
        academy_repo.get_academy_customers(group_type)
        if group_type
        else repo.get_booking_customers()
    )
    for row in db_rows:
        entry = _touch(row.get("phone"))
        if entry is None:
            continue
        entry["has_booking"] = bool(row.get("has_booking", True))
        if row.get("customer_id") is not None:
            entry["_exists_in_postgres"] = True
            entry["_postgres_is_regular_customer"] = bool(
                row.get("is_regular_customer", False)
            )
        if not entry["name"] and row.get("customer_name"):
            entry["name"] = row["customer_name"]
        _bump_activity(entry, row.get("last_at"))

    result = list(contacts.values())
    for entry in result:
        # Registration means that the normalized phone has a row in the
        # PostgreSQL customers table. SQLite-only contacts are not registered.
        # The SQLite marker remains independent so all four merge cases are
        # represented correctly, including Postgres-only customers.
        is_registered = bool(entry.pop("_exists_in_postgres"))
        entry.pop("_exists_in_sqlite")
        postgres_regular = bool(entry.pop("_postgres_is_regular_customer"))
        entry["is_registered"] = is_registered
        entry["is_regular_customer"] = postgres_regular if is_registered else False
    result.sort(key=lambda c: (c["last_activity"] or ""), reverse=True)

    if contact_filter == "texted":
        result = [c for c in result if c["texted"]]
    elif contact_filter == "booking":
        result = [c for c in result if c["has_booking"]]
    if search:
        result = [c for c in result if _contact_matches_search(c, search)]

    def _attach_statuses(rows: list[dict]) -> None:
        statuses = get_statuses([entry["phone"] for entry in rows])
        for entry in rows:
            status = statuses.get(entry["phone"], {"paused": False, "paused_reason": None})
            entry["paused"] = status["paused"]
            entry["paused_reason"] = status["paused_reason"]

    if contact_filter == "paused":
        # Pause state lives in a separate table, so it has to be known for every
        # candidate before we can filter and count — one batched query.
        _attach_statuses(result)
        result = [c for c in result if c["paused"]]

    total = len(result)
    if wants_pagination:
        result = result[offset:offset + page_size]

    if contact_filter != "paused":
        _attach_statuses(result)

    if wants_pagination:
        return _paginated(result, total, page, page_size)
    return result


# ------------GLOBAL BOT SWITCH

@manager_api.get("/api/manager/is_messaging_enabled")
def is_messaging_enabled():
    bot_cfg, error = _bot_type_config(request.args.get("bot_type"))
    if error:
        return error
    return jsonify({
        "is_enabled": postgres.is_ycloud_enabled(bot_cfg["ycloud_bot_name"]),
        "bot_type": request.args.get("bot_type") or "arena",
    }), 200


@manager_api.post("/api/manager/change_messaging_enabled")
def change_enabledness():
    body = request.get_json(silent=True) or {}
    bot_type = body.get("bot_type") or request.args.get("bot_type")
    bot_cfg, error = _bot_type_config(bot_type)
    if error:
        return error
    enabled = body.get("enabled")
    if enabled is not None and not isinstance(enabled, bool):
        return jsonify({"ok": False, "code": "INVALID",
                        "message": "enabled must be a boolean."}), 400

    new_state = postgres.set_ycloud_enabled(
        enabled,
        actor=_api_key_actor(),
        bot_name=bot_cfg["ycloud_bot_name"],
    )
    logger.info("[BOT SWITCH] %s messaging %s by %s",
                bot_type or "arena", "enabled" if new_state else "disabled", _api_key_actor())
    return jsonify({"is_enabled": new_state, "bot_type": bot_type or "arena"}), 200
