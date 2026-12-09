import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from handlers import llm_booking_flow as flow
from handlers.llm_booking_flow import _EARLIER_BTN_RE, LlmBookingFlowHandler
from integrations.repo import booking_repo
from utils import ampm_candidates

TZ = ZoneInfo("Asia/Almaty")
h = LlmBookingFlowHandler()


def at(hh, mm=0):
    return datetime(2026, 12, 9, hh, mm, tzinfo=TZ)


@pytest.fixture
def now15(monkeypatch):
    monkeypatch.setattr(flow, "now_almaty", lambda: at(15))


def test_ampm_candidates_future_date():
    assert ampm_candidates("2026-12-10", "09:00", "11:00", at(15)) == [
        ("09:00", "11:00"), ("21:00", "23:00")]


def test_ampm_candidates_one_left_today():
    assert ampm_candidates("2026-12-09", "10:00", None, at(14, 30)) == [("22:00", None)]


def test_ampm_candidates_none_left():
    assert ampm_candidates("2026-12-09", "09:00", None, at(22)) == []


def test_ampm_candidates_twelve():
    assert ampm_candidates("2026-12-10", "12:00", None, at(15)) == []


def test_ampm_ignored_for_24h_hours():
    assert ampm_candidates("2026-12-10", "21:00", None, at(15)) == []
    assert ampm_candidates("2026-12-10", "00:30", None, at(15)) == []


def test_ampm_night_reading_counts_as_tonight():
    # 22:00 now, «в 3»: 03:00 is tonight (night rule), 15:00 already passed
    assert ampm_candidates("2026-12-09", "03:00", None, at(22)) == [("03:00", None)]


def test_ampm_shifted_end_on_midnight_is_end_of_day():
    assert ampm_candidates("2026-12-10", "10:00", "12:00", at(15))[1] == ("22:00", "23:59")


def _titles(reply):
    return [b["reply"]["title"] for b in json.loads(reply)["action"]["buttons"]]


def test_ampm_question_two_buttons(now15):
    t = {"date": "2026-12-10", "time_start": "09:00", "time_end": "11:00"}
    reply = h._ampm_question(t, {"time_ampm_ambiguous": True, "time_start": "09:00"}, "ru",
                             "2026-12-10", "завтра с 9 до 11")
    assert "утро или вечер" in json.loads(reply)["body"]["text"]
    assert _titles(reply) == ["09:00–11:00", "21:00–23:00"]
    assert t["time_start"] is None and t["time_end"] is None


def test_ampm_question_midnight_title(now15):
    t = {"date": "2026-12-10", "time_start": "10:00", "time_end": "12:00"}
    assert _titles(h._ampm_question(t, {"time_ampm_ambiguous": True, "time_start": "10:00"},
                                    "kk", "2026-12-10", "ертең 10-нан 12-ге")) == [
        "10:00–12:00", "22:00–00:00"]


def test_ampm_no_question_when_flag_false(now15):
    t = {"date": "2026-12-10", "time_start": "09:00", "time_end": "11:00"}
    assert h._ampm_question(t, {"time_ampm_ambiguous": False, "time_start": "09:00"}, "ru",
                            "2026-12-10") is None
    assert t["time_start"] == "09:00"


def test_ampm_no_question_when_one_candidate(monkeypatch):
    monkeypatch.setattr(flow, "now_almaty", lambda: at(14, 30))
    t = {"date": "2026-12-09", "time_start": "22:00", "time_end": None}
    assert h._ampm_question(t, {"time_ampm_ambiguous": True, "time_start": "22:00"}, "ru",
                            "2026-12-09") is None
    assert t["time_start"] == "22:00"


def test_ampm_button_title_not_earlier_button():
    assert _EARLIER_BTN_RE.search("21:00–23:00") is None


