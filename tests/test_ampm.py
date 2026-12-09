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
    assert ampm_candidates("2026-12-10", "12:00", None, at(15)) == [
        ("12:00", None), ("00:00", None)]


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
    reply = h._ampm_question(t, {"time_ampm_ambiguous": True}, "ru")
    assert "утро или вечер" in json.loads(reply)["body"]["text"]
    assert _titles(reply) == ["09:00–11:00", "21:00–23:00"]
    assert t["time_start"] is None and t["time_end"] is None


def test_ampm_question_midnight_title(now15):
    t = {"date": "2026-12-10", "time_start": "10:00", "time_end": "12:00"}
    assert _titles(h._ampm_question(t, {"time_ampm_ambiguous": True}, "kk")) == [
        "10:00–12:00", "22:00–00:00"]


def test_ampm_no_question_when_flag_false(now15):
    t = {"date": "2026-12-10", "time_start": "09:00", "time_end": "11:00"}
    assert h._ampm_question(t, {"time_ampm_ambiguous": False}, "ru") is None
    assert t["time_start"] == "09:00"


def test_ampm_no_question_when_one_candidate(monkeypatch):
    monkeypatch.setattr(flow, "now_almaty", lambda: at(14, 30))
    t = {"date": "2026-12-09", "time_start": "22:00", "time_end": None}
    assert h._ampm_question(t, {"time_ampm_ambiguous": True}, "ru") is None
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
    monkeypatch.setattr(h.draft_handler, "update_draft_in_db", lambda i, m: saved.update(m))
    monkeypatch.setattr(h, "_evaluate_and_respond", lambda m: pytest.fail("must ask first"))
    extracted = {"date": "2026-12-10", "time_start": "09:00", "time_end": None,
                 "duration_minutes": 120, "time_ampm_ambiguous": True, "field": None,
                 "players": None, "customer_name": None}
    reply = h.handle(extracted, "c", "ертең сағат 9-дан бастап екі сағат", "7000")
    assert _titles(reply) == ["09:00–11:00", "21:00–23:00"]
    assert saved["date"] == "2026-12-10" and saved["players"] == 10
    assert saved["time_start"] is None and saved["time_end"] is None
