"""Booking business logic — slot generation, free slots, context formatting."""

import logging
from datetime import date, datetime, time, timedelta

import config
from integrations.repo import booking_repo
from utils import now_almaty, today_almaty, display_end_time

logger = logging.getLogger(__name__)

_WEEKDAY_RU = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]

_WEEKDAY_KZ = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]

_T = {
    "no_available_days":    {"ru": "Свободных слотов на ближайшие 7 дней нет.",
                             "kk": "Келесі 7 күнге бос уақыт жоқ."},
    "available_days":       {"ru": "Свободные окна на ближайшие 7 дней:",
                             "kk": "Келесі 7 күнге бос уақыттар:"},
    "field":                {"ru": "Поле",
                             "kk": "Алаң"},
    "no_bookings":          {"ru": "По этому номеру предстоящих броней не нашёл. Если вы оплатили или "
                                   "бронь оформлена на другой номер — позвоните администратору, он проверит.",
                             "kk": "Бұл нөмір бойынша алдағы бронь табылмады. Төлеген болсаңыз немесе "
                                   "бронь басқа нөмірге рәсімделсе — әкімшіге қоңырау шалыңыз, ол тексереді."},
    "my_bookings":          {"ru": "Ваши брони:",
                             "kk": "Сіздің брондарыңыз:"},
    "awaiting_consent":     {"ru": "📝 ожидает согласия с офертой",
                             "kk": "📝 офертаға келісім күтілуде"},
    "awaiting_payment":     {"ru": "⏳ ожидает оплату",
                             "kk": "⏳ төлем күтілуде"},
    "confirmed":            {"ru": "✅ оплачено",
                             "kk": "✅ төленді"},
    "players":              {"ru": "игроков",
                             "kk": "ойыншы"}
}


def _parse_time(t: str) -> time:
    return datetime.strptime(t, "%H:%M").time()