def test_handle_asks_ampm_and_stores_no_times(monkeypatch, now15):
    draft = {"id": 7}
    monkeypatch.setattr(booking_repo, "get_existing_draft", lambda phone: draft)
    monkeypatch.setattr(h.helper, "is_ready_for_confirm", lambda d: False)
    monkeypatch.setattr(h.helper, "draft_to_data",
                        lambda d: {"date": None, "time_start": None, "time_end": None,
                                   "players": 10})
    saved = {}
    monkeypatch.setattr(h.draft_handler, "update_draft_in_db",
                        lambda i, m, **kw: saved.update(m, **kw))
    monkeypatch.setattr(h, "_evaluate_and_respond", lambda m: pytest.fail("must ask first"))
    extracted = {"date": "2026-12-10", "time_start": "09:00", "time_end": None,
                 "duration_minutes": 120, "time_ampm_ambiguous": True, "field": None,
                 "players": None, "customer_name": None}
    reply = h.handle(extracted, "c", "ертең сағат 9-дан бастап екі сағат", "7000")
    assert _titles(reply) == ["09:00–11:00", "21:00–23:00"]
    assert saved["date"] == "2026-12-10" and saved["players"] == 10
    assert saved["time_start"] is None and saved["time_end"] is None


def test_ampm_one_candidate_is_applied(monkeypatch):
    monkeypatch.setattr(flow, "now_almaty", lambda: at(14, 30))
    t = {"date": "2026-12-09", "time_start": "10:00", "time_end": "12:00"}
    assert h._ampm_question(t, {"time_ampm_ambiguous": True, "time_start": "10:00"}, "ru",
                            "2026-12-09", "сегодня с 10 до 12") is None
    assert (t["date"], t["time_start"], t["time_end"]) == ("2026-12-09", "22:00", "23:59")


def test_ampm_no_question_without_time_in_message(now15):
    t = {"date": "2026-12-10", "time_start": "09:00", "time_end": "11:00"}
    assert h._ampm_question(t, {"time_ampm_ambiguous": True, "time_start": None,
                                "time_end": None}, "ru", "2026-12-10") is None
    assert t["time_start"] == "09:00" and t["time_end"] == "11:00"


def _new_draft(monkeypatch, extracted, text):
    monkeypatch.setattr(booking_repo, "get_existing_draft", lambda phone: None)
    got = {}

    def fake_create(**kw):
        got.update(kw)
        return {"data": {"booking_id": 1}}

    monkeypatch.setattr(flow.postgres, "create_draft", fake_create)
    monkeypatch.setattr(h, "_evaluate_and_respond", lambda m: "ok")
    return h.handle(extracted, "c", text, "7000"), got


def test_handle_new_draft_asks_ampm(monkeypatch, now15):
    extracted = {"date": "2026-12-10", "time_start": "08:00", "time_end": "10:00",
                 "duration_minutes": None, "time_ampm_ambiguous": True, "field": None,
                 "players": None, "customer_name": None}
    reply, got = _new_draft(monkeypatch, extracted, "завтра с 8 до 10")
    assert _titles(reply) == ["08:00–10:00", "20:00–22:00"]
    assert "time_start" not in got and "time_end" not in got and got["date"] == "2026-12-10"


def test_handle_tonight_hour_does_not_ask(monkeypatch):
    monkeypatch.setattr(flow, "now_almaty", lambda: at(22))
    extracted = {"date": "2026-12-09", "time_start": "03:00", "time_end": None,
                 "duration_minutes": None, "time_ampm_ambiguous": True, "field": None,
                 "players": None, "customer_name": None}
    reply, got = _new_draft(monkeypatch, extracted, "сегодня в 3")
    assert reply == "ok"
    assert (got["date"], got["time_start"]) == ("2026-12-10", "03:00")


def test_ampm_question_clears_stored_times(monkeypatch, now15):
    from handlers.base_classes import base_draft_handler
    monkeypatch.setattr(booking_repo, "get_existing_draft", lambda phone: {"id": 7})
    monkeypatch.setattr(h.helper, "is_ready_for_confirm", lambda d: False)
    monkeypatch.setattr(h.helper, "draft_to_data",
                        lambda d: {"date": "2026-12-10", "time_start": "18:00",
                                   "time_end": "20:00"})
    calls = []
    monkeypatch.setattr(base_draft_handler.postgres, "update_draft",
                        lambda bot, i, **kw: calls.append(kw))
    extracted = {"date": None, "time_start": "09:00", "time_end": "11:00",
                 "duration_minutes": None, "time_ampm_ambiguous": True, "field": None,
                 "players": None, "customer_name": None}
    reply = h.handle(extracted, "c", "давайте с 9 до 11", "7000")
    assert _titles(reply) == ["09:00–11:00", "21:00–23:00"]
    assert calls[-1]["time_start"] is None and calls[-1]["time_end"] is None
    assert calls[-1]["date"] == "2026-12-10"


