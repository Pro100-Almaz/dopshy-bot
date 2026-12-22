"""A client whose booking is already paid must be told about it, not asked to book again.

Cases are taken from production logs, 16-22 Dec 2026.
"""
from datetime import date, time

import pytest

from handlers import message_handler as mh
from tests.test_booking_routing import _msg, _setup

pytestmark = pytest.mark.no_db

EMPTY = {"date": None, "time_start": None, "time_end": None, "duration_minutes": None,
         "field": None, "players": None, "name": None}
PAID = {"id": 10, "date": date(2026, 12, 22), "time_start": time(22, 30), "time_end": time(23, 59),
        "field": 2, "format": "5x5", "state": "confirmed", "price_total": 42000,
        "customer_name": "Р", "players": None, "notes": None, "group_transition": None}


def _run(monkeypatch, text, intent, extracted, own=(PAID,), draft=None):
    calls = _setup(monkeypatch, text, intent=intent, draft=draft)
    monkeypatch.setattr(mh.booking_repo, "get_user_upcoming_bookings", lambda p: list(own))
    monkeypatch.setattr(mh, "extract_booking_details", lambda h, t: {**EMPTY, **extracted})
    mh.handle_incoming_message(_msg(text))
    return calls


def _shown(calls):
    return (not any(c[0] == "flow" for c in calls)
            and any(c[0] == "send" and "22.12 22:30–00:00" in c[1] for c in calls))


@pytest.mark.parametrize("text,intent,extracted,draft", [
    ("Оплатил", "booking_continue", {}, None),
    ("Сегодня 22:30-00:00", "booking_continue",
     {"date": "2026-12-22", "time_start": "22:30", "time_end": "00:00"}, None),
    ("сегодня в 22:30 сможем поиграть?", "question_slots",
     {"date": "2026-12-22", "time_start": "22:30"}, None),
    # the chat draft is still open, but the client booked on the website after it
    ("Оплатил", "booking_continue", {},
     {"id": 9, "date": date(2026, 12, 22), "time_start": time(22, 30), "time_end": None}),
])
def test_paid_client_sees_own_booking(monkeypatch, text, intent, extracted, draft):
    assert _shown(_run(monkeypatch, text, intent, extracted, draft=draft))


@pytest.mark.parametrize("text,intent,extracted,own,draft", [
    ("хочу ещё поле 22 декабря 22:30", "booking_new",
     {"date": "2026-12-22", "time_start": "22:30"}, (PAID,), None),
    ("25 декабря 20:00", "booking_continue",
     {"date": "2026-12-25", "time_start": "20:00"}, (PAID,), None),
    ("22:30 до 01:00", "booking_continue",
     {"date": "2026-12-22", "time_start": "22:30", "time_end": "01:00"}, (PAID,), None),
    ("Оплатил", "booking_continue", {}, (), None),
    ("Оплатил", "booking_continue", {}, ({**PAID, "state": "awaiting_payment"},), None),
    # a second booking started after the paid one keeps going
    ("Асхат", "booking_continue", {"name": "Асхат"}, (PAID,),
     {"id": 11, "date": date(2026, 12, 22), "time_start": time(22, 30), "time_end": time(23, 59)}),
])
def test_real_booking_requests_still_enter_the_flow(monkeypatch, text, intent, extracted, own, draft):
    assert any(c[0] == "flow" for c in _run(monkeypatch, text, intent, extracted, own, draft))


def _receipt(monkeypatch, own):
    sent = []
    monkeypatch.setattr(mh.booking_repo, "get_awaiting_payment_booking", lambda p: None)
    monkeypatch.setattr(mh.booking_repo, "get_user_upcoming_bookings", lambda p: own)
    monkeypatch.setattr(mh, "send_text_message", lambda c, to, t: sent.append(t))
    mh._handle_payment_receipt(object(), "+77001112233")
    return sent[0]


def test_receipt_after_auto_confirmation(monkeypatch):
    reply = _receipt(monkeypatch, [PAID])
    assert "22.12 22:30–00:00" in reply and "нет активной брони" not in reply


def test_receipt_without_any_booking(monkeypatch):
    assert "нет активной брони" in _receipt(monkeypatch, [])


def test_router_and_llm_know_the_clients_bookings(monkeypatch):
    seen = {}
    _setup(monkeypatch, "x")
    monkeypatch.setattr(mh.booking_repo, "get_user_upcoming_bookings", lambda p: [PAID])
    monkeypatch.setattr(mh, "route_incoming_message",
                        lambda h, t, **k: (seen.update(router=k.get("prompt") or "") or ("other", "ru")))
    monkeypatch.setattr(mh, "get_ai_response",
                        lambda **k: (seen.update(llm=k["context"]) or ("ok", None)))
    mh.handle_incoming_message(_msg("Вот вы ответили"))
    assert "22.12 22:30–00:00" in seen["router"]
    assert "22.12 22:30–00:00" in seen["llm"]
