import json as _json
import os
from dotenv import load_dotenv
from chat.system_prompts import sp_1, sp_3, sp_2

load_dotenv()

# OpenAI
OPENAI_API_KEY: str = os.environ["OPENAI_API_KEY"]
MODEL_NAME: str = "gpt-5.5"
EXTRACTOR_MODEL: str = "gpt-5.5"
INTENT_MODEL: str = "gpt-5.5"
EMBEDDING_MODEL: str = "text-embedding-3-small"
TRANSCRIBE_MODEL: str = "gpt-4o-transcribe"
# Larger voice notes are not sent for transcription (cost / upload limit).
VOICE_MAX_BYTES: int = int(os.getenv("VOICE_MAX_BYTES", "3000000"))

# A network blip on the embeddings call used to hang RAG retrieval
# indefinitely (no timeout), silently blocking the whole reply pipeline.
# Bound each attempt so a blip fails fast instead of hanging forever.
RAG_EMBEDDING_TIMEOUT_SECONDS: float = float(
    os.getenv("RAG_EMBEDDING_TIMEOUT_SECONDS", "10")
)

# WhatsApp Cloud API
WHATSAPP_TOKEN: str = os.environ["WHATSAPP_TOKEN"]
WHATSAPP_SECOND_TOKEN: str = os.environ["WHATSAPP_SECOND_TOKEN"]

WHATSAPP_PHONE_NUMBER_ID_BOT_1: str = os.environ["WHATSAPP_PHONE_NUMBER_ID_BOT_1"]
WHATSAPP_PHONE_NUMBER_ID_BOT_2: str = os.environ["WHATSAPP_PHONE_NUMBER_ID_BOT_2"]
WHATSAPP_PHONE_NUMBER_ID_BOT_3: str = os.environ["WHATSAPP_PHONE_NUMBER_ID_BOT_3"]
WHATSAPP_VERIFY_TOKEN: str = os.environ["WHATSAPP_VERIFY_TOKEN"]

YCLOUD_API_KEY: str = os.environ["YCLOUD_API_KEY_1"]
YCLOUD_API_KEY_2: str = os.environ["YCLOUD_API_KEY_2"]

YCLOUD_FROM_BOT_1: str = os.environ["YCLOUD_FROM_BOT_1"]
YCLOUD_FROM_BOT_2: str = os.environ["YCLOUD_FROM_BOT_2"]
YCLOUD_FROM_BOT_3: str = os.environ["YCLOUD_FROM_BOT_3"]

MESSAGE_BATCH_WINDOW_SECONDS: float = float(
    os.getenv("MESSAGE_BATCH_WINDOW_SECONDS", "4")
)

BOT_CONFIGS = {
    WHATSAPP_PHONE_NUMBER_ID_BOT_1: {
        "name": "dopsy_bot",
        "access_token": WHATSAPP_TOKEN,
        "phone_number_id": WHATSAPP_PHONE_NUMBER_ID_BOT_1,
        "ycloud_api_key": YCLOUD_API_KEY,
        "ycloud_from": YCLOUD_FROM_BOT_1,
        "system_prompt": sp_1.SYSTEM_PROMPT,
    },
    WHATSAPP_PHONE_NUMBER_ID_BOT_2: {
        "name": "dopsy_fs_school",
        "access_token": WHATSAPP_TOKEN,
        "phone_number_id": WHATSAPP_PHONE_NUMBER_ID_BOT_2,
        "ycloud_api_key": YCLOUD_API_KEY_2,
        "ycloud_from": YCLOUD_FROM_BOT_2,
        "system_prompt": sp_2.SYSTEM_PROMPT,
    },
    WHATSAPP_PHONE_NUMBER_ID_BOT_3: {
        "name": "dopsy_boxing",
        "access_token": WHATSAPP_SECOND_TOKEN,
        "phone_number_id": WHATSAPP_PHONE_NUMBER_ID_BOT_3,
        "ycloud_api_key": YCLOUD_API_KEY,
        "ycloud_from": YCLOUD_FROM_BOT_3,
        "system_prompt": sp_3.SYSTEM_PROMPT,
    },
}

