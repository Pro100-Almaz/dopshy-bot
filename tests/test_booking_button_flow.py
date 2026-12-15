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
    assert out.startswith("📅 ") and "Поле 2 (5x5)" in out  # header: the field step may have been skipped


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
    assert "Вечер" in out and "18:00–00:00" in out and T["ask_time"]["ru"] in out


def test_bucket_tap_without_date_field_falls_through(free_all):
    assert h._bucket_reply({"lang": "ru", "date": "2026-12-16", "field": None, "time_start": None}, "Вечер") is None
    assert h._bucket_reply({"lang": "ru", "date": "2026-12-16", "field": 2, "time_start": "19:00"}, "Вечер") is None


def test_full_request_gets_no_buttons(free_all, monkeypatch):
    called = []
    monkeypatch.setattr(h.checker, "check_full_slot", lambda d: called.append(d) or "ok")
    assert h._evaluate_and_respond({"lang": "ru", "date": "2026-12-16", "time_start": "19:00",
                                    "time_end": "21:00", "field": 2}) == "ok" and called


# ── multi-turn handle(): DB and extractor mocked, draft kept in a dict ────────

@pytest.fixture
def store(monkeypatch, free_all):
    monkeypatch.setattr(booking_logic, "get_all_booked", lambda *a, **k: [])
    monkeypatch.setattr(booking_logic, "check_range_free", lambda *a, **k: True)
    monkeypatch.setattr(flow.platform_prefill, "is_enabled", lambda: False)
    st = {}

    def update(bid, data, clear_times=False):
        for k in ("date", "time_start", "time_end", "field", "format", "customer_name"):
            if data.get(k) is not None:
                st["d"][k] = data[k]

    def create(**kw):
        st["d"] = {"id": 1, "client_token": "t",
                   **{k: v for k, v in kw.items() if k not in ("bot_name", "chat_id", "phone", "client_token")}}
        return {"data": {"booking_id": 1}}

    monkeypatch.setattr(flow.booking_repo, "get_existing_draft", lambda phone: st.get("d"))
    monkeypatch.setattr(LlmBookingFlowHandler.draft_handler, "update_draft_in_db", update)
    monkeypatch.setattr(LlmBookingFlowHandler.checker.draft_handler, "update_draft_in_db", update)
    monkeypatch.setattr(flow.postgres, "create_draft", create)
    return st


def test_handle_tap_flow_keeps_tapped_field(store):
    fh = LlmBookingFlowHandler()
    out = fh.handle({}, "c", "есть свободные слоты?", "7")
    assert _titles(out) == ["Сегодня 15.12", "Завтра 16.12", "Послезавтра 17.12"]
    out = fh.handle({}, "c", "Завтра 16.12", "7")
    assert _titles(out) == ["Поле 1 (6x6)", "Поле 2 (5x5)", "Поле 3 (5x5)"]
    out = fh.handle({}, "c", "Поле 3 (5x5)", "7")
    assert _titles(out) == ["Утро", "День", "Вечер"] and store["d"]["field"] == 3
    out = fh.handle({}, "c", "Вечер", "7")
    assert "18:00–00:00" in out and T["ask_time"]["ru"] in out
    # the extractor re-reads "(5x5)" from history on the typed-time turn
    fh.handle({"date": "2026-12-16", "time_start": "19:00", "time_end": "21:00", "field": "5x5"},
              "c", "19:00-21:00", "7")
    assert store["d"]["field"] == 3


def test_handle_typed_format_not_switched_to_other_size(store, monkeypatch):
    _free(monkeypatch, [_w(1, "08:00", "23:59")])  # only the 6x6 is free
    out = LlmBookingFlowHandler().handle({"date": "2026-12-16", "field": "5x5"}, "c", "5x5 завтра", "7")
    assert store["d"].get("field") != 1 and store["d"]["format"] == "5x5"
    assert "5x5" in out and "Утро" not in out


def test_handle_typed_format_limits_field_buttons(store):
    out = LlmBookingFlowHandler().handle({"date": "2026-12-16", "field": "5x5"}, "c", "5x5 завтра", "7")
    assert _titles(out) == ["Поле 2 (5x5)", "Поле 3 (5x5)"]


def test_handle_busy_tapped_field_moves_to_free_same_size(store, monkeypatch):
    # prod 2026-12-15: «Поле 2 (5x5)» tapped, then 14:00-16:00 typed while only field 3 was free
    # → the bot repeated «5x5 занято» three times. It must move to the free 5x5 instead.
    monkeypatch.setattr(booking_logic, "check_range_free", lambda booked, d, ts, te, fid: fid == 3)
    fh = LlmBookingFlowHandler()
    fh.handle({}, "c", "есть свободные слоты?", "7")
    fh.handle({}, "c", "Завтра 16.12", "7")
    fh.handle({}, "c", "Поле 2 (5x5)", "7")
    out = fh.handle({"date": None, "time_start": "14:00", "time_end": "16:00", "field": None},
                    "c", "14:00-16:00", "7")
    assert store["d"]["field"] == 3 and "занято" not in out


def test_handle_busy_field_stays_when_no_same_size_free(store, monkeypatch):
    monkeypatch.setattr(booking_logic, "check_range_free", lambda booked, d, ts, te, fid: fid == 1)
    fh = LlmBookingFlowHandler()
    fh.handle({}, "c", "Завтра 16.12", "7")
    fh.handle({}, "c", "Поле 2 (5x5)", "7")
    fh.handle({"time_start": "14:00", "time_end": "16:00"}, "c", "14:00-16:00", "7")
    assert store["d"]["field"] == 2  # never silently switched to the 6x6


def test_alternatives_name_each_field():
    from handlers.base_classes.base_format import BaseFormat
    out = BaseFormat(h.asker).format_windows_by_field(
        [_w(2, "12:00", "13:30"), _w(3, "12:00", "16:00")], "kk")
    assert "Алаң 2 (5x5): 12:00–13:30" in out and "Алаң 3 (5x5): 12:00–16:00" in out
