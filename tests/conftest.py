"""Pytest fixtures for DB-backed tests.

Tests require POSTGRES_DSN to point at a DISPOSABLE database (tables are
truncated between tests). Set it before invoking pytest, e.g.:

    POSTGRES_DSN=postgresql://dopshy:changeme@localhost:55432/dopshy poetry run pytest

If the DSN is unset or unreachable, DB tests are skipped.
"""

import os
import tempfile

# Redirect the SQLite conversation store to a disposable temp file BEFORE config
# is imported. chat.conversation bootstraps this DB at import time, and the real
# ./data dir may be missing or not writable in test runs (e.g. it's root-owned
# when created by the Docker bind-mount). setdefault so an explicit env still wins.
os.environ.setdefault(
    "CONVERSATION_DB_PATH",
    os.path.join(tempfile.gettempdir(), "dopshy_test_conversations.db"),
)

import pytest
from psycopg2.extensions import parse_dsn

import config


def pytest_configure(config):
    config.addinivalue_line("markers", "no_db: test does not need PostgreSQL")


@pytest.fixture(scope="session")
def _migrated_schema():
    if not config.POSTGRES_DSN:
        pytest.skip("POSTGRES_DSN not set — skipping DB tests")
    dsn = parse_dsn(config.POSTGRES_DSN)
    database_name = dsn.get("dbname", "")
    explicitly_allowed = os.getenv("DOPSHY_ALLOW_DESTRUCTIVE_DB_TESTS") == "1"
    if "test" not in database_name.lower() and not explicitly_allowed:
        pytest.fail(
            "Refusing destructive DB tests against non-test database "
            f"{database_name!r}. Point POSTGRES_DSN to a database whose name "
            "contains 'test'. DOPSHY_ALLOW_DESTRUCTIVE_DB_TESTS=1 is the "
            "explicit destructive override."
        )
    from scripts.migrate import migrate
    try:
        migrate()
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"test database unreachable: {exc}")


@pytest.fixture(autouse=True)
def clean_rate_limit():
    """Forget the manager API's per-IP request counter between tests.

    It is a process-global dict with a 60-second window, so without this the
    calls of one test file count against the next one — adding a test anywhere
    can push an unrelated file over the limit and turn its assertions into
    unexplained 429s.
    """
    from blueprints.manager_api import _rate_hits
    _rate_hits.clear()
    yield


@pytest.fixture(autouse=True)
def clean_db(request):
    if request.node.get_closest_marker("no_db"):
        yield
        return

    request.getfixturevalue("_migrated_schema")
    from integrations.repo.postgres import _conn
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "TRUNCATE customers, discounts, contracts, contract_bookings, bookings, booking_events, payments, booking_sessions, "
                "apipay_invoices, contract_installments, consent_requests, whatsapp_last_inbound, academy_payment_ledger, receipt_no_booking_alerts "
                "RESTART IDENTITY CASCADE"
            )
    yield


@pytest.fixture(autouse=True)
def _fixed_trial_questions(monkeypatch):
    """Trial questions use the fixed text in tests instead of the LLM."""
    from chat import llm

    def _offline(*args, **kwargs):
        raise RuntimeError("no LLM in tests")

    monkeypatch.setattr(llm, "get_question_reply", _offline)


@pytest.fixture(autouse=True)
def _no_real_whatsapp_templates(monkeypatch):
    """Tests never send real WhatsApp templates.

    The template names live in the developer's .env, and a template is sent
    whenever a client is outside the 24h window — which every test number is.
    Without this, any test that stubs only `send_text_message` would reach
    YCloud for real (it did: 38 failed sends to +77001234567). Templates are
    switched off by default and the sender refuses to run unless a test
    replaces it; tests that exercise templates set both explicitly.
    """
    from handlers import whatsapp_client

    monkeypatch.setattr(config, "WA_TEMPLATES", {k: "" for k in config.WA_TEMPLATES})
    monkeypatch.setattr(config, "ADMIN_ALERT_PHONE", "")
    # The developer's local BOT_ONLY_NUMBERS must not filter test traffic.
    monkeypatch.setattr(config, "BOT_ONLY_NUMBERS", frozenset())

    def _refuse(*args, **kwargs):
        raise RuntimeError("real WhatsApp template send attempted in a test")

    monkeypatch.setattr(whatsapp_client, "send_template_message", _refuse)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """No test reaches a real API (WhatsApp/YCloud/ApiPay/platform): every
    `requests` call fails as if offline. A test that needs a response patches
    the call itself, which overrides this."""
    import requests

    def _blocked(*args, **kwargs):
        raise requests.ConnectionError("network blocked in tests")

    for name in ("request", "get", "post"):
        monkeypatch.setattr(requests, name, _blocked)
    # Sessions too: google-auth/gspread (the real Sheet) go through one.
    monkeypatch.setattr(requests.Session, "request", _blocked)

    # The OpenAI SDK talks over httpx.
    import httpx

    def _blocked_httpx(*args, **kwargs):
        raise httpx.ConnectError("network blocked in tests")

    monkeypatch.setattr(httpx.Client, "send", _blocked_httpx)
    monkeypatch.setattr(httpx.AsyncClient, "send", _blocked_httpx)
