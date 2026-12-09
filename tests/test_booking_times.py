from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from utils import resolve_booking_times

TZ = ZoneInfo("Asia/Almaty")
NOW15 = datetime(2026, 12, 9, 15, 0, tzinfo=TZ)
NOW22 = datetime(2026, 12, 9, 22, 0, tzinfo=TZ)
NOW0030 = datetime(2026, 12, 9, 0, 30, tzinfo=TZ)


def test_duration_fills_end():
    assert resolve_booking_times("2026-12-10", "19:30", None, 60, NOW15) == ("2026-12-10", "19:30", "20:30")


def test_duration_fills_start_from_end():
    assert resolve_booking_times(None, None, "12:00", 90, NOW15) == (None, "10:30", "12:00")


def test_duration_wraps_midnight():
    assert resolve_booking_times("2026-12-09", "22:00", None, 150, NOW15)[2] == "00:30"


def test_explicit_end_kept():
    assert resolve_booking_times(None, "19:00", "21:00", 180, NOW15) == (None, "19:00", "21:00")


@pytest.mark.parametrize("d", [0, -60, 29, 721, 1440, None])
def test_duration_out_of_range_ignored(d):
    assert resolve_booking_times(None, "19:00", None, d, NOW15) == (None, "19:00", None)


def test_no_times_untouched():
    assert resolve_booking_times("2026-12-10", None, None, 120, NOW15) == ("2026-12-10", None, None)


def test_night_shift_tonight():
    assert resolve_booking_times("2026-12-09", "03:00", "05:00", None, NOW22)[0] == "2026-12-10"


def test_night_shift_boundary_0559():
    assert resolve_booking_times("2026-12-09", "05:59", "07:00", None, NOW22)[0] == "2026-12-10"


def test_no_shift_at_0600():
    assert resolve_booking_times("2026-12-09", "06:00", "08:00", None, NOW22)[0] == "2026-12-09"


def test_no_shift_daytime_past():
    assert resolve_booking_times("2026-12-09", "10:30", "12:00", None, NOW15)[0] == "2026-12-09"


def test_no_shift_future_date():
    assert resolve_booking_times("2026-12-11", "03:00", "05:00", None, NOW22)[0] == "2026-12-11"


def test_night_no_shift_when_now_is_night():
    assert resolve_booking_times("2026-12-09", "00:00", "02:00", None, NOW0030)[0] == "2026-12-09"


def test_night_shift_after_duration():
    assert resolve_booking_times("2026-12-09", "03:00", None, 120, NOW22) == ("2026-12-10", "03:00", "05:00")