def get_bot_config(phone_number_id: str) -> dict | None:
    return BOT_CONFIGS.get(phone_number_id)


def _normalize_phone(value: str | None) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def get_phone_number_id_for_ycloud_from(ycloud_from: str | None) -> str | None:
    """Resolve YCloud's inbound `to` number to this app's bot config key."""
    normalized = _normalize_phone(ycloud_from)
    if not normalized:
        return None

    for phone_number_id, bot_config in BOT_CONFIGS.items():
        if _normalize_phone(bot_config.get("ycloud_from")) == normalized:
            return phone_number_id
    return None


def resolve_inbound_phone_number_id(provider: str, business_phone_number_id: str | None,
                                    business_phone: str | None = None) -> str | None:
    if provider == "ycloud":
        return get_phone_number_id_for_ycloud_from(business_phone)
    return business_phone_number_id


# ---------------------------------------------------------------------------
# PostgreSQL
# ---------------------------------------------------------------------------
POSTGRES_DSN: str = os.getenv("POSTGRES_DSN", "")
POSTGRES_MAX_CONN: int = int(os.getenv("POSTGRES_MAX_CONN", "10"))

# ---------------------------------------------------------------------------
# Redis — shared message-batch buffer (survives across gunicorn workers).
# ---------------------------------------------------------------------------
REDIS_URL: str = os.getenv("REDIS_URL", "redis://localhost:6379/0")

# ---------------------------------------------------------------------------
# Manager API (Google Apps Script → backend)
# ---------------------------------------------------------------------------
X_SERVICE_TOKEN: str = os.getenv("X_SERVICE_TOKEN", "")

# ---------------------------------------------------------------------------
# Platform booking handoff (bot -> backend -> landing booking form)
# ---------------------------------------------------------------------------
# While the user books in chat, the bot may offer a prefilled link to the
# platform's booking page. The backend stores the collected data and returns a
# short-lived link (POST {PLATFORM_API_URL}/bot/prefill). Off unless enabled.
PLATFORM_HANDOFF_ENABLED: bool = os.getenv("PLATFORM_HANDOFF_ENABLED", "0").strip().lower() \
    in ("1", "true", "yes", "on")
# Backend API base including the /api prefix, e.g. https://api.dopsy.kz/api
PLATFORM_API_URL: str = os.getenv("PLATFORM_API_URL", "").rstrip("/")
# Sent as X-API-Key. Must equal the backend's BOT_PREFILL_API_KEY (or its
# MANAGER_API_KEY when that is unset).
BOT_PREFILL_API_KEY: str = os.getenv("BOT_PREFILL_API_KEY", "")
PLATFORM_PREFILL_TIMEOUT: float = float(os.getenv("PLATFORM_PREFILL_TIMEOUT", "3"))

# ---------------------------------------------------------------------------
# Agent-test console
# ---------------------------------------------------------------------------
# Synthetic senders live in the national block 700 000 XXXX, so a console phone
# is a well-formed 11-digit KZ number (+7 700 000 XXXX) that survives every
# normalizer in the codebase — including apipay_client.normalize_phone, which
# RAISES on anything that is not 11 digits. 700-000-XXXX is not an allocated
# subscriber range, so it cannot reach a real handset.
CONSOLE_TEST_NATIONAL_PREFIX: str = "700000"
MANAGER_RATE_LIMIT: int = int(os.getenv("MANAGER_RATE_LIMIT", "60"))  # requests/min per IP
PAGE_SIZE: int = int(os.getenv("PAGE_SIZE", "20"))  # default rows per page for paginated endpoints

