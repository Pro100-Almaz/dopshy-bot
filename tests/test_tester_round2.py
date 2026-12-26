"""Tester round 2 — trying to break ТЗ items 5 and 6 through the real handler.

Reuses round 1's harness: every sender is stubbed and `no_sockets` fails the
test on any non-local connection attempt.
"""

import threading


from handlers import message_handler
from integrations import sweeper
from integrations.providers.payload import WhatsAppMedia
from integrations.repo.postgres import _conn
from tests.test_consent import (  # noqa: F401 — fixtures
    _ADMIN, _WA, _confirm, _customer_kaspi, _row, _to, apipay, outbox)
from tests.test_receipt_alert import _booking, _col, _seen_ago, alerts  # noqa: F401
from tests.test_tester_kaspi_receipts import (  # noqa: F401 — fixtures
    _KASPI2, _SENDER, _client_texts, _msg, _say, _tap, bot, no_sockets)


def _pdf(text=None):
    message_handler.handle_incoming_message(
        _msg("document", text=text, media=WhatsAppMedia(id="m", mime_type="application/pdf")))


# ---------------------------------------------------------------------------
# Item 5
# ---------------------------------------------------------------------------

def test_receipt_after_apipay_confirmed_does_not_alert(bot, alerts):  # noqa: F811
    _booking("2027-11-01", state="confirmed")
    _pdf()
    assert bot["out"] == []
    assert alerts == []


def test_receipt_day_after_paid_booking_does_not_alert_but_older_does(bot, alerts):  # noqa: F811
    """Paid booking yesterday (late game, screenshot after midnight) → silent;
    a paid booking long over → the no-booking signal (once)."""
    from datetime import date, timedelta
    old = _booking((date.today() - timedelta(days=10)).isoformat(), state="confirmed")
    _pdf()
    assert len(alerts) == 1
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM receipt_no_booking_alerts")
            cur.execute("UPDATE bookings SET date = CURRENT_DATE - 1 WHERE id = %s", (old,))
    _pdf()
    assert len(alerts) == 1


def test_concurrent_no_booking_files_alert_once(bot, alerts):  # noqa: F811
    """Two workers handle two files from a number with no booking at the same instant."""
    workers = [threading.Thread(target=sweeper.note_receipt_file, args=(_SENDER,)) for _ in range(4)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    assert len(alerts) == 1


def test_no_booking_caption_is_answered_and_admin_signalled(bot, alerts):  # noqa: F811
    _pdf("Ертең бос уақыт бар ма?")
    assert "Ертең бос уақыт бар ма?" in bot["llm"]
    assert len(_client_texts(bot["out"])) == 1
    assert len(alerts) == 1


def test_link_handover_then_receipt_alerts_after_three_minutes(bot, apipay, alerts, monkeypatch):  # noqa: F811
    """Kaspi rejected twice → link handover; the client's receipt for the link
    payment is silent and alerts the admin once after ~3 min (not at once)."""
    apipay["no_kaspi"].update({_WA, _KASPI2})
    bid, _ = _confirm(monkeypatch, "2027-11-02")
    _tap("✅ Согласен")
    _say("да")
    _say(_KASPI2)
    assert _row(bid)["payment_method"] == "link"
    assert len(alerts) == 1 and "проверено 2 номера" in alerts[0]["reason"], "the handover alert"
    n_out = len(bot["out"])
    _pdf()
    assert len(bot["out"]) == n_out, "receipt is not answered"
    assert len(alerts) == 1, "an invoiced/link booking waits for the 3-minute sweep"
    _seen_ago(bid, 4)
    sweeper.alert_unpaid_receipts()
    sweeper.alert_unpaid_receipts()
    assert len(alerts) == 2 and "ссылкой" in alerts[1]["reason"]


def test_payment_after_alert_claim_window_never_realerts(bot, alerts):  # noqa: F811
    bid = _booking("2027-11-03")
    _pdf()
    _seen_ago(bid, 4)
    sweeper.alert_unpaid_receipts()
    _pdf()  # a second file after the alert
    _seen_ago(bid, 10)
    sweeper.alert_unpaid_receipts()
    assert len(alerts) == 1
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE bookings SET state = 'confirmed' WHERE id = %s", (bid,))
    _pdf()
    assert len(alerts) == 1, "a file after payment (booking not over) alerts nobody"


# ---------------------------------------------------------------------------
# Item 6
# ---------------------------------------------------------------------------

def test_yes_but_kaspi_on_other_number_is_not_billed(bot, apipay, monkeypatch):  # noqa: F811
    _confirm(monkeypatch, "2027-11-04")
    _tap("✅ Согласен")
    _say("Да, но Kaspi на другом номере")
    assert apipay["checked"] == [] and apipay["created"] == []


def test_kaspi_on_other_number_without_yes_is_not_billed(bot, apipay, monkeypatch):  # noqa: F811
    _confirm(monkeypatch, "2027-11-05")
    _tap("✅ Согласен")
    _say("Kaspi на другом номере")
    assert apipay["checked"] == [] and apipay["created"] == []


def test_kk_other_number_then_typed(bot, apipay, monkeypatch):  # noqa: F811
    bid, _ = _confirm(monkeypatch, "2027-11-06", lang="kk")
    _tap("✅ Келісемін")
    _say("Жоқ, басқа нөмір")
    assert apipay["checked"] == []
    _say("8 701 555 44 33")
    assert apipay["created"] == [{"phone": _KASPI2, "amount": 10000}]
    assert _row(bid)["phone"] == _WA and _customer_kaspi(_WA) == _KASPI2


def test_retry_with_same_rejected_number_hands_over(bot, apipay, monkeypatch):  # noqa: F811
    """The one retry is spent even if the client repeats the rejected number."""
    apipay["no_kaspi"].add(_WA)
    bid, _ = _confirm(monkeypatch, "2027-11-07")
    _tap("✅ Согласен")
    _say("да")
    _say("+7 700 123 45 67")
    assert "Администратор" in _client_texts(bot["out"])[-1]
    assert len(_to(bot["out"], _ADMIN)) == 1
    assert apipay["created"] == [] and _row(bid)["payment_method"] == "link"


def test_second_booking_offers_remembered_number(bot, apipay, monkeypatch):  # noqa: F811
    """ТЗ item 6 acceptance 3: the same client books again → the saved Kaspi number is offered."""
    _confirm(monkeypatch, "2027-11-08")
    _tap("✅ Согласен")
    _say(_KASPI2)
    _confirm(monkeypatch, "2027-11-09")
    _tap("✅ Согласен")
    assert "+7 701 555 44 33" in _client_texts(bot["out"])[-1]
    _say("иә")
    assert [c["phone"] for c in apipay["created"]] == [_KASPI2, _KASPI2]
