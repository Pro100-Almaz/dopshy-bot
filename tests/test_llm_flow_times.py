from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from handlers import llm_booking_flow as flow
from handlers.llm_booking_flow import LlmBookingFlowHandler
from integrations.repo import booking_repo

h = LlmBookingFlowHandler()
TZ = ZoneInfo("Asia/Almaty")


@pytest.fixture
def now15(monkeypatch):
    monkeypatch.setattr(flow, "now_almaty", lambda: datetime(2026, 12, 9, 15, 0, tzinfo=TZ))


@pytest.fixture
def now22(monkeypatch):
    monkeypatch.setattr(flow, "now_almaty", lambda: datetime(2026, 12, 9, 22, 0, tzinfo=TZ))


def test_new_duration_overrides_stale_end(now15):
    t = {"date": "2026-12-10", "time_start": "19:00", "time_end": "21:00"}
    h._resolve_times(t, {"time_start": None, "time_end": None, "duration_minutes": 180},
                     "давай на 3 часа")
    assert t["time_end"] == "22:00"


def test_kazakh_without_special_letters_is_duration_marker(now15):
    t = {"date": "2026-12-10", "time_start": "19:00", "time_end": "21:00"}
    h._resolve_times(t, {"time_start": None, "time_end": None, "duration_minutes": 180},
                     "3 сагатка")
    assert t["time_end"] == "22:00"


def test_explicit_end_beats_duration(now15):
    t = {"date": None, "time_start": "19:00", "time_end": "23:00"}
    h._resolve_times(t, {"time_start": "19:00", "time_end": "23:00", "duration_minutes": 120},
                     "19:00-23:00")
    assert t["time_end"] == "23:00"


def test_night_shift_in_flow(now22):
    t = {"date": "2026-12-09", "time_start": "03:00", "time_end": "05:00"}
    h._resolve_times(t, {"duration_minutes": None}, "03:00")
    assert t["date"] == "2026-12-10"


def test_ask_end_when_only_start():
    r = h._evaluate_and_respond({"time_start": "20:00", "time_end": None, "lang": "ru"})
    assert "20:00" in r and "на сколько" in r.lower()


def test_ask_start_when_only_end():
    r = h._evaluate_and_respond({"time_start": None, "time_end": "23:00", "lang": "kk"})
    assert "23:00" in r and "Нешеде басталады" in r


def test_handle_continuation_applies_duration(monkeypatch, now15):
    draft = {"id": 7}
    monkeypatch.setattr(booking_repo, "get_existing_draft", lambda phone: draft)
    monkeypatch.setattr(h.helper, "is_ready_for_confirm", lambda d: False)
    monkeypatch.setattr(
        h.helper, "draft_to_data",
        lambda d: {"date": "2026-12-10", "time_start": "19:00", "time_end": None},
    )
    saved = {}
    monkeypatch.setattr(h.draft_handler, "update_draft_in_db",
                        lambda i, m: saved.update(m))
    monkeypatch.setattr(h, "_evaluate_and_respond", lambda m: "ok")
    extracted = {"duration_minutes": 120, "time_start": None, "time_end": None,
                 "date": None, "field": None, "players": None, "customer_name": None}
    assert h.handle(extracted, "c", "на 2 часа", "7000") == "ok"
    assert saved["time_end"] == "21:00"


def test_history_duration_does_not_revert_explicit_end(now15):
    t = {"date": "2026-12-10", "time_start": "19:00", "time_end": "23:00"}
    h._resolve_times(t, {"duration_minutes": 120, "time_end": None, "time_start": None}, "10")
    assert t["time_end"] == "23:00"


def test_word_seichas_is_not_duration_marker(now15):
    t = {"date": "2026-12-10", "time_start": "19:00", "time_end": "23:00"}
    h._resolve_times(t, {"duration_minutes": 120, "time_end": None, "time_start": None},
                     "можно сейчас?")
    assert t["time_end"] == "23:00"


def test_handle_new_draft_resolves_field_after_duration(monkeypatch, now15):
    monkeypatch.setattr(booking_repo, "get_existing_draft", lambda phone: None)
    monkeypatch.setattr(h, "_resolve_field_id",
                        lambda fmt, d: 7 if d.get("time_end") else None)
    got = {}

    def fake_create(**kw):
        got.update(kw)
        return {"data": {"booking_id": 1}}

    monkeypatch.setattr(flow.postgres, "create_draft", fake_create)
    monkeypatch.setattr(h, "_evaluate_and_respond", lambda m: "ok")
    extracted = {"date": "2026-12-10", "time_start": "19:00", "time_end": None,
                 "duration_minutes": 120, "field": "5x5", "players": None,
                 "customer_name": None}
    assert h.handle(extracted, "c", "завтра в 19:00 на 2 часа, 5x5", "7000") == "ok"
    assert got["time_end"] == "21:00" and got["field"] == 7


def test_duration_ending_at_midnight_is_end_of_day(now15):
    t = {"date": "2026-12-10", "time_start": "22:00", "time_end": None}
    h._resolve_times(t, {"time_start": "22:00", "time_end": None, "duration_minutes": 120},
                     "в 22:00 на 2 часа")
    assert t["time_end"] == "23:59"