# Origins allowed to call the browser-facing manager API (CORS). Comma-separated
# env list, e.g. "https://a.example.com,https://b.example.com". "*" (the default)
# allows any origin. flask-cors needs a list for multiple origins, so split here.
_cors_origins_raw = os.getenv("CORS_ALLOWED_ORIGINS", "*").strip()
CORS_ALLOWED_ORIGINS = (
    "*" if _cors_origins_raw in ("", "*")
    else [o.strip() for o in _cors_origins_raw.split(",") if o.strip()]
)

# ---------------------------------------------------------------------------
# Google Sheets
# ---------------------------------------------------------------------------
GOOGLE_CREDENTIALS_PATH: str = os.getenv("GOOGLE_CREDENTIALS_PATH", "./secrets/google_credentials.json")
GOOGLE_SPREADSHEET_ID: str = os.getenv("GOOGLE_SPREADSHEET_ID", "")
GOOGLE_WORKSHEET_NAME: str = os.getenv("GOOGLE_WORKSHEET_NAME", "Bookings")

# ---------------------------------------------------------------------------
# Booking (Bot 1 — Dopshy field rental only)
# ---------------------------------------------------------------------------
BOOKING_OPEN_TIME: str = os.getenv("BOOKING_OPEN_TIME", "00:00")
BOOKING_CLOSE_TIME: str = os.getenv("BOOKING_CLOSE_TIME", "23:59")
BOOKING_SLOT_DURATION: int = int(os.getenv("BOOKING_SLOT_DURATION", "60"))  # minutes
# Earlier-start suggestion (see booking.suggest_earlier_start). When a request
# leaves L minutes free to its left, offer to move it to window_start + BUFFER.
# BUFFER must stay below MIN_L: the shift is only ever leftward because of it,
# which is what makes the suggestion safe to build without bounds checks.
BOOKING_PULL_MIN_L: int = int(os.getenv("BOOKING_PULL_MIN_L", "60"))      # exclusive
BOOKING_PULL_MAX_L: int = int(os.getenv("BOOKING_PULL_MAX_L", "180"))     # inclusive
BOOKING_PULL_BUFFER: int = int(os.getenv("BOOKING_PULL_BUFFER", "30"))    # minutes
BOOKING_FIELDS: list = _json.loads(
    os.getenv("BOOKING_FIELDS", '[{"id":1,"format":"6x6"},'
                                '{"id":2,"format":"5x5"},'
                                '{"id":3,"format":"5x5"}]')
)
BOOKING_TIMEZONE: str = os.getenv("BOOKING_TIMEZONE", "Asia/Almaty")
BOOKING_SESSION_TTL: int = int(os.getenv("BOOKING_SESSION_TTL", "1800"))  # seconds (30 min)
# Academy trial signup: a draft untouched for TRIAL_DRAFT_KEEP_SECONDS is cancelled.
TRIAL_DRAFT_KEEP_SECONDS: int = int(os.getenv("TRIAL_DRAFT_KEEP_SECONDS", "7200"))  # 120 minutes
# Bot-chat ApiPay avans hold (ТЗ item 4): unpaid after this → slot released.
PAYMENT_TTL_SECONDS: int = int(os.getenv("PAYMENT_TTL_SECONDS", "900"))  # 15 minutes
# Avans invoices raised by an admin or the website (and a billed 24h hold) —
# outside the bot chat. The panel/site usually send their own reserved_until.
ADMIN_PAYMENT_TTL_SECONDS: int = int(os.getenv("ADMIN_PAYMENT_TTL_SECONDS", "3600"))  # 1 hour
KASPI_PAYMENT_URL: str = os.getenv("KASPI_PAYMENT_URL", "https://pay.kaspi.kz/pay/z7xcvrgq")
# Public offer (оферта). The client must agree to it before any ApiPay invoice
# is raised — see integrations/consent_flow.py.
OFFER_URL: str = os.getenv("OFFER_URL", "https://www.dopsy.kz/offer")
# Stored on the booking with the consent, so it is provable later which offer
# and which wording of the consent question the client agreed to.
# 2026-11-02 / v2: the avans is refundable within REFUND_WINDOW_HOURS of payment.
OFFER_VERSION: str = os.getenv("OFFER_VERSION", "2026-11-02")
CONSENT_TEXT_VERSION: str = os.getenv("CONSENT_TEXT_VERSION", "v2")
# The client may ask for a refund within this many hours of first paying
# (bookings.first_paid_at). Past it a refund is still possible, just not owed.
REFUND_WINDOW_HOURS: int = int(os.getenv("REFUND_WINDOW_HOURS", "48"))
# How long a slot is held (state awaiting_consent) while the client answers.
CONSENT_TTL_SECONDS: int = int(os.getenv("CONSENT_TTL_SECONDS", "1800"))  # 30 minutes
# Payment number without Kaspi (or the check failing): the client gets the
# Kaspi payment link (KASPI_PAYMENT_URL), an admin is alerted to confirm the
# payment by its receipt, and the slot is held this long meanwhile.
LINK_PAYMENT_TTL_SECONDS: int = int(os.getenv("LINK_PAYMENT_TTL_SECONDS", "7200"))  # 2 hours
# WhatsApp number (any format) alerted when a booking needs a person.
ADMIN_ALERT_PHONE: str = os.getenv("ADMIN_ALERT_PHONE", "")