def test_ampm_question_keeps_client_date_when_night_reading_shifted(monkeypatch):
    # 10:00, «сегодня в 3»: _resolve_times moved 03:00 to tomorrow, but 15:00 today
    # is also bookable — ask, and keep the date the client gave
    monkeypatch.setattr(flow, "now_almaty", lambda: at(10))
    t = {"date": "2026-12-10", "time_start": "03:00", "time_end": None}
    reply = h._ampm_question(t, {"time_ampm_ambiguous": True, "time_start": "03:00"}, "ru",
                             "2026-12-09", "сегодня в 3")
    assert _titles(reply) == ["03:00", "15:00"] and t["date"] == "2026-12-09"


def _flagged(ts, te=None):
    return {"time_ampm_ambiguous": True, "time_start": ts, "time_end": te}


def test_ampm_never_asks_about_24h_hour_in_message(now15):
    t = {"date": "2026-12-10", "time_start": "21:00", "time_end": None}
    assert h._ampm_question(t, _flagged("21:00"), "ru", "2026-12-10", "завтра в 21:00") is None
    assert t["time_start"] == "21:00"


def test_ampm_never_asks_about_24h_range_in_message(now15):
    t = {"date": "2026-12-10", "time_start": "21:00", "time_end": "23:00"}
    assert h._ampm_question(t, _flagged("21:00", "23:00"), "ru", "2026-12-10",
                            "завтра 21:00-23:00") is None
    assert (t["time_start"], t["time_end"]) == ("21:00", "23:00")


def test_ampm_asks_when_extractor_picked_evening_for_bare_hour(now15):
    t = {"date": "2026-12-10", "time_start": "21:00", "time_end": None}
    reply = h._ampm_question(t, _flagged("21:00"), "kk", "2026-12-10", "ертең сағат 9-да")
    assert _titles(reply) == ["09:00", "21:00"]


@pytest.mark.parametrize("text", ["Алмаз", "10 человек"])
def test_ampm_no_question_for_history_hour(now15, text):
    t = {"date": "2026-12-10", "time_start": "09:00", "time_end": None}
    assert h._ampm_question(t, _flagged("09:00"), "ru", "2026-12-10", text) is None
    assert t["time_start"] == "09:00"


def test_ampm_asks_for_bare_hour_in_message(now15):
    t = {"date": "2026-12-10", "time_start": "09:00", "time_end": None}
    assert _titles(h._ampm_question(t, _flagged("09:00"), "ru", "2026-12-10",
                                    "завтра в 9")) == ["09:00", "21:00"]


@pytest.mark.parametrize("text,ts,te", [("09:00–11:00", "09:00", "11:00"),
                                        ("Начать 09:30–11:30", "09:30", "11:30"),
                                        ("08:00", "08:00", None),
                                        ("10:00–12:00", "10:00", "12:00"),
                                        ("11:00–13:00", "11:00", "13:00")])
def test_ampm_no_question_for_zero_padded_hour(now15, text, ts, te):
    t = {"date": "2026-12-10", "time_start": ts, "time_end": te}
    assert h._ampm_question(t, _flagged(ts, te), "ru", "2026-12-10", text) is None
    assert t["time_start"] == ts


def test_ampm_flag_string_false_is_not_ambiguous(now15):
    t = {"date": "2026-12-10", "time_start": "09:00", "time_end": None}
    flagged = {"time_ampm_ambiguous": "false", "time_start": "09:00"}
    assert h._ampm_question(t, flagged, "ru", "2026-12-10", "завтра в 9") is None
