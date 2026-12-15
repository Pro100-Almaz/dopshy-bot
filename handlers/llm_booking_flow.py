"""
Non-deterministic LLM-driven booking flow.

Unlike the step-by-step BookingStepHandler (booking_session.py), this flow:
- Accepts booking data in any order (no fixed step sequence)
- Uses LLM to extract intent + booking params from natural language
- Creates or continues a draft booking based on whatever data is available
- Checks availability depending on which combination of fields is present
- Returns single-language responses based on LLM-detected lang (ru/kk)

Continuing a booking is identified by phone + state='draft' in the bookings table —
no booking_sessions row is needed, avoiding the step-ordering bugs that a sequential
state machine would cause when data arrives out of order.

Seven checking rules (see _evaluate_and_respond):
  1. date only            → free fields and time ranges for that date
  2. time_start+time_end  → available dates and fields for that interval
  3. field only           → dates and time ranges for that field
  4. date+time+field      → is this specific slot free?
  5. date+time            → which fields are available?
  6. one of start/end     → ask for the missing one (echoing the known one)
  7. name / players       → basic validation
"""

import logging
import re
import uuid

from datetime import datetime, timedelta

import config
from chat.conversation import clear_history
from handlers.payment.pricing import calculate_full_booking_price, fmt_price
from handlers.base_classes.base_asker import BaseAsker
from handlers.base_classes.base_button import BaseButton
from handlers.base_classes.base_checker import BaseChecker
from handlers.base_classes.base_draft_handler import BaseDraftHandler
from handlers.base_classes.base_format import BaseFormat
from handlers.base_classes.base_helper import BaseHelper
from integrations import consent_flow
from integrations import booking as booking_logic
from integrations import booking_service
from integrations import platform_prefill
from integrations import test_context
from integrations.booking import floor_time_to_30_minutes
from integrations.repo import booking_repo, postgres
from integrations.sheets.booking_sheets import refresh_all_bookings, refresh_week_sheet
from utils import (
    ampm_candidates,
    display_end_time,
    is_past_booking_time,
    is_valid_date_str,
    is_valid_time_str,
    normalize_end_time,
    now_almaty,
    parse_player_count,
    resolve_booking_times,
    today_almaty,
)
from handlers.booking_buttons import (
    BUCKET_LABELS,
    bucket_windows,
    date_buttons,
    parse_bucket_tap,
    parse_date_tap,
)


logger = logging.getLogger(__name__)