# Meta-approved WhatsApp templates. Free-form messages only reach a number
# that wrote to us in the last 24h; outside that window the template with the
# same purpose is sent instead (integrations/client_notify.py). Empty = not
# approved yet → free-form is attempted anyway. See docs/whatsapp_templates.md
# for the text, variables and buttons each one must have.
WA_TEMPLATE_LANG: str = os.getenv("WA_TEMPLATE_LANG", "ru")
WA_TEMPLATES: dict[str, str] = {
    purpose: os.getenv(f"WA_TEMPLATE_{purpose.upper()}", "")
    for purpose in ("booking_confirm_request", "booking_created", "booking_edited",
                    "booking_confirmed", "booking_cancelled", "payment_link",
                    "admin_alert")
}

PAYMENT_MIN: int = 10000

# ---------------------------------------------------------------------------
# ApiPay.kz — online avans via Kaspi Pay (https://apipay.kz)
# ---------------------------------------------------------------------------
# Server-side only: the API key must never reach a browser or the Apps Script.
APIPAY_API_KEY: str = os.getenv("APIPAY_API_KEY", "")
APIPAY_WEBHOOK_SECRET: str = os.getenv("APIPAY_WEBHOOK_SECRET", "")
APIPAY_BASE_URL: str = os.getenv("APIPAY_BASE_URL", "https://api.apipay.kz/api/v1")
APIPAY_TIMEOUT: float = float(os.getenv("APIPAY_TIMEOUT", "10"))
# Avans charged per non-repeating booking in a bookings/batch request. Repeating
# slots are never charged an avans (one invoice per batch = this x slot count).
APIPAY_AVANS_PER_BOOKING: int = int(os.getenv("APIPAY_AVANS_PER_BOOKING", "10000"))

# Ask `POST /clients/check` whether the number is registered in Kaspi before
# any invoice is raised for it. On by default: an invoice to a number Kaspi does
# not know fails only later, via webhook, so neither the client nor the manager
# would learn about it in the request that asked — and it still costs one of the
# account's daily invoices. Set to 0 only if the endpoint itself misbehaves.
APIPAY_CHECK_CLIENT: bool = os.getenv("APIPAY_CHECK_CLIENT", "1").strip().lower() \
    not in ("0", "false", "no", "off")

# The whole integration is inert until both secrets are present, so a machine
# without them keeps the old manual-receipt flow instead of failing batches.
APIPAY_ENABLED: bool = bool(APIPAY_API_KEY and APIPAY_WEBHOOK_SECRET)