def _snap_up(t: time, step_minutes: int) -> time:
    """Round `t` up to the next multiple of `step_minutes` from midnight."""
    if step_minutes <= 0:
        return t
    total = t.hour * 60 + t.minute + (1 if t.second or t.microsecond else 0)
    snapped = ((total + step_minutes - 1) // step_minutes) * step_minutes
    snapped = min(snapped, 23 * 60 + 59)
    return time(snapped // 60, snapped % 60)


def get_week_range() -> tuple[date, date]:
    today = today_almaty()
    return today, today + timedelta(days=6)


# ---------------------------------------------------------------------------
# Slot generation
# ---------------------------------------------------------------------------

def generate_all_slots(week_start: date, week_end: date) -> list[dict]:
    """Generate every possible booking slot for the given date range."""
    open_time = _parse_time(config.BOOKING_OPEN_TIME)
    close_time = _parse_time(config.BOOKING_CLOSE_TIME)
    print("open_time", open_time)
    duration = timedelta(minutes=config.BOOKING_SLOT_DURATION)

    slots = []
    current_date = week_start
    while current_date <= week_end:
        current_dt = datetime.combine(current_date, open_time)
        close_dt = datetime.combine(current_date, close_time)
        while current_dt + duration <= close_dt:
            for field in config.BOOKING_FIELDS:
                slots.append({
                    "date": current_date,
                    "time_start": current_dt.time(),
                    "time_end": (current_dt + duration).time(),
                    "field": field["id"],
                    "format": field["format"],
                })
            current_dt += duration
        current_date += timedelta(days=1)
    return slots


def merge_time_intervals(intervals: list[tuple]) -> list[tuple]:
    """Merge overlapping or adjacent time intervals. Each interval is (start, end)."""
    if not intervals:
        return []
    sorted_intervals = sorted(intervals, key=lambda x: x[0])
    merged = [list(sorted_intervals[0])]
    for start, end in sorted_intervals[1:]:
        if start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(s, e) for s, e in merged]


def floor_time_to_30_minutes(t: time) -> str:
    hour = t.hour
    minute = 30
    if t.minute < 10:
        minute = 0
    elif t.minute > 50:
        minute = 0
        hour = (hour + 1) % 24

    return f"{hour:02d}:{minute:02d}"


def get_all_booked(week_start: date, week_end: date) -> list[dict]:
    """Booked slots from PostgreSQL (the single source of truth) for a date range."""
    return booking_repo.get_booked_slots(str(week_start), str(week_end))


def is_range_free(booked: list[dict], date_str: str, time_start: str, time_end: str, field_id: int) -> bool:
    """Return True if no existing booking overlaps [time_start, time_end) on the given field."""
    req_start = datetime.strptime(time_start, "%H:%M").time()
    req_end   = datetime.strptime(time_end,   "%H:%M").time()
    for b in booked:
        if str(b["date"]) != date_str or int(b["field"]) != int(field_id):
            continue
        b_start = datetime.strptime(str(b["time_start"])[:5], "%H:%M").time()
        b_end   = datetime.strptime(str(b["time_end"])[:5],   "%H:%M").time()
        if req_start < b_end and req_end > b_start:
            return False
    return True


# TRANSITIVE BOOKING: helpers for day-crossing ranges (e.g. 23:00→01:00)
def is_transitive_range_free(booked: list[dict], date_str: str, time_start: str, time_end: str, field_id: int) -> bool:
    """Check availability for a transitive (day-crossing) range.
    Splits into two checks: date/time_start→23:59 and date+1/00:00→time_end."""
    next_day = str(datetime.strptime(date_str, "%Y-%m-%d").date() + timedelta(days=1))
    if not is_range_free(booked, date_str, time_start, "23:59", field_id):
        return False
    if not is_range_free(booked, next_day, "00:00", time_end, field_id):
        return False
    return True


def check_range_free(booked: list[dict], date_str: str, time_start: str, time_end: str, field_id: int) -> bool:
    """Check if a range is free, automatically handling transitive (day-crossing) ranges.
    If time_start > time_end, delegates to is_transitive_range_free."""
    if time_start > time_end:
        return is_transitive_range_free(booked, date_str, time_start, time_end, field_id)
    return is_range_free(booked, date_str, time_start, time_end, field_id)


def get_free_windows() -> list[dict]:
    """
    Compute exact contiguous free time windows for the next 7 days.

    Subtracts all booked ranges from [open_time, close_time] directly,
    so any arbitrary start/end (e.g. 10:20–11:45) is shown accurately.
    Each returned dict: {date, time_start (time), time_end (time), field, format}
    """
    week_start, week_end = get_week_range()
    booked   = get_all_booked(week_start, week_end)
    open_t   = _parse_time(config.BOOKING_OPEN_TIME)
    close_t  = _parse_time(config.BOOKING_CLOSE_TIME)
    today    = today_almaty()
    now_time = now_almaty().time()

    result = []
    current = week_start
    while current <= week_end:
        for field_conf in config.BOOKING_FIELDS:
            field_id = field_conf["id"]

            # Bookings for this day/field, sorted by start time
            day_booked = sorted(
                [
                    b for b in booked
                    if str(b["date"]) == str(current) and int(b["field"]) == field_id
                ],
                key=lambda b: datetime.strptime(str(b["time_start"])[:5], "%H:%M").time(),
            )

            # For today, don't show time that has already passed. Snap up to the
            # next slot boundary so the LLM/UI never offers a non-aligned start
            # (e.g. 10:47 → 11:00 when slot duration is 60 min).
            if current == today:
                floor = max(open_t, _snap_up(now_time, config.BOOKING_SLOT_DURATION))
            else:
                floor = open_t
            cursor = floor

            for b in day_booked:
                b_start = datetime.strptime(str(b["time_start"])[:5], "%H:%M").time()
                b_end   = datetime.strptime(str(b["time_end"])[:5],   "%H:%M").time()
                if b_start > cursor:
                    result.append({
                        "date":       current,
                        "time_start": cursor,
                        "time_end":   b_start,
                        "field":      field_id,
                        "format":     field_conf["format"],
                    })
                if b_end > cursor:
                    cursor = b_end

            if cursor < close_t:
                result.append({
                    "date":       current,
                    "time_start": cursor,
                    "time_end":   close_t,
                    "field":      field_id,
                    "format":     field_conf["format"],
                })

        current += timedelta(days=1)
    return result


# ---------------------------------------------------------------------------
# Context formatting for LLM injection
# ---------------------------------------------------------------------------

def format_availability_context(free_windows: list[dict], lang: str = "ru") -> str:
    if not free_windows:
        return _T["no_available_days"][lang]

    WEEKDAYS = _WEEKDAY_KZ if lang == 'kk' else _WEEKDAY_RU

    # Group per individual field (not per format) so two fields of the same
    # format (e.g. two "5x5") are shown as separate lines. The line is labeled
    # by format only; the field id is tracked internally elsewhere.
    by_date: dict[date, dict] = {}
    for w in free_windows:
        by_date.setdefault(w["date"], {}) \
               .setdefault(w["field"], []) \
               .append(w)

    _DAY_SEPARATOR = "  ─────────────"
    day_blocks = []
    for d in sorted(by_date):
        day_label = f"{WEEKDAYS[d.weekday()]} {d.strftime('%d.%m')}"
        field_lines = []
        fields = by_date[d]
        for field_id in sorted(fields, key=lambda fid: (fields[fid][0]["format"], fid)):
            windows = fields[field_id]
            fmt = windows[0]["format"]
            intervals = [(w["time_start"], w["time_end"]) for w in windows]
            merged = merge_time_intervals(intervals)
            range_str = ", ".join(
                f"{s.strftime('%H:%M')}–{e.strftime('%H:%M')}" for s, e in merged
            )
            field_lines.append(f"    {fmt}: {range_str}")
        day_blocks.append(f"  {day_label}:\n" + "\n".join(field_lines))

    return _T["available_days"][lang] + "\n" + f"\n{_DAY_SEPARATOR}\n".join(day_blocks)


def _merge_transitive(bookings: list[dict]) -> list[dict]:
    """Merge transitive (midnight-crossing) booking pairs into single entries."""
    seen = set()
    merged = []
    by_gt = {}
    for b in bookings:
        gt = b.get("group_transition")
        if gt:
            by_gt.setdefault(gt, []).append(b)

    for b in bookings:
        gt = b.get("group_transition")
        if gt:
            if gt in seen:
                continue
            seen.add(gt)
            pair = by_gt[gt]
            if len(pair) == 2:
                first, second = sorted(pair, key=lambda x: (x["date"], x["time_start"]))
                m = dict(first)
                m["time_end"] = second["time_end"]
                m["price_total"] = float(first.get("price_total") or 0) + float(second.get("price_total") or 0)
                merged.append(m)
                continue
        merged.append(b)
    return merged


def format_user_booking_context(bookings: list[dict], lang: str = "ru") -> str:
    if not bookings:
        return _T["no_bookings"][lang]

    WEEKDAYS = _WEEKDAY_RU if lang == 'ru' else _WEEKDAY_KZ

    display = _merge_transitive(bookings)
    lines = [_T["my_bookings"][lang]]
    for b in display:
        d = b["date"] if isinstance(b["date"], date) else \
            datetime.strptime(str(b["date"]), "%Y-%m-%d").date()
        ts = str(b["time_start"])[:5]
        te = display_end_time(b["time_end"])  # show an end-of-day 23:59 as 00:00
        day_label = f"{WEEKDAYS[d.weekday()]} {d.strftime('%d.%m')}"
        status_str = _T.get(b.get("state", ""))[lang] if _T.get(b.get("state", "")) else b.get("state", "")
        price = f" | {int(b['price_total']):,} тг".replace(",", " ") if b.get("price_total") else ""
        lines.append(
            f"  {day_label} {ts}–{te} | {b['format']}{price} | {status_str}"
        )
    return "\n".join(lines)


def _to_time(value) -> time:
    """Accept a time object or an 'HH:MM[:SS]' string, return a time.

    Wider than _parse_time on purpose: free windows carry time objects, the LLM
    extractor hands over 'HH:MM' strings, and Postgres rows come back as
    'HH:MM:SS'. The [:5] slice is what absorbs the seconds.
    """
    if isinstance(value, time):
        return value
    return datetime.strptime(str(value)[:5], "%H:%M").time()


def _minutes(t: time) -> int:
    """Minutes since midnight — time objects don't support subtraction."""
    return t.hour * 60 + t.minute


def suggest_earlier_start(free_windows: list[dict], date_str: str, field_id: int,
                          time_start: str, time_end: str) -> tuple[str, str] | None:
    """Offer to move a request earlier when free time sits idle to its left.

    L is the gap between the start of the containing free window and the
    requested start. When L is worth acting on, the request is moved to
    window_start + BOOKING_PULL_BUFFER, keeping its duration:

        window 17:00-23:00, request 19:00-21:00 (L=120) -> ("17:30", "19:30")

    Returns None when there is nothing to offer: the range crosses midnight, it
    does not sit inside a single free window for this date/field, or L falls
    outside (BOOKING_PULL_MIN_L, BOOKING_PULL_MAX_L].

    Pure: no DB, no logging, no localization — callers pass free_windows in.
    """
    if time_start > time_end:  # TRANSITIVE BOOKING: day-crossing, leave alone
        return None

    req_start = _to_time(time_start)
    req_end = _to_time(time_end)

    for w in free_windows:
        # Windows carry a date object and an int field; callers may hold either
        # as a string, so normalise both sides before comparing.
        if str(w["date"]) != str(date_str) or int(w["field"]) != int(field_id):
            continue
        w_start, w_end = _to_time(w["time_start"]), _to_time(w["time_end"])
        if not (w_start <= req_start and req_end <= w_end):
            continue  # not this window — a request inside none of them isn't free

        pull = _minutes(req_start) - _minutes(w_start)
        if not (config.BOOKING_PULL_MIN_L < pull <= config.BOOKING_PULL_MAX_L):
            return None

        # Safe without bounds checks: BUFFER < MIN_L < pull, so the range only
        # ever moves left, keeping new_end below req_end and inside the window.
        new_start_total = _minutes(w_start) + config.BOOKING_PULL_BUFFER
        duration = _minutes(req_end) - _minutes(req_start)
        new_end_total = new_start_total + duration
        new_start = time(new_start_total // 60, new_start_total % 60)
        new_end = time(new_end_total // 60, new_end_total % 60)
        return new_start.strftime("%H:%M"), new_end.strftime("%H:%M")

    return None


def find_free_field(booked: list[dict], date_str: str, time_start: str, time_end: str, format_: str) -> int | None:
    """Return a free field id for the given date/time-range/format, or None if all are taken."""
    for f in config.BOOKING_FIELDS:
        if f["format"] == format_ and is_range_free(booked, date_str, time_start, time_end, f["id"]):
            return f["id"]
    return None
