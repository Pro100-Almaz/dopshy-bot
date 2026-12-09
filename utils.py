"""Shared utility helpers for the Dopshy bot."""

from datetime import date, datetime, time, timedelta
import re
from zoneinfo import ZoneInfo


import config


def now_almaty() -> datetime:
    """Return the current tz-aware datetime in config.BOOKING_TIMEZONE."""
    return datetime.now(tz=ZoneInfo(config.BOOKING_TIMEZONE))


def today_almaty() -> date:
    """Return the current date in config.BOOKING_TIMEZONE."""
    return now_almaty().date()


# A weekday written by a customer is business data, not something the LLM
# needs to guess.  Keep the patterns here so arena bookings, academy trials,
# and step-by-step sessions all use the same RU/KK vocabulary.
_WEEKDAY_PATTERNS = {
    0: re.compile(r"\b(?:пн|понедельник\w*|дс|д[үу]йсенб[іи]\w*)\b", re.IGNORECASE),
    1: re.compile(r"\b(?:вт|вторник\w*|сс|сейсенб[іи]\w*)\b", re.IGNORECASE),
    2: re.compile(r"\b(?:ср|сред[аеоуы]\w*|с[әа]рсенб[іи]\w*)\b", re.IGNORECASE),
    3: re.compile(r"\b(?:чт|четверг\w*|бс|бейсенб[іи]\w*)\b", re.IGNORECASE),
    4: re.compile(r"\b(?:пт|пят|пятниц\w*|жм|ж[ұу]ма\w*)\b", re.IGNORECASE),
    5: re.compile(r"\b(?:сб|суб|суббот\w*|сенб[іи]\w*)\b", re.IGNORECASE),
    6: re.compile(r"\b(?:вс|воскр|воскресень\w*|жс|жексенб[іи]\w*)\b", re.IGNORECASE),
}


def parse_weekdays(text: str) -> list[int]:
    """Return unique weekdays named in Russian or Kazakh text (Monday=0).

    Both full names and common short forms are supported, including Kazakh
    written without its specific letters. Word boundaries keep aliases such
    as ``ср`` and ``жм`` from matching inside unrelated words.
    """
    value = text or ""
    return [day for day, pattern in _WEEKDAY_PATTERNS.items() if pattern.search(value)]


# «Бүгін сабақ бар ма?» names a day without its weekday. «послезавтра» and
# «бүрсігүні» are not here: "tomorrow" must not match inside them.
_TODAY_RE = re.compile(r"\b(?:сегодня|бүгін\w*|бугин\w*)\b", re.IGNORECASE)
_TOMORROW_RE = re.compile(r"\b(?:завтра|ертең\w*|ертен\w*)\b", re.IGNORECASE)


def parse_relative_weekdays(text: str, today: date | None = None) -> list[int]:
    """Weekdays of «сегодня/бүгін» and «завтра/ертең» named in the text."""
    base = today or today_almaty()
    value = text or ""
    days = []
    if _TODAY_RE.search(value):
        days.append(base.weekday())
    if _TOMORROW_RE.search(value):
        days.append((base + timedelta(days=1)).weekday())
    return days


def closest_weekday_date(weekday: int, today: date | None = None) -> date:
    """Return the closest occurrence of ``weekday``, including today.

    ``weekday`` follows :meth:`datetime.date.weekday` (Monday=0, Sunday=6).
    There is no need to build and scan a seven-day list: modulo arithmetic
    gives the required offset directly.
    """
    if not 0 <= weekday <= 6:
        raise ValueError("weekday must be between 0 (Monday) and 6 (Sunday)")
    base = today or today_almaty()
    return base + timedelta(days=(weekday - base.weekday()) % 7)


def closest_named_weekday_date(text: str, today: date | None = None) -> date | None:
    """Resolve a single named weekday in ``text`` to its closest date.

    Multiple different weekdays are intentionally left unresolved because a
    single booking/trial date cannot represent all of them.
    """
    weekdays = parse_weekdays(text)
    if len(weekdays) != 1:
        return None
    return closest_weekday_date(weekdays[0], today=today)


_END_OF_DAY = ("23:59", "24:00")


def normalize_end_time(time_start: str, time_end: str) -> str:
    """Normalize an end-of-day end-time to the stored 23:59 sentinel.

    A booking ending at 00:00 or 24:00 means "until the end of the day", not a
    day-crossing (transitive) range, so it should be stored as a single
    booking. Return 23:59 in that case. "24:00" is the explicit end-of-day
    marker the manager frontend sends and is always end-of-day (even for a
    full-day 00:00-24:00 slot). A true zero-duration 00:00-00:00 range (start
    is also midnight) is left untouched so the caller can reject it as invalid.
    """
    ts, te = str(time_start)[:5], str(time_end)[:5]
    if te == "24:00":
        return "23:59"
    if te == "00:00" and ts != "00:00":
        return "23:59"
    return te


def display_end_time(time_end) -> str:
    """Show an end-of-day end time to users as 00:00.

    A booking that runs to the end of the day is stored as 23:59 (or the
    transitive first-half boundary 23:59:59, which floors to 24:00). Display
    that as 00:00, which reads as midnight on the sheet and in WhatsApp.
    """
    te = str(time_end)[:5]
    return "00:00" if te in _END_OF_DAY else te