# Contract payment plans (integrations/contract_billing.py).
# Local time a static installment is sent on its due date — ApiPay's own
# subscriptions default to 13:00 Almaty for the same reason: mid-day, when the
# client is awake to confirm the push.
CONTRACT_BILLING_TIME: str = os.getenv("CONTRACT_BILLING_TIME", "13:00")
# An unpaid installment invoice (expired/cancelled/error) is sent again after
# this many hours, up to CONTRACT_INVOICE_MAX_ATTEMPTS invoices in total; after
# that the installment is 'overdue' and waits for a manager.
CONTRACT_INVOICE_RETRY_HOURS: int = int(os.getenv("CONTRACT_INVOICE_RETRY_HOURS", "24"))
CONTRACT_INVOICE_MAX_ATTEMPTS: int = int(os.getenv("CONTRACT_INVOICE_MAX_ATTEMPTS", "3"))


def get_whatsapp_api_url(phone_number_id : str) -> str:
    return f"https://graph.facebook.com/v22.0/{phone_number_id}/messages"

def get_ycloud_api_url() -> str:
    return "https://api.ycloud.com/v2/whatsapp/messages"

def get_ycloud_mark_as_read_url(message_id: str) -> str:
    return f"https://api.ycloud.com/v2/whatsapp/inboundMessages/{message_id}/markAsRead"

# ChromaDB
CHROMA_DB_PATH: str = os.getenv("CHROMA_DB_PATH", "./chroma_db")
CHROMA_COLLECTION_NAME: str = "football_rental_docs"

# Documents
DOCUMENTS_PATH: str = os.getenv("DOCUMENTS_PATH", "./documents")

# RAG
TOP_K_RESULTS: int = 3
CHUNK_SIZE: int = 500
CHUNK_OVERLAP: int = 50

# Conversation
MAX_HISTORY_MESSAGES: int = 20  # total messages kept per chat (user+assistant)
CONVERSATION_DB_PATH: str = os.getenv("CONVERSATION_DB_PATH", "./data/conversations.db")

MAX_PLAYERS: int = 100

# ---------------------------------------------------------------------------
# Time ranges for earlier_booking_time_suggestion
# ---------------------------------------------------------------------------
BOOKING_PULL_MIN_L=60
BOOKING_PULL_MAX_L=180
BOOKING_PULL_BUFFER=30


# ── Test allowlist (local instance running next to production) ──────────────
# Comma-separated numbers, any format. When set, this instance talks ONLY to
# them: inbound messages from anyone else are ignored (production answers
# those), and outbound messages to anyone else are refused — so a local TTL
# sweep or notification can never reach a real client. Production leaves it
# empty, and pauses these same numbers instead (bot_paused_contacts).
def _allow_key(phone: str | None) -> str:
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    if len(digits) == 11 and digits.startswith("8"):
        digits = "7" + digits[1:]
    elif len(digits) == 10 and digits.startswith("7"):
        digits = "7" + digits
    return digits


BOT_ONLY_NUMBERS: frozenset[str] = frozenset(
    k for k in (_allow_key(p) for p in os.getenv("BOT_ONLY_NUMBERS", "").split(",")) if k)


# ТЗ item 2: the system customer every «FS Dopsy» internal booking belongs to.
# Must stay a number nobody owns — the bot never messages it (whatsapp_client).
FS_DOPSY_NAME: str = os.getenv("FS_DOPSY_NAME", "FS Dopsy")
FS_DOPSY_PHONE: str = os.getenv("FS_DOPSY_PHONE", "70000000000")


def is_fs_dopsy_phone(phone: str | None) -> bool:
    key = _allow_key(phone)
    return bool(key) and key == _allow_key(FS_DOPSY_PHONE)


def bot_number_allowed(phone: str | None) -> bool:
    """False only when the test allowlist is on and `phone` is not on it."""
    return not BOT_ONLY_NUMBERS or _allow_key(phone) in BOT_ONLY_NUMBERS
