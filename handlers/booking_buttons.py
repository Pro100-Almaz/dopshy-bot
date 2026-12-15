"""Pure helpers for the tap-button booking steps (date / field / time-of-day)."""
import re
from datetime import date, timedelta

import config

DATE_WORDS = {"ru": ("Сегодня", "Завтра", "Послезавтра"), "kk": ("Бүгін", "Ертең", "Бүрсігүні")}
BUCKETS = {"morning": ("00:00", "12:00"), "day": ("12:00", "18:00"), "evening": ("18:00", "24:00")}
BUCKET_LABELS = {
    "ru": {"morning": "Утро", "day": "День", "evening": "Вечер"},
    "kk": {"morning": "Таңертең", "day": "Күндіз", "evening": "Кешке"},
}

_DATE_TAP_RE = re.compile(
    r"^(?:%s)\s+(\d{2})\.(\d{2})$" % "|".join(w for ws in DATE_WORDS.values() for w in ws),
    re.IGNORECASE,
)


def date_buttons(today: date, free_dates: set[str], lang: str) -> list[str]:
    days = [today + timedelta(days=i) for i in range(3)]
    return [f"{word} {d:%d.%m}"
            for word, d in zip(DATE_WORDS.get(lang, DATE_WORDS["ru"]), days) if d.isoformat() in free_dates]


def parse_date_tap(text: str, today: date) -> str | None:
    m = _DATE_TAP_RE.match(text.strip())
    if not m:
        return None
    day, month = int(m.group(1)), int(m.group(2))
    for year in (today.year, today.year + 1):
        try:
            d = date(year, month, day)
        except ValueError:
            continue
        if today <= d <= today + timedelta(days=6):
            return d.isoformat()
    return None


def free_field_ids(windows: list[dict], date_str: str) -> list[int]:
    return sorted({w["field"] for w in windows if str(w["date"]) == date_str})


def field_title(field_id: int, lang: str) -> str:
    fmt = next((f["format"] for f in config.BOOKING_FIELDS if f["id"] == field_id), "")
    return f"{'Алаң' if lang == 'kk' else 'Поле'} {field_id} ({fmt})"


def bucket_windows(windows: list[dict], date_str: str, field_id: int, bucket: str) -> list[tuple[str, str]]:
    lo, hi = BUCKETS[bucket]
    out = []
    for w in windows:
        if str(w["date"]) != date_str or w["field"] != field_id:
            continue
        start = max(w["time_start"].strftime("%H:%M"), lo)
        end = min(w["time_end"].strftime("%H:%M"), hi)
        if start < end:
            out.append((start, "23:59" if end in ("24:00", "23:59") else end))
    return out


def free_buckets(windows: list[dict], date_str: str, field_id: int) -> list[str]:
    return [b for b in BUCKETS if bucket_windows(windows, date_str, field_id, b)]


def parse_bucket_tap(text: str) -> str | None:
    t = text.strip().lower()
    for labels in BUCKET_LABELS.values():
        for key, label in labels.items():
            if t == label.lower():
                return key
    return None


def is_button_tap(text: str, today: date) -> bool:
    """True when `text` is exactly a date / time-of-day / field button title."""
    from handlers.llm_booking_flow import _FIELD_BTN_RE  # lazy: llm_booking_flow imports this module
    return bool(parse_date_tap(text, today) or parse_bucket_tap(text) or _FIELD_BTN_RE.fullmatch(text.strip()))


def tap_lang(text: str) -> str:
    """Language of a button tap, read from its label ("ru" when it is not a kk label)."""
    t = text.strip()
    low = t.lower()
    kk = (t.startswith("Алаң") or any(low.startswith(w.lower()) for w in DATE_WORDS["kk"])
          or low in {v.lower() for v in BUCKET_LABELS["kk"].values()})
    return "kk" if kk else "ru"
