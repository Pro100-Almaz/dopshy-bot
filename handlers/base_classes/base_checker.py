import config
from handlers.booking_buttons import (
    BUCKET_LABELS, bucket_windows, field_title, free_buckets, free_field_ids,
)
from handlers.base_classes.base_button import BaseButton
from handlers.base_classes.base_draft_handler import BaseDraftHandler
from handlers.payment.pricing import calculate_full_booking_price, fmt_price
from integrations import booking as booking_logic
from utils import display_end_time
from handlers.base_classes.base_asker import BaseAsker
from handlers.base_classes.base_format import BaseFormat


class BaseChecker:
    _YES_WORDS = {
        "да", "иә", "ия", "иа", "ok", "ок", "подтверждаю", "yes",
        "жарайды", "дұрыс", "дурыс", "растаймын", "👍",
    }

    _NO_WORDS = {
        "нет", "жоқ", "жок", "no", "отмена", "изменить",
        "өзгерт", "болмайды", "бастапқы", "бас тартамын",
    }

    def __init__(self, asker: BaseAsker, formatter: BaseFormat, buttons: BaseButton, draft_handler: BaseDraftHandler):
        self.asker = asker
        self.formatter = formatter
        self.buttons = buttons
        self.draft_handler = draft_handler

    def check_confirm_response(self, text: str) -> str | None:
        """Return 'yes', 'no', or None from the user's text."""
        lower = text.lower().strip()
        if any(w in lower for w in self._YES_WORDS):
            return "yes"
        if any(w in lower for w in self._NO_WORDS):
            return "no"
        return None

    def check_full_slot(self, data: dict) -> str:
        """Rule 4: date + time + field are all known."""
        lang = data.get("lang", "ru")
        date_str = data["date"]
        ts, te = data["time_start"], data["time_end"]
        te_disp = display_end_time(te)  # show an end-of-day 23:59 as 00:00 to the client
        field_id = int(data["field"])

        week_start, week_end = booking_logic.get_week_range()
        from datetime import timedelta
        extend = timedelta(days=1) if ts > te else timedelta(0)
        booked = booking_logic.get_all_booked(week_start, week_end + extend)

        field_conf = next(
            (f for f in config.BOOKING_FIELDS if f["id"] == field_id), {},
        )
        fmt = data.get("format") or field_conf.get("format", "?")

        if booking_logic.check_range_free(booked, date_str, ts, te, field_id):
            total = calculate_full_booking_price(fmt, date_str, ts, te)
            next_ask = self.asker.ask_next_priority(data)
            if not next_ask:
                return self.check_and_confirm(data)

            text = (
                    self.asker.localize(lang, "field_free",
                       fid=field_id, fmt=fmt,
                       date=self.formatter.fmt_date(date_str, lang), ts=ts, te=te_disp,
                       price=fmt_price(total))
                    + "\n\n" + next_ask
            )
            return self._offer_earlier_start(data, text, date_str, field_id, ts, te)

        free = booking_logic.get_free_windows()
        day_windows = [w for w in free if str(w["date"]) == date_str]
        alt_text = self.formatter.format_windows_by_field(day_windows, lang)

        return (
                self.asker.localize(lang, "field_taken",
                   fid=field_id, fmt=fmt,
                   date=self.formatter.fmt_date(date_str, lang), ts=ts, te=te_disp)
                + "\n\n" + self.asker.localize(lang, "alternatives") + "\n" + alt_text
        )

    def _offer_earlier_start(self, data: dict, text: str, date_str: str,
                             field_id: int, ts: str, te: str) -> str:
        """Append an earlier-start offer to `text`, or return `text` untouched.

        A booking that starts well after the field frees up leaves idle time to
        its left, so offer to move it to window_start + buffer once.

        Offered only while `players` is still missing, which is the first pass
        through check_full_slot — that caps the nudge at one per booking without
        storing any state. Accepting is self-suppressing: after the shift the
        gap is below BOOKING_PULL_MIN_L, so it can never fire again.

        NOTE: returns a button-payload JSON string when an offer is made and a
        plain string otherwise — the same mixed shape check_and_confirm returns.
        """
        if data.get("players") is not None:
            return text

        try:
            suggestion = booking_logic.suggest_earlier_start(
                booking_logic.get_free_windows(), date_str, field_id, ts, te,
            )
        except Exception:  # a suggestion must never break the flow it decorates
            return text
        if not suggestion:
            return text

        lang = data.get("lang", "ru")
        new_ts, new_te = suggestion
        return self.buttons.get_buttons(
            text + "\n\n" + self.asker.localize(lang, "earlier_hint", start=new_ts),
            [self.asker.localize(lang, "earlier_btn", start=new_ts, end=new_te)],
        )

    def check_date_only(self, data: dict) -> str:
        """Rule 1: show all free fields and their time ranges for the given date."""
        lang = data.get("lang", "ru")
        date_str = data["date"]
        free = booking_logic.get_free_windows()
        day_windows = [w for w in free if str(w["date"]) == date_str]

        if not day_windows:
            return (
                    self.asker.localize(lang, "no_slots_date", date=self.formatter.fmt_date(date_str, lang))
                    + "\n\n" + self.formatter.format_available_dates(free, lang)
            )

        field_ids = free_field_ids(day_windows, date_str)
        if data.get("format"):  # a typed size ("5x5 завтра") limits the choice to that size
            fmt_ids = {f["id"] for f in config.BOOKING_FIELDS if f["format"] == data["format"]}
            field_ids = [i for i in field_ids if i in fmt_ids]
            if not field_ids:
                return (
                    self.asker.localize(lang, "field_booked_date", fmt=data["format"],
                                        date=self.formatter.fmt_date(date_str, lang))
                    + "\n\n" + self.asker.localize(lang, "other_options") + "\n"
                    + self.formatter.format_windows_by_field(day_windows, lang)
                )
        if len(field_ids) == 1:
            f = next(f for f in config.BOOKING_FIELDS if f["id"] == field_ids[0])
            data["field"], data["format"] = f["id"], f["format"]
            if data.get("booking_id"):
                self.draft_handler.update_draft_in_db(data["booking_id"], data)
            return self.check_date_and_field(data)
        if 2 <= len(field_ids) <= 3:
            return self.buttons.get_buttons(
                self.asker.localize(lang, "ask_field_buttons", date=self.formatter.fmt_date(date_str, lang)),
                [field_title(f, lang) for f in field_ids],
            )
        return (
            self.asker.localize(lang, "ask_time_polite", date=self.formatter.fmt_date(date_str, lang))
        )

    def check_time_range_only(self, data: dict) -> str:
        """Rule 2: show available dates and fields for the given time interval."""
        lang = data.get("lang", "ru")
        ts, te = data["time_start"], data["time_end"]
        te_disp = display_end_time(te)  # show an end-of-day 23:59 as 00:00 to the client

        week_start, week_end = booking_logic.get_week_range()
        from datetime import timedelta
        extend = timedelta(days=1) if ts > te else timedelta(0)
        booked = booking_logic.get_all_booked(week_start, week_end + extend)
        free = booking_logic.get_free_windows()
        dates = sorted({str(w["date"]) for w in free})

        available: list[dict] = []
        for d in dates:
            free_fields = [
                f for f in config.BOOKING_FIELDS
                if booking_logic.check_range_free(booked, d, ts, te, f["id"])
            ]
            if free_fields:
                available.append({"date": d, "fields": free_fields})

        if not available:
            return self.asker.localize(lang, "no_fields_time", ts=ts, te=te_disp)

        return (self.asker.localize(lang, "time_available", ts=ts, te=te_disp)
                 + "\n\n" + self.asker.localize(lang, "which_date"))

    def check_date_and_field(self, data: dict) -> str:
        """Date + field known, time unknown. Show free time ranges."""
        lang = data.get("lang", "ru")
        date_str = data["date"]
        field_id = int(data["field"])
        free = booking_logic.get_free_windows()

        field_conf = next(
            (f for f in config.BOOKING_FIELDS if f["id"] == field_id), {},
        )
        fmt = field_conf.get("format", "?")

        windows = [w for w in free if str(w["date"]) == date_str and w["field"] == field_id]
        buckets = free_buckets(windows, date_str, field_id)

        if not buckets:
            day_windows = [w for w in free if str(w["date"]) == date_str]
            alt_text = self.formatter.format_windows_by_field(day_windows, lang)
            return (
                    self.asker.localize(lang, "field_booked_date",
                       fid=field_id, fmt=fmt,
                       date=self.formatter.fmt_date(date_str, lang))
                    + "\n\n" + self.asker.localize(lang, "other_options") + "\n" + alt_text
            )

        labels = BUCKET_LABELS.get(lang, BUCKET_LABELS["ru"])
        if len(buckets) >= 2:
            return self.buttons.get_buttons(
                self.asker.localize(lang, "ask_bucket", date=self.formatter.fmt_date(date_str, lang),
                                    fid=field_id, fmt=fmt),
                [labels[b] for b in buckets],
            )
        spans = bucket_windows(windows, date_str, field_id, buckets[0])
        times = ", ".join(f"{s}–{display_end_time(e)}" for s, e in spans)
        header = self.asker.localize(lang, "ask_bucket", date=self.formatter.fmt_date(date_str, lang),
                                     fid=field_id, fmt=fmt).split("\n")[0]  # date + field, no question
        return (header + "\n" + self.asker.localize(lang, "bucket_windows", bucket=labels[buckets[0]], times=times)
                + "\n\n" + self.asker.localize(lang, "ask_time"))

    def check_field_only(self, data: dict) -> str:
        """Rule 3: show available dates and time ranges for the given format."""
        lang = data.get("lang", "ru")
        field_id = int(data["field"])
        free = booking_logic.get_free_windows()

        field_conf = next(
            (f for f in config.BOOKING_FIELDS if f["id"] == field_id), {},
        )
        fmt = field_conf.get("format", "?")

        matching_ids = {f["id"] for f in config.BOOKING_FIELDS if f["format"] == fmt}
        field_windows = [w for w in free if w["field"] in matching_ids]

        if not field_windows:
            return self.asker.localize(lang, "field_full_week", fid=field_id, fmt=fmt)

        return (self.asker.localize(lang, "field_slots", fid=field_id, fmt=fmt)
                + "\n" + self.asker.localize(lang, "which_date"))

    def check_date_and_time(self, data: dict) -> str:
        """Rule 5: date + time are known but field is not. Show available fields."""
        lang = data.get("lang", "ru")
        date_str = data["date"]
        ts, te = data["time_start"], data["time_end"]
        te_disp = display_end_time(te)  # show an end-of-day 23:59 as 00:00 to the client

        week_start, week_end = booking_logic.get_week_range()
        from datetime import timedelta
        extend = timedelta(days=1) if ts > te else timedelta(0)
        booked = booking_logic.get_all_booked(week_start, week_end + extend)

        candidates = config.BOOKING_FIELDS
        if data.get("format"):
            candidates = [
                f for f in candidates if f["format"] == data["format"]
            ]

        free_fields = [
            f for f in candidates
            if booking_logic.check_range_free(booked, date_str, ts, te, f["id"])
        ]

        if not free_fields:
            free = booking_logic.get_free_windows()
            day_windows = [w for w in free if str(w["date"]) == date_str]
            alt_text = self.formatter.format_windows_by_field(day_windows, lang)
            return (
                    self.asker.localize(lang, "no_free_fields_slot",
                       date=self.formatter.fmt_date(date_str, lang), ts=ts, te=te_disp)
                    + "\n\n" + self.asker.localize(lang, "available_time") + "\n" + alt_text
            )

        # Auto-select if only one format is available
        free_formats = sorted({f["format"] for f in free_fields})
        if len(free_formats) == 1:
            f = free_fields[0]
            data["field"] = f["id"]
            data["format"] = f["format"]
            self.draft_handler.update_draft_in_db(data.get("booking_id"), data)

            next_ask = self.asker.ask_next_priority(data)
            if not next_ask:
                return self.check_and_confirm(data)

            return (
                    self.asker.localize(lang, "field_auto",
                       fid=f["id"], fmt=f["format"],
                       date=self.formatter.fmt_date(date_str, lang), ts=ts, te=te_disp,
                       price=fmt_price(calculate_full_booking_price(
                           f["format"], date_str, ts, te)))
                    + "\n\n" + next_ask
            )

        # Multiple formats — let user pick by size
        btn_text = self.asker.localize(lang, "choose_field",
                      date=self.formatter.fmt_date(date_str, lang), ts=ts, te=te_disp)
        return self.buttons.get_buttons(btn_text, free_formats)

    def check_and_confirm(self, data: dict) -> str:
        """
        All 6 fields present. Verify the slot is still free,
        then show the confirmation prompt.
        """
        lang = data.get("lang", "ru")
        date_str = data["date"]
        ts, te = data["time_start"], data["time_end"]
        te_disp = display_end_time(te)  # show an end-of-day 23:59 as 00:00 to the client
        field_id = int(data["field"])

        week_start, week_end = booking_logic.get_week_range()
        from datetime import timedelta
        extend = timedelta(days=1) if ts > te else timedelta(0)
        booked = booking_logic.get_all_booked(week_start, week_end + extend)

        field_conf = next(
            (f for f in config.BOOKING_FIELDS if f["id"] == field_id), {},
        )
        fmt = data.get("format") or field_conf.get("format", "?")

        if not booking_logic.check_range_free(booked, date_str, ts, te, field_id):
            free = booking_logic.get_free_windows()
            day_windows = [w for w in free if str(w["date"]) == date_str]
            alt_text = self.formatter.format_windows_by_field(day_windows, lang)
            return (
                    self.asker.localize(lang, "slot_taken_confirm",
                       fid=field_id, fmt=fmt,
                       date=self.formatter.fmt_date(date_str, lang), ts=ts, te=te_disp)
                    + "\n\n" + self.asker.localize(lang, "alternatives") + "\n" + alt_text
            )

        total = calculate_full_booking_price(fmt, date_str, ts, te)
        summary = (
            f"{self.asker.localize(lang, 'confirm_header')}\n"
            f"📅 {self.formatter.fmt_date(date_str, lang)}\n"
            f"⏰ {ts}–{te_disp}\n"
            f"⚽ {fmt}\n"
            f"👤 {data['customer_name']}\n"
            f"💰 {fmt_price(total)}\n\n"
            f"{self.asker.localize(lang, 'confirm_question')}"
        )
        return self.buttons.get_buttons(summary, [
            self.asker.localize(lang, "confirm_btn"),
            self.asker.localize(lang, "cancel_btn"),
        ])