def is_valid_time_str(value) -> bool:
    """True if value is a real 24-hour time in HH:MM form.

    Accepts 00:00–23:59 and the end-of-day marker 24:00. Rejects impossible
    values the LLM extractor may emit, e.g. "24:30", "25:00", "18:70", so
    downstream datetime parsing never raises.
    """
    if not value:
        return False
    s = str(value)[:5]
    if s == "24:00":
        return True
    try:
        datetime.strptime(s, "%H:%M")
    except (ValueError, TypeError):
        return False
    return True


def is_valid_date_str(value) -> bool:
    """True if value is a real calendar date in YYYY-MM-DD form.

    Rejects impossible values the LLM extractor may emit, e.g. "2026-13-40",
    "2026-02-30", so downstream date parsing never raises.
    """
    if not value:
        return False
    try:
        date.fromisoformat(str(value))
    except (ValueError, TypeError):
        return False
    return True


def parse_player_count(value) -> int | None:
    """Return a positive int player count, or None if value isn't a valid one.

    Guards against the extractor emitting a non-integer (e.g. "много", 3.5,
    "10 человек") where int() would otherwise raise. Invalid input becomes
    None rather than being coerced.
    """
    if value is None:
        return None
    try:
        n = int(str(value).strip())
    except (ValueError, TypeError):
        return None
    return n if n > 0 else None


def round_time_to_half_hour(value) -> str:
    """Round a HH:MM time string to the nearest half hour (:00 or :30).

    Manager-entered times like "13:07" become "13:00", "13:20" becomes
    "13:30" (exactly 15 minutes past rounds up). The 24:00 end-of-day
    marker, and any value that isn't a real HH:MM time, are returned
    unchanged rather than raising.
    """
    s = str(value)[:5]
    if s == "24:00":
        return s
    try:
        t = datetime.strptime(s, "%H:%M")
    except (ValueError, TypeError):
        return s
    total_minutes = t.hour * 60 + t.minute
    remainder = total_minutes % 30
    rounded = total_minutes - remainder if remainder < 15 else total_minutes - remainder + 30
    if rounded >= 1440:
        return "24:00"
    return f"{rounded // 60:02d}:{rounded % 60:02d}"


def is_past_booking_time(date_str: str, time_start_str: str | None = None) -> bool:
    """True if the booking date (+ optional start time) has already passed in BOOKING_TIMEZONE."""
    now = now_almaty()
    try:
        booking_date = date.fromisoformat(str(date_str))
    except (ValueError, TypeError):
        return False
    if booking_date < now.date():
        return True
    if booking_date == now.date() and time_start_str:
        try:
            ts = datetime.strptime(str(time_start_str)[:5], "%H:%M").time()
        except (ValueError, TypeError):
            return False
        if ts <= now.time():
            return True
    return False


NIGHT_CUTOFF = time(6, 0)


def resolve_booking_times(
    date_str: str | None,
    time_start: str | None,
    time_end: str | None,
    duration_minutes: int | None,
    now: datetime,
) -> tuple[str | None, str | None, str | None]:
    """Fill a missing end/start from a stated duration, and move a past
    'tonight' start (before NIGHT_CUTOFF, said in the evening) to tomorrow."""
    d = duration_minutes if isinstance(duration_minutes, int) and 30 <= duration_minutes <= 720 else None

    def fmt(mins: int) -> str:
        mins %= 1440
        return f"{mins // 60:02d}:{mins % 60:02d}"

    def parse(t: str) -> int:
        h, m = t.split(":")
        return int(h) * 60 + int(m)

    if d:
        if time_start and not time_end:
            time_end = fmt(parse(time_start) + d)
        elif time_end and not time_start:
            time_start = fmt(parse(time_end) - d)

    if date_str and time_start and date_str == now.date().isoformat():
        ts = datetime.strptime(time_start[:5], "%H:%M").time()
        if ts < NIGHT_CUTOFF and ts <= now.time() and now.time() >= NIGHT_CUTOFF:
            date_str = (now.date() + timedelta(days=1)).isoformat()

    return date_str, time_start, time_end


def ampm_candidates(
    date_str: str | None, time_start: str | None, time_end: str | None, now: datetime,
) -> list[tuple[str, str | None]]:
    """Morning/evening readings of a 1–11 start hour that are still in the future.

    The end moves with the start (same +12h, modulo 24h). Each reading goes
    through resolve_booking_times (night rule) and normalize_end_time
    (end-of-day rule) exactly as the booking flow would store it.
    """
    if not date_str or not time_start:
        return []
    hour = int(time_start[:2])
    if not 1 <= hour <= 11:
        return []  # a bare 12 is noon; «12 ночи» carries a night marker

    def shift(t: str, by: int) -> str:
        return f"{(int(t[:2]) + by) % 24:02d}{t[2:5]}"

    out = []
    for by in (0, 12):
        ts, te = shift(time_start, by), time_end and shift(time_end, by)
        d, ts, te = resolve_booking_times(date_str, ts, te, None, now)
        if te:
            te = normalize_end_time(ts, te)
        if datetime.fromisoformat(f"{d}T{ts}").replace(tzinfo=now.tzinfo) > now:
            out.append((ts, te))
    return out