T = {
    "ask_date":             {"ru": "📅 На какую дату хотите забронировать?",
                             "kk": "📅 Қай күнге брондағыңыз келеді?"},
    "ask_time":             {"ru": "⏰ Укажите время (напр. *18:00 - 20:00* или *в 18:00 на 2 часа*)",
                             "kk": "⏰ Уақытты жазыңыз (мыс. *18:00 - 20:00* немесе *18:00-де 2 сағатқа*)"},
    "ask_field":            {"ru": "⚽ Выберите размер поля:",
                             "kk": "⚽ Алаң өлшемін таңдаңыз:"},
    "ask_players":          {"ru": "👥 Сколько игроков будет?",
                             "kk": "👥 Қанша ойыншы болады?"},
    "ask_name":             {"ru": "👤 Укажите ваше имя:",
                             "kk": "👤 Атыңызды жазыңыз:"},
    "no_slots_7d":          {"ru": "Нет свободных слотов на ближайшие 7 дней.",
                             "kk": "Жақын 7 күнде бос слот жоқ."},
    "no_slots_date":        {"ru": "На {date} нет свободных слотов.\nВыберите другую дату.",
                             "kk": "{date} күнінде бос слот жоқ.\nБасқа күнді таңдаңыз."},
    "ask_time_polite":      {"ru": "📅Дата выбрана: {date}.\nНа какое время хотите бронировать?",
                             "kk": "📅{date} күні таңдалды.\nҚай уақытқа броньдағыңыз келеді?"},
    "available_dates":      {"ru": "Доступные даты:",
                             "kk": "Қолжетімді күндер:"},
    "slots_header":         {"ru": "📅 {date} — свободные слоты:",
                             "kk": "📅 {date} — бос слоттар:"},
    "write_time":           {"ru": "⏰ Укажите время (напр. *18:00 - 20:00* или *в 18:00 на 2 часа*)",
                             "kk": "⏰ Уақытты жазыңыз (мыс. *18:00 - 20:00* немесе *18:00-де 2 сағатқа*)"},
    "ask_ampm":             {"ru": "⏰ Уточните, пожалуйста: утро или вечер?",
                             "kk": "⏰ Нақтылаңызшы: таңертең бе, әлде кешке ме?"},
    "ask_end_time":         {"ru": "⏰ Начало в {ts}. До скольки или на сколько часов бронируем?\nНапр.: *до 21:00* или *на 2 часа*",
                             "kk": "⏰ Басталуы {ts}. Қай уақытқа дейін немесе неше сағатқа брондаймыз?\nМыс.: *21:00-ге дейін* немесе *2 сағатқа*"},
    "ask_start_time":       {"ru": "⏰ До {te}. Во сколько начало?",
                             "kk": "⏰ {te}-ге дейін. Нешеде басталады?"},
    "time_equal":           {"ru": "Время окончания должно быть позже начала.\nНапр.: *18:00 - 20:00*",
                             "kk": "Аяқталу уақыты басталудан кейін болуы керек.\nМыс.: *18:00 - 20:00*"},
    "format_not_found":     {"ru": "Формат \"{fmt}\" не найден. Доступные: {available}",
                             "kk": "\"{fmt}\" форматы табылмады. Қолжетімді: {available}"},
    "field_not_found":      {"ru": "Формат не найден. Доступные размеры:",
                             "kk": "Формат табылмады. Қолжетімді өлшемдер:"},
    "players_invalid":      {"ru": "Игроков должно быть > 0.",
                             "kk": "Ойыншылар саны 0-ден көп болуы керек."},
    "players_overflow":     {"ru": f"Макс. количество игроков: {config.MAX_PLAYERS}",
                             "kk": f"Макс. ойыншы саны: {config.MAX_PLAYERS}"},
    "field_free":           {"ru": "✅ {fmt} свободно\n{date} {ts}–{te}!\n💰 {price}",
                             "kk": "✅ {fmt} бос\n{date} {ts}–{te}!\n💰 {price}"},
    "field_taken":          {"ru": "❌ {fmt} занято {date} {ts}–{te}.",
                             "kk": "❌ {fmt} бос емес {date} {ts}–{te}."},
    "alternatives":         {"ru": "Доступные варианты:",
                             "kk": "Бос нұсқалар:"},
    "earlier_hint":         {"ru": "Кстати, поле свободно уже с {start} — можно начать пораньше 🙂",
                             "kk": "Айтпақшы, алаң {start}-ден бастап бос — ертерек бастауға болады 🙂"},
    # Button titles are capped at 20 chars by WhatsApp; both forms are 18.
    # The accept path parses both times straight out of this title, so they
    # must stay in it verbatim.
    "earlier_btn":          {"ru": "Начать {start}–{end}",
                             "kk": "{start}–{end} бастау"},
    "no_free_fields_slot":  {"ru": "Нет свободных полей {date} {ts}–{te}.",
                             "kk": "{date} {ts}–{te} бос алаң жоқ."},
    "available_time":       {"ru": "Доступное время:",
                             "kk": "Бос уақыт:"},
    "field_auto":           {"ru": "✅ {fmt} свободно {date} {ts}–{te}!\n💰 {price}",
                             "kk": "✅ {fmt} бос {date} {ts}–{te}!\n💰 {price}"},
    "choose_field":         {"ru": "📅 {date}, {ts}–{te}\n\n⚽ Выберите размер поля:",
                             "kk": "📅 {date}, {ts}–{te}\n\n⚽ Алаң өлшемін таңдаңыз:"},
    "time_available":       {"ru": "⏰ {ts}–{te} — доступно",
                             "kk": "⏰ {ts}–{te} — қолжетімді"},
    "no_fields_time":       {"ru": "На {ts}–{te} нет свободных полей.\nПопробуйте другое время.",
                             "kk": "{ts}–{te} аралығында бос алаң жоқ.\nБасқа уақыт көріңіз."},
    "which_date":           {"ru": "📅 На какую дату хотите бронировать?",
                             "kk": "📅 Қай күнге брондағыңыз келеді?"},
    "field_booked_date":    {"ru": "{fmt} занято {date}.",
                             "kk": "{fmt} {date} бос емес."},
    "other_options":        {"ru": "Другие варианты:",
                             "kk": "Басқа нұсқалар:"},
    "field_schedule":       {"ru": "⚽ {fmt}, {date}\nСвободное время: {times}",
                             "kk": "⚽ {fmt}, {date}\nБос уақыт: {times}"},
    "field_full_week":      {"ru": "{fmt} занято в ближайшие 7 дней.",
                             "kk": "{fmt} жақын 7 күнде бос емес."},
    "field_slots":          {"ru": "⚽ Давайте забронируем поле {fmt}!",
                             "kk": "⚽ {fmt} алаңын борндайық!"},
    "confirm_header":       {"ru": "📋 Детали брони:",
                             "kk": "📋 Брондау деректері:"},
    "confirm_question":     {"ru": "Подтвердить?",
                             "kk": "Растайсыз ба?"},
    "confirm_btn":          {"ru": "Подтверждаю✅",
                             "kk": "Растаймын✅"},
    "cancel_btn":           {"ru": "Отмена❌",
                             "kk": "Бас тартамын❌"},
    "slot_taken":           {"ru": "Этот слот заняли. Выберите другой.",
                             "kk": "Бұл слот алынды. Басқасын таңдаңыз."},
    "error":                {"ru": "Ошибка. Попробуйте ещё раз.",
                             "kk": "Қате. Қайталап көріңіз."},
    "slot_taken_confirm":   {"ru": "❌ {fmt} {date} {ts}–{te} занято.",
                             "kk": "❌ {fmt} {date} {ts}–{te} бос емес."},
    "booking_done":         {"ru": ("📋 Бронь оформлена!\n\n"
                                    "📅 {date}\n"
                                    "⏰ {ts}–{te}\n"
                                    "⚽ {fmt}\n"
                                    "👤 Имя: {name}\n"
                                    "💰 {price}\n\n"
                                    "Оплатите аванс на сумму не менее 10тысяч тг:\n{pay_url}\n"
                                    "💳 По желанию вы можете оплатить полную сумму сразу.\n"
                                    "⚠️ 20 мин без оплаты — бронь отменится."),
                             "kk": ("📋 Брондау тіркелді!\n\n"
                                    "📅 {date}\n"
                                    "⏰ {ts}–{te}\n"
                                    "⚽ {fmt}\n"
                                    "👤 Аты: {name}\n"
                                    "💰 {price}\n\n"
                                    "Аванс ретінде кемінде 10мың тг төлем жасаңыз:\n{pay_url}\n"
                                    "💳 Қаласаңыз толық соманы бірден төлей аласыз.\n"
                                    "⚠️ 20 мин төлемсіз — брондау жойылады.")},
    "cancelled":            {"ru": "Бронь отменена. Напишите, если что! 🙂",
                             "kk": "Брондау тоқтатылды. Қаласаңыз жазыңыз! 🙂"},
    "general_header":       {"ru": "Давайте забронируем! Свободные слоты:",
                             "kk": "Брондайық! Бос слоттар:"},
    "general_prompt":       {"ru": "Укажите дату, время или поле.",
                             "kk": "Күнді, уақытты немесе алаңды жазыңыз."},
    "no_slots_empty":       {"ru": "  (нет свободных слотов)",
                             "kk": "  (бос слот жоқ)"},
    "time_in_past":         {"ru": "⏰ Это время уже прошло. Укажите будущее время.",
                             "kk": "⏰ Бұл уақыт өтіп кетті. Болашақ уақытты жазыңыз."},
    "field_label":          {"ru": "Поле",
                             "kk": "Алаң"},
    "ask_date_buttons":     {"ru": "📅 На какую дату? Выберите или напишите другую дату (напр. *20.12*)",
                             "kk": "📅 Қай күнге? Таңдаңыз немесе басқа күнді жазыңыз (мыс. *20.12*)"},
    "ask_field_buttons":    {"ru": "📅 {date}\n⚽ Выберите поле:",
                             "kk": "📅 {date}\n⚽ Алаңды таңдаңыз:"},
    "ask_bucket":           {"ru": "📅 {date}, Поле {fid} ({fmt})\n⏰ Когда удобно?",
                             "kk": "📅 {date}, Алаң {fid} ({fmt})\n⏰ Қашан ыңғайлы?"},
    "bucket_windows":       {"ru": "Свободно ({bucket}): {times}",
                             "kk": "Бос ({bucket}): {times}"},

}


