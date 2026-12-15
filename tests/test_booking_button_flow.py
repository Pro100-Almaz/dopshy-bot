import json
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import pytest

from handlers import llm_booking_flow as flow
from handlers.llm_booking_flow import LlmBookingFlowHandler, T
from integrations import booking as booking_logic

pytestmark = pytest.mark.no_db
h = LlmBookingFlowHandler()
D = date(2026, 12, 16)


def _w(field, start, end, d=D):
    return {"date": d, "field": field, "time_start": time.fromisoformat(start),
            "time_end": time.fromisoformat(end)}


def _titles(out):
    return [b["reply"]["title"] for b in json.loads(out)["action"]["buttons"]]


@pytest.fixture(autouse=True)
def today15(monkeypatch):
    now = datetime(2026, 12, 15, 10, 0, tzinfo=ZoneInfo("Asia/Almaty"))
    monkeypatch.setattr(flow, "now_almaty", lambda: now)
    monkeypatch.setattr(flow, "today_almaty", lambda: now.date())


def _free(monkeypatch, windows):
    monkeypatch.setattr(booking_logic, "get_free_windows", lambda *a, **k: windows)


@pytest.fixture
def free_all(monkeypatch):
    ws = [_w(f, "08:00", "23:59", d) for f in (1, 2, 3)
          for d in (date(2026, 12, 15), D, date(2026, 12, 17))]
    _free(monkeypatch, ws)


def test_no_details_gives_date_buttons(free_all):
    p = h._evaluate_and_respond({"lang": "ru"})
    assert _titles(p) == ["Сегодня 15.12", "Завтра 16.12", "Послезавтра 17.12"]


def test_date_only_gives_free_field_buttons(monkeypatch):
    _free(monkeypatch, [_w(2, "08:00", "23:59"), _w(3, "08:00", "23:59")])
    out = h._evaluate_and_respond({"lang": "ru", "date": "2026-12-16"})
    assert _titles(out) == ["Поле 2 (5x5)", "Поле 3 (5x5)"]


def test_single_free_field_skips_to_buckets(monkeypatch):
    _free(monkeypatch, [_w(2, "08:00", "23:59")])
    d = {"lang": "ru", "date": "2026-12-16"}
    out = h._evaluate_and_respond(d)
    assert d["field"] == 2 and d["format"] == "5x5"
    assert _titles(out) == ["Утро", "День", "Вечер"]


def test_date_field_gives_bucket_buttons(free_all):
    out = h._evaluate_and_respond({"lang": "ru", "date": "2026-12-16", "field": 2})
    assert _titles(out) == ["Утро", "День", "Вечер"]


def test_single_bucket_lists_windows_and_asks_time(monkeypatch):
    _free(monkeypatch, [_w(2, "18:00", "20:00"), _w(2, "21:00", "23:59")])
    out = h._evaluate_and_respond({"lang": "ru", "date": "2026-12-16", "field": 2})
    assert "18:00–20:00, 21:00–00:00" in out and T["ask_time"]["ru"] in out


def test_field_tap_keeps_exact_field():
    d = {"field": None, "format": None}
    h._apply_button_taps(d, "Поле 3 (5x5)")
    assert (d["field"], d["format"]) == (3, "5x5")


def test_date_tap_sets_date():
    d = {"date": None}
    h._apply_button_taps(d, "Завтра 16.12")
    assert d["date"] == "2026-12-16"


def test_bucket_tap_lists_windows(free_all):
    out = h._bucket_reply({"lang": "ru", "date": "2026-12-16", "field": 2, "time_start": None}, "Вечер")
    assert "Вечер" in out and T["ask_time"]["ru"] in out


def test_bucket_tap_without_date_field_falls_through(free_all):
    assert h._bucket_reply({"lang": "ru", "date": "2026-12-16", "field": None, "time_start": None}, "Вечер") is None
    assert h._bucket_reply({"lang": "ru", "date": "2026-12-16", "field": 2, "time_start": "19:00"}, "Вечер") is None


def test_full_request_gets_no_buttons(free_all, monkeypatch):
    called = []
    monkeypatch.setattr(h.checker, "check_full_slot", lambda d: called.append(d) or "ok")
    assert h._evaluate_and_respond({"lang": "ru", "date": "2026-12-16", "time_start": "19:00",
                                    "time_end": "21:00", "field": 2}) == "ok" and called
