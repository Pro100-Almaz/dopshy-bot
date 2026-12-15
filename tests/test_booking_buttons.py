import json
from datetime import date, time

import pytest

from handlers.base_classes.base_button import BaseButton
from handlers.booking_buttons import (
    BUCKET_LABELS, bucket_windows, date_buttons, field_title, free_buckets,
    free_field_ids, parse_bucket_tap, parse_date_tap,
)

pytestmark = pytest.mark.no_db

D = date(2026, 12, 15)


def test_date_buttons_three_days_ru():
    assert date_buttons(D, {"2026-12-15", "2026-12-16", "2026-12-17"}, "ru") == [
        "Сегодня 15.12", "Завтра 16.12", "Послезавтра 17.12"]


def test_date_buttons_skip_full_days_kk():
    assert date_buttons(D, {"2026-12-16"}, "kk") == ["Ертең 16.12"]


def test_all_titles_fit_whatsapp_limit():
    for lang in ("ru", "kk"):
        assert all(len(t) <= 20 for t in date_buttons(D, {"2026-12-15", "2026-12-16", "2026-12-17"}, lang))
        assert all(len(v) <= 20 for v in BUCKET_LABELS[lang].values())


def test_parse_date_tap():
    assert parse_date_tap("Завтра 16.12", D) == "2026-12-16"
    assert parse_date_tap("Бүрсігүні 17.12", D) == "2026-12-17"
    assert parse_date_tap("16.12 в 19", D) is None


def test_stale_date_tap_is_ignored():
    assert parse_date_tap("Завтра 15.12", date(2026, 12, 16)) is None


def test_date_tap_crosses_year():
    assert parse_date_tap("Завтра 01.01", date(2026, 12, 31)) == "2027-01-01"


def test_bucket_windows_clip_and_filter():
    w = [{"date": "2026-12-16", "field": 2, "format": "5x5", "time_start": time(10), "time_end": time(20)},
         {"date": "2026-12-16", "field": 3, "format": "5x5", "time_start": time(0), "time_end": time(23, 59)}]
    assert bucket_windows(w, "2026-12-16", 2, "day") == [("12:00", "18:00")]
    assert bucket_windows(w, "2026-12-16", 2, "evening") == [("18:00", "20:00")]
    assert bucket_windows(w, "2026-12-16", 3, "evening") == [("18:00", "23:59")]
    assert free_buckets(w, "2026-12-16", 2) == ["morning", "day", "evening"]
    assert free_field_ids(w, "2026-12-16") == [2, 3]


def test_parse_bucket_tap():
    assert parse_bucket_tap("Вечер") == "evening"
    assert parse_bucket_tap(" таңертең ") == "morning"
    assert parse_bucket_tap("вечером в 7") is None


def test_field_title_matches_existing_regex():
    from handlers.llm_booking_flow import _FIELD_BTN_RE
    m = _FIELD_BTN_RE.search(field_title(2, "kk"))
    assert m and m.groups() == ("2", "5x5")


def test_cta_url_payload():
    p = json.loads(BaseButton.get_cta_url("Текст", "Забронировать", "https://x/y"))
    assert p["type"] == "cta_url" and p["action"]["parameters"] == {"display_text": "Забронировать", "url": "https://x/y"}


def test_unknown_lang_falls_back_to_ru():
    assert date_buttons(D, {"2026-12-16"}, "en") == ["Завтра 16.12"]
    assert field_title(2, "en") == "Поле 2 (5x5)"


def test_is_button_tap():
    from handlers.booking_buttons import is_button_tap
    for t in ("Завтра 16.12", "Вечер", field_title(2, "ru")):
        assert is_button_tap(t, D)
    for t in ("вечером в 7", "привет", "Поле 2 (5x5) завтра в 19:00"):
        assert not is_button_tap(t, D)


def test_tap_lang():
    from handlers.booking_buttons import tap_lang
    assert tap_lang("Кешке") == "kk" and tap_lang("Алаң 2 (5x5)") == "kk" and tap_lang("Ертең 16.12") == "kk"
    assert tap_lang("Вечер") == "ru" and tap_lang("Поле 2 (5x5)") == "ru"