_FIELD_BTN_RE = re.compile(r'(?:Поле|Алаң)\s*(\d+)\s*\((\S+)\)')
# A duration word in the user's message (hour / Kazakh сағат, also typed без ғ / half).
_DURATION_MARKER_RE = re.compile(r"\b(час|са[ғг]ат|полтора|жарым)", re.IGNORECASE)
# Earlier-start button reply: "Начать 17:30–19:30" (ru) / "17:30–19:30 бастау" (kk).
# The verb sits on opposite sides in the two languages, hence the alternation —
# it leaves four groups with only two filled, so callers take the non-empty ones.
# The dash class covers en dash (what the T strings actually use), em dash and
# hyphen, so an edit to the button title cannot silently stop this matching.
_EARLIER_BTN_RE = re.compile(
    r'(?:Начать)\s*(\d{1,2}:\d{2})\s*[–—-]\s*(\d{1,2}:\d{2})'
    r'|(\d{1,2}:\d{2})\s*[–—-]\s*(\d{1,2}:\d{2})\s*бастау',
    re.IGNORECASE,
)
_FORMAT_BTN_RE = re.compile(r'\b(\d+x\d+)\b')


class LlmBookingFlowHandler:
    """
    LLM-driven booking handler.

    Main entry point: handle().
    Called from message_handler when a booking-related message is detected or
    when an existing draft (phone + state='draft') needs continuation.
    """

    BOT_NAME = "dopsy_bot"
    # (cta_url json, text note) set by _with_platform_link; sent by the caller before the reply
    pending_link: tuple[str, str] | None = None

    asker = BaseAsker(T)
    draft_handler = BaseDraftHandler(BOT_NAME)
    formatter = BaseFormat(asker)
    helper = BaseHelper()
    buttons = BaseButton()
    checker = BaseChecker(asker, formatter, buttons, draft_handler, )

    def _apply_button_taps(self, data: dict, user_message: str) -> bool:
        """Apply date / field / format button taps to `data`.

        Returns True when an exact field was tapped (the caller must not
        re-resolve the field from its format).
        """
        tapped_date = parse_date_tap(user_message, today_almaty())
        if tapped_date:
            data["date"] = tapped_date

        field_btn = _FIELD_BTN_RE.search(user_message)
        if field_btn:
            fid, fmt = int(field_btn.group(1)), field_btn.group(2)
            if any(f["id"] == fid and f["format"] == fmt for f in config.BOOKING_FIELDS):
                data["field"], data["format"] = fid, fmt
                return True

        fmt_btn = _FORMAT_BTN_RE.search(user_message)
        if fmt_btn and any(f["format"] == fmt_btn.group(1) for f in config.BOOKING_FIELDS):
            data["format"] = fmt_btn.group(1)
            data["field"] = self._resolve_field_id(data["format"], data)
        return False

    def _bucket_reply(self, current: dict, user_message: str) -> str | None:
        """Windows of a tapped time-of-day bucket, or None if not applicable."""
        bucket = parse_bucket_tap(user_message)
        if not bucket or not current.get("date") or not current.get("field") or current.get("time_start"):
            return None
        lang = current.get("lang", "ru")
        spans = bucket_windows(booking_logic.get_free_windows(), current["date"],
                               int(current["field"]), bucket)
        if not spans:
            return None
        times = ", ".join(f"{s}–{display_end_time(e)}" for s, e in spans)
        label = BUCKET_LABELS.get(lang, BUCKET_LABELS["ru"])[bucket]
        return (self.asker.localize(lang, "bucket_windows", bucket=label, times=times)
                + "\n\n" + self.asker.localize(lang, "ask_time"))

    # ══════════════════════════════════════════════════════════════════════
    #  Main Entry Point
    # ══════════════════════════════════════════════════════════════════════

    def handle(
        self,
        data: dict,
        chat_id: str,
        user_message: str,
        phone: str,
        lang: str = "ru",
        provider: str = "ycloud",
    ) -> str | None:
        """
        Process one user message through the LLM booking flow.

        Returns:
            str  — message to send back to the user
            None — not a booking intent; caller should fall through to RAG/LLM
        """
        data["lang"] = lang
        self.pending_link = None

        # Guard against malformed values the extractor may emit despite the
        # prompt (e.g. "24:30", "2026-13-40", a non-numeric player count).
        # Invalid data is dropped to None — never normalized/guessed — so the
        # flow simply re-asks for it instead of crashing on datetime parsing.
        if not is_valid_date_str(data.get("date")):
            if data.get("date"):
                logger.warning("[LLM_FLOW] Dropping invalid date: %r", data.get("date"))
            data["date"] = None
        for key in ("time_start", "time_end"):
            if data.get(key) and not is_valid_time_str(data[key]):
                logger.warning("[LLM_FLOW] Dropping invalid %s: %r", key, data[key])
                data[key] = None
        data["players"] = parse_player_count(data.get("players"))

        for key in ("time_start", "time_end"):
            if data.get(key):
                # "24:00" (end-of-day) isn't a parseable clock time; floor it as
                # 00:00 — normalize_end_time() below restores the end-of-day value.
                hhmm = "00:00" if str(data[key])[:5] == "24:00" else str(data[key])[:5]
                data[key] = floor_time_to_30_minutes(
                    datetime.strptime(hhmm, "%H:%M").time()
                )

        # A midnight end-time (00:00) means "until end of day" — keep it a
        # single booking ending 23:59 instead of a day-crossing pair.
        if data.get("time_start") and data.get("time_end"):
            data["time_end"] = normalize_end_time(data["time_start"], data["time_end"])

        # data["field"] from the extractor is a format string ("5x5", "6x6"),
        # not a field ID.
        format_str = data.get("field")
        data["format"] = format_str
        data["field"] = None

        if format_str:
            data["field"] = self._resolve_field_id(format_str, data)

        explicit_field = self._apply_button_taps(data, user_message)

        # Handle earlier-start button reply (e.g., "Начать 17:30–19:30").
        # Both times come from the button title itself, so the shift never
        # depends on the extractor having read its own button correctly.
        # Must stay below the floor_time_to_30_minutes loop above: flooring an
        # off-grid suggestion (18:29 → 18:00) would drag the start earlier than
        # the field is actually free, straight into the preceding booking.
        earlier_btn = _EARLIER_BTN_RE.search(user_message)
        if earlier_btn:
            groups = [g for g in earlier_btn.groups() if g]
            data["time_start"], data["time_end"] = groups[0], groups[1]
            logger.info("[LLM_FLOW] Earlier-start button: %s-%s", groups[0], groups[1])

        # ── 1. Check for an existing draft ────────────────────────────────
        draft = booking_repo.get_existing_draft(phone)

        if draft:
            logger.info(
                "[LLM_FLOW] Existing draft id=%d for phone=%s",
                draft["id"], phone,
            )

            if self.helper.is_ready_for_confirm(draft):
                confirm = self.checker.check_confirm_response(user_message)
                if confirm == "yes":
                    logger.info("[LLM_FLOW] YES → finalize id=%d", draft["id"])
                    return self._finalize_booking(draft, chat_id, phone, lang, provider)
                if confirm == "no":
                    logger.info("[LLM_FLOW] NO → cancel id=%d", draft["id"])
                    return self._cancel_draft(draft, chat_id, lang)

            logger.info("[LLM_FLOW] Extracted for continuation: %s", data)

            current_data = self.helper.draft_to_data(draft)
            current_data["lang"] = lang
            # The extractor re-reads "(5x5)" of a tapped "Поле 3 (5x5)" from history and
            # _resolve_field_id would swap in the first free 5x5: keep the draft's field.
            if (not explicit_field and current_data.get("field")
                    and data.get("format") and data["format"] == current_data.get("format")):
                data["field"] = current_data["field"]
            merged = self.helper.merge_data(current_data, data)
            client_date = merged.get("date")  # before the night shift in _resolve_times
            self._resolve_times(merged, data, user_message)
            ampm_q = self._ampm_question(merged, data, lang, client_date, user_message)

            if merged.get("format") and not merged.get("field"):
                merged["field"] = self._resolve_field_id(
                    merged["format"], merged,
                )
            if not explicit_field:
                self._move_to_free_same_size(merged)

            if ampm_q:  # the question means no time is chosen: drop stored ones too
                self.draft_handler.update_draft_in_db(draft["id"], merged, clear_times=True)
            else:
                self.draft_handler.update_draft_in_db(draft["id"], merged)
            reply = (ampm_q or self._bucket_reply(merged, user_message)
                     or self._evaluate_and_respond(merged))
            return self._with_platform_link(reply, merged, chat_id, phone, user_message)

        # Create a new draft with whatever data was extracted
        client_date = data.get("date")  # before the night shift in _resolve_times
        self._resolve_times(data, data, user_message)
        ampm_q = self._ampm_question(data, data, lang, client_date, user_message)
        if data.get("format") and not explicit_field:
            # end may only be known now; re-resolve so availability uses final times/date
            data["field"] = self._resolve_field_id(data["format"], data)
        client_token = str(uuid.uuid4())

        create_kwargs: dict = {"phone": phone, "client_token": client_token}
        for key in ("date", "time_start", "time_end", "field",
                     "players", "customer_name", "format"):
            if data.get(key) is not None:
                create_kwargs[key] = data[key]

        result = postgres.create_draft(bot_name=self.BOT_NAME, chat_id=chat_id, **create_kwargs)
        booking_id = result["data"]["booking_id"]
        logger.info("[LLM_FLOW] Created draft id=%d fields=%s", booking_id, create_kwargs)

        data = {
            "date": data.get("date"),
            "time_start": data.get("time_start"),
            "time_end": data.get("time_end"),
            "field": data.get("field"),
            "format": data.get("format"),
            "players": data.get("players"),
            "customer_name": data.get("customer_name"),
            "booking_id": booking_id,
            "client_token": client_token,
            "lang": lang,
        }

        reply = ampm_q or self._evaluate_and_respond(data)
        return self._with_platform_link(reply, data, chat_id, phone, user_message)

    def _ampm_question(self, target: dict, extracted: dict, lang: str,
                       client_date: str | None, user_message: str = "") -> str | None:
        """Ask «утро или вечер?» when this message names a bare 1–11 hour and both
        readings are still bookable; clear the times so none is stored (the tapped
        button «21:00–23:00» comes back as an explicit range). One bookable reading
        is applied directly. `client_date` is the date before the night shift, so
        ampm_candidates applies that rule itself to each reading."""
        if extracted.get("time_ampm_ambiguous") is not True:
            return None
        if not (extracted.get("time_start") or extracted.get("time_end")):
            return None  # no time in this message: never re-ask about stored times
        ts, te = target.get("time_start"), target.get("time_end")
        if ts and 13 <= int(ts[:2]) <= 23:
            if re.search(rf"(?<!\d)0?{int(ts[:2])}(?!\d)", user_message):
                return None  # the client wrote this hour in 24h form: never ask
            # the extractor already picked the evening reading of a bare hour
            ts, te = f"{int(ts[:2]) - 12:02d}{ts[2:5]}", te and f"{(int(te[:2]) - 12) % 24:02d}{te[2:5]}"
        hour = int(ts[:2]) if ts else 0
        if 1 <= hour <= 11:
            if not re.search(rf"(?<!\d)0?{hour}(?!\d)", user_message):
                return None  # the hour came from history, not this message: never re-ask
            if re.search(rf"(?<!\d){hour:02d}:\d\d", user_message):
                return None  # «09:00», a tapped button: the client wrote the 24h form
        now = now_almaty()
        options = ampm_candidates(client_date, ts, te, now)
        if len(options) == 1:
            ts, te = options[0]
            target["date"] = resolve_booking_times(client_date, ts, te, None, now)[0]
            target["time_start"], target["time_end"] = ts, te
            return None
        if len(options) != 2:
            return None
        target["date"] = client_date
        target["time_start"] = target["time_end"] = None
        titles = [f"{s}–{display_end_time(e)}" if e else s for s, e in options]
        return self.buttons.get_buttons(T["ask_ampm"][lang], titles)

    def _with_platform_link(self, reply: str, data: dict, chat_id: str, phone: str,
                            user_message: str = "") -> str:
        """Offer a prefilled website booking link once per chat, in front of the first
        booking reply (typing a time range on a phone is the hard part). Never raises and
        never changes the reply on failure."""
        try:
            if not platform_prefill.is_enabled() or data.get("customer_name"):
                return reply  # off, or the user is already at the confirm step
            date_str, ts, te = data.get("date"), data.get("time_start"), data.get("time_end")
            has_time = bool(ts and te)
            if date_str and has_time:
                week_start, week_end = booking_logic.get_week_range()
                extend = timedelta(days=1) if ts > te else timedelta(0)
                booked = booking_logic.get_all_booked(week_start, week_end + extend)
                candidates = [f for f in config.BOOKING_FIELDS
                              if (not data.get("field") or f["id"] == int(data["field"]))
                              and (not data.get("format") or f["format"] == data["format"])]
                if not any(booking_logic.check_range_free(booked, date_str, ts, te, f["id"]) for f in candidates):
                    return reply  # slot is taken: nothing worth prefilling
            if not platform_prefill.claim_offer(chat_id):
                return reply
            lang = data.get("lang", "ru")
            try:
                saved_name = booking_repo.get_last_customer_name(phone)
            except Exception:  # noqa: BLE001 — a DB error means no name, never no link
                logger.exception("[LLM_FLOW] saved-name lookup failed — link without a name")
                saved_name = None
            url = platform_prefill.create_prefill_link(
                phone, field=data.get("field"), date=date_str,
                time_start=ts if has_time else None, time_end=te if has_time else None,
                lang=lang, conversation_id=chat_id, customer_name=saved_name,
            )
            if not url:
                platform_prefill.retry_later(chat_id)
                return reply
            logger.info("[LLM_FLOW] prefill link offered to %s", chat_id)
            kw = dict(has_date=bool(date_str), has_time=has_time,
                      availability=platform_prefill.asks_availability(user_message))
            cta = self.buttons.get_cta_url(
                platform_prefill.cta_body(lang, **kw), platform_prefill.CTA_LABEL.get(lang, "Забронировать"), url)
            self.pending_link = (cta, platform_prefill.note(lang, url, **kw))
            return reply
        except Exception:  # noqa: BLE001
            logger.exception("[LLM_FLOW] platform link failed — continuing without it")
            return reply

    @staticmethod
    def _resolve_times(target: dict, extracted: dict, user_message: str) -> None:
        """Fill the missing time from a stated duration and apply the night date shift."""
        dur = extracted.get("duration_minutes")
        if not isinstance(dur, int):
            dur = None  # the extractor is an LLM: never compare a stray string to ints
        if (dur and 30 <= dur <= 720 and not extracted.get("time_end")
                and _DURATION_MARKER_RE.search(user_message)):
            target["time_end"] = None  # duration stated in THIS message beats a stale end
        target["date"], target["time_start"], target["time_end"] = resolve_booking_times(
            target.get("date"), target.get("time_start"), target.get("time_end"),
            dur, now_almaty(),
        )
        if target.get("time_start") and target.get("time_end"):
            # a duration can land the end on midnight: same end-of-day rule as handle()
            target["time_end"] = normalize_end_time(target["time_start"], target["time_end"])

    def _move_to_free_same_size(self, d: dict) -> None:
        """The field is tapped before the time is known, so it may be busy at the time typed
        later: move to a free field of the same size instead of dead-ending on «занято».
        Never switches size; no free same-size field → keep it, check_full_slot says taken."""
        if not all(d.get(k) for k in ("field", "format", "date", "time_start", "time_end")):
            return
        ts, te = d["time_start"], d["time_end"]
        week_start, week_end = booking_logic.get_week_range()
        extend = timedelta(days=1) if ts > te else timedelta(0)
        booked = booking_logic.get_all_booked(week_start, week_end + extend)
        if booking_logic.check_range_free(booked, d["date"], ts, te, int(d["field"])):
            return
        alt = self._resolve_field_id(d["format"], d)
        if alt:
            logger.info("[LLM_FLOW] field %s busy %s %s-%s, moving to free %s", d["field"], d["date"], ts, te, alt)
            d["field"] = alt

    @staticmethod
    def _resolve_field_id(format_str: str, data: dict) -> int | None:
        """
        Resolve a format string (e.g. '5x5') to a concrete field ID.
        When multiple fields share the format, pick the first one that
        is free for the requested date/time slot.
        """
        matching = [
            f for f in config.BOOKING_FIELDS if f["format"] == format_str
        ]
        if not matching:
            return None
        if len(matching) == 1:
            return matching[0]["id"]

        date_str = data.get("date")
        ts = data.get("time_start")
        te = data.get("time_end")

        if date_str and ts and te:
            week_start, week_end = booking_logic.get_week_range()
            from datetime import timedelta
            extend = timedelta(days=1) if ts > te else timedelta(0)
            booked = booking_logic.get_all_booked(week_start, week_end + extend)
            for f in matching:
                if booking_logic.check_range_free(
                    booked, date_str, ts, te, f["id"],
                ):
                    return f["id"]

        return None


    def _finalize_booking(
        self, draft: dict, chat_id: str, phone: str, lang: str = "ru",
        provider: str = "ycloud",
    ) -> str:
        """
        Reserve the slot for the client's "Подтверждаю".

        ApiPay configured → draft → awaiting_consent: the slot is held, NO
        invoice yet, and the reply is the separate offer-consent question
        ("✅ Келісемін / ❌ Жоқ"). The rest of the dialog — consent, Kaspi number,
        invoice — is integrations/consent_flow.py, which message_handler routes
        the client's next messages to.

        Otherwise (ApiPay off, or the agent-test console) → awaiting_payment
        with the Kaspi link + PDF-receipt flow, as before.
        """
        booking_id = draft["id"]
        client_token = str(draft.get("client_token", ""))

        # Agent-test console: never raise a real Kaspi invoice — take the
        # ordinary non-ApiPay path.
        if config.APIPAY_ENABLED and not test_context.is_test_mode():
            return self._reserve_for_consent(draft, chat_id, phone, lang, provider)

        result = booking_service.request_payment(booking_id, client_token)

        if not result["ok"]:
            return self._reservation_failed(result, booking_id, lang)

        d = str(draft["date"])
        ts = str(draft["time_start"])[:5]
        te = str(draft["time_end"])[:5]
        field_id = int(draft["field"])
        fmt = draft.get("format") or "?"
        name = draft.get("customer_name", "")

        logger.info("[LLM_FLOW] Booking id=%d → awaiting_payment", booking_id)

        clear_history(chat_id)
        refresh_all_bookings()
        refresh_week_sheet()

        total = calculate_full_booking_price(fmt, d, ts, te)
        common = dict(date=self.formatter.fmt_date(d, lang), ts=ts, te=te,
                      fid=field_id, fmt=fmt, name=name, price=fmt_price(total))
        return self.asker.localize(lang, "booking_done",
                                   pay_url=config.KASPI_PAYMENT_URL, **common)

    def _reserve_for_consent(self, draft: dict, chat_id: str, phone: str,
                             lang: str, provider: str) -> str:
        """draft → awaiting_consent + consent request; reply = consent question."""
        booking_id = draft["id"]

        def consent_hook(cur, booking_ids):
            # Both halves of a day-crossing booking are one slot, one avans.
            return {"consent_request_id": consent_flow.create_request(
                cur, phone=phone, booking_ids=booking_ids,
                chargeable_ids=booking_ids, slot_count=1, source="bot",
                consent_channel="bot", lang=lang, chat_id=chat_id,
                provider=provider, description="Аванс за бронь")}

        result = booking_service.request_payment(
            booking_id, str(draft.get("client_token", "")), on_reserved=consent_hook,
            target_state="awaiting_consent", ttl_seconds=config.CONSENT_TTL_SECONDS)
        if not result["ok"]:
            return self._reservation_failed(result, booking_id, lang)

        logger.info("[LLM_FLOW] Booking id=%d → awaiting_consent (request #%s)",
                    booking_id, (result.get("data") or {}).get("consent_request_id"))
        refresh_all_bookings()
        refresh_week_sheet()
        return consent_flow.prompt_message(lang, config.APIPAY_AVANS_PER_BOOKING)

    def _reservation_failed(self, result: dict, booking_id: int, lang: str) -> str:
        if result["code"] == "SLOT_TAKEN":
            logger.warning("[LLM_FLOW] Slot taken at finalization, id=%d", booking_id)
            return (
                self.asker.localize(lang, "slot_taken") + "\n\n"
                + self._show_general_availability(lang)
            )
        logger.error("[LLM_FLOW] request_payment failed: %s", result)
        return result.get("message", "Ошибка. Попробуйте ещё раз.")

    def _cancel_draft(self, draft: dict, chat_id: str, lang: str = "ru") -> str:
        """Cancel the draft and return user-facing confirmation."""
        clear_history(chat_id)
        postgres.cancel_booking_trial(
            self.BOT_NAME, draft["id"],
            actor_type="chatbot:Бот", reason="user_cancel_llm_flow",
        )
        logger.info("[LLM_FLOW] Draft id=%d cancelled", draft["id"])
        return self.asker.localize(lang, "cancelled")

    # ══════════════════════════════════════════════════════════════════════
    #  Core Evaluation
    # ══════════════════════════════════════════════════════════════════════

    def _evaluate_and_respond(self, data: dict) -> str:
        """
        Central dispatcher — examines which booking fields are filled
        and delegates to the right check method.
        """
        lang = data.get("lang", "ru")

        has_date = data.get("date") is not None
        has_ts = data.get("time_start") is not None
        has_te = data.get("time_end") is not None
        has_field = data.get("field") is not None
        has_name = data.get("customer_name") is not None

        # ── Rule 6: only one of start/end provided → ask for the missing one, echoing the known one ──
        if has_ts != has_te:
            if has_ts:
                return self.asker.localize(lang, "ask_end_time", ts=data["time_start"])
            return self.asker.localize(lang, "ask_start_time", te=data["time_end"])

        has_time = has_ts and has_te

        if has_time and data["time_start"] == data["time_end"]:
            return self.asker.localize(lang, "time_equal")

        # ── Reject past date/time ──
        if has_date and is_past_booking_time(
            data["date"], data["time_start"] if has_time else None,
        ):
            return self.asker.localize(lang, "time_in_past")

        # ── Validate format string ──
        if data.get("format"):
            format_exists = any(
                f["format"] == data["format"] for f in config.BOOKING_FIELDS
            )
            if not format_exists:
                formats = ", ".join(
                    sorted({f["format"] for f in config.BOOKING_FIELDS})
                )
                return self.asker.localize(lang, "format_not_found", fmt=data["format"], available=formats)

        # ── Validate field ID ──
        if has_field:
            field_exists = any(
                f["id"] == int(data["field"]) for f in config.BOOKING_FIELDS
            )
            if not field_exists:
                formats = sorted({f["format"] for f in config.BOOKING_FIELDS})
                fl = "\n".join(f"  • {fmt}" for fmt in formats)
                return self.asker.localize(lang, "field_not_found") + "\n" + fl

        # ── Players count is optional and no longer asked for. If the user
        #    volunteered an out-of-range value, just drop it rather than block. ──
        if data.get("players") is not None and (
            int(data["players"]) <= 0 or int(data["players"]) > config.MAX_PLAYERS
        ):
            data["players"] = None

        # ── All required fields → confirm ──
        if has_date and has_time and has_field and has_name:
            return self.checker.check_and_confirm(data)

        # ── Rule 4: date + time + field → check slot, ask remaining ──
        if has_date and has_time and has_field:
            return self.checker.check_full_slot(data)

        # ── Rule 5: date + time → show free fields ──
        if has_date and has_time:
            return self.checker.check_date_and_time(data)

        # ── date + field (no time) → show time ranges ──
        if has_date and has_field:
            return self.checker.check_date_and_field(data)

        # ── Rule 1: date only → free fields & times for that date ──
        if has_date and not has_time and not has_field:
            return self.checker.check_date_only(data)

        # ── Rule 2: time range only → available dates & fields ──
        if has_time and not has_date:
            return self.checker.check_time_range_only(data)

        # ── Rule 3: field only → dates & times for that field ──
        if has_field and not has_date and not has_time:
            return self.checker.check_field_only(data)

        # ── Nothing specific → ask for date (highest priority) ──
        buttons = date_buttons(
            today_almaty(), {str(w["date"]) for w in booking_logic.get_free_windows()}, lang)
        if not buttons:
            return self.asker.ask_date_priority(lang)
        return self.buttons.get_buttons(self.asker.localize(lang, "ask_date_buttons"), buttons)

    def _show_general_availability(self, lang: str = "ru") -> str:
        """Full 7-day availability overview."""
        free = booking_logic.get_free_windows()
        if not free:
            return self.asker.localize(lang, "no_slots_7d")

        ctx = booking_logic.format_availability_context(free)
        return (
            self.asker.localize(lang, "general_header")
            + "\n\n" + ctx + "\n\n"
            + self.asker.localize(lang, "general_prompt")
        )
