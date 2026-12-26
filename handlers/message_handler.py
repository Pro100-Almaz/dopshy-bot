"""
Core message processing pipeline:
  incoming text → RAG retrieval → GPT-4o-mini → WhatsApp reply
"""
import logging
import re
import threading
from datetime import timedelta

import requests

from chat.system_prompts.academy_rules import ACADEMY_ADMIN_PHONES

from chat.conversation import append_message, get_history, clear_history, last_activity
from chat.greetings import is_bare_greeting, strip_leading_greeting
from chat.system_prompts.sp_1 import INTENT_PROMPT
from chat.llm import get_ai_response, route_incoming_message, route_trial_message, transcribe_audio
from handlers.extractor import extract_booking_details
from handlers.payment.pricing import process_field_prices, fmt_price
from handlers.sessions.base_session import BasePromptBuilder
from handlers.sessions.trial_session import handle_trial_turn
from handlers.llm_trial_flow import _STALL_LIMIT, LlmTrialFlowHandler, is_draft_abandoned
from handlers.llm_trial_flow import shorten_repeated_list
from integrations.providers.payload import IncomingWhatsAppMessage, OutboundChannel, WhatsAppMedia
from integrations.repo.booking_repo import has_awaiting_payments, get_existing_draft
from integrations import trial_service
from integrations import client_notify, consent_flow
from integrations.repo.academy_repo import get_existing_trial_draft
from integrations.repo.bot_pause_repo import is_bot_paused, set_bot_paused
from integrations.repo.existing_client_repo import is_existing_academy_client
from integrations.repo.postgres import cancel_booking_trial
from integrations.sheets.booking_sheets import upsert_booking_row, refresh_all_bookings, refresh_week_sheet
from integrations.sheets.trial_sheets import refresh_all_trials
from rag.retriever import intent_context, retrieve_context
from handlers.whatsapp_client import send_text_message as _send_text_message, mark_as_read, download_media
from handlers.sessions.booking_session import handle_booking_turn
from handlers.edit_booking import handle_edit_request as handle_edit_booking_request
from handlers.edit_trial import (
    handle_edit_request as handle_edit_trial_request,
    handle_cancel_trial_request,
    handle_trial_status_request,
)
from integrations import booking_service, payment_validation, booking, trial
from handlers import booking_buttons
from integrations import platform_prefill
from utils import display_end_time, now_almaty, parse_relative_weekdays, parse_weekdays, today_almaty
from integrations.repo import academy_repo, booking_repo
from integrations.repo import postgres as _pg
from handlers.llm_booking_flow import LlmBookingFlowHandler
from handlers.base_classes.base_checker import BaseChecker
import config

logger = logging.getLogger(__name__)

RESET_COMMANDS = {"/reset", "/сброс", "/тазалау", "сброс", "reset"}


def send_text_message(channel: OutboundChannel, to: str, text: str) -> dict | None:
    """Best-effort outbound send for inbound handling.

    A provider-side delivery failure, such as YCloud denying access to the
    configured `from` number, must not make the inbound message processing look
    failed after the bot has already updated sessions, bookings, or history.
    """
    try:
        return _send_text_message(channel, to, text)
    except requests.RequestException as exc:
        logger.error(
            "Outbound WhatsApp delivery failed via %s/%s to %s: %s",
            channel.provider,
            channel.phone_number_id,
            to,
            exc,
        )
        return None


def _send_flow_reply(channel, sender_id: str, chat_id: str, handler, reply: str) -> None:
    """Send a booking-flow reply; a pending website link goes first as its own cta_url message."""
    link = getattr(handler, "pending_link", None)
    if link:
        cta, text_note = link
        try:
            _send_text_message(channel, sender_id, cta)  # raw sender: the wrapper swallows HTTP errors
            append_message(chat_id, "assistant", text_note)
        except Exception:  # noqa: BLE001 - the link is a convenience
            logger.exception("[BOOKING] cta_url link send failed, falling back to text note")
            reply = platform_prefill.prepend_note(reply, text_note)
    append_message(chat_id, "assistant", reply)
    send_text_message(channel, sender_id, reply)


# ── Pre-LLM confirmation short-circuit helpers ────────────────────────────────
# The short-circuit decides, WITHOUT an LLM call, whether a message on a
# ready-to-confirm draft is a plain confirm/cancel. It reuses BaseChecker's
# YES/NO word sets as the single source of truth, but matches on word
# BOUNDARIES rather than substrings so an edit request like "давай 19:00" is
# NOT misread as "да" (confirm) — it falls through to the LLM as before.
def _build_confirm_re(words: set[str]):
    # Alphanumeric words match on \b…\b; emoji/symbol tokens (e.g. "👍") have no
    # word chars, so \b can't anchor them — those are matched by substring below.
    alnum = [re.escape(w) for w in words if any(ch.isalnum() for ch in w)]
    return re.compile(r"\b(?:" + "|".join(alnum) + r")\b") if alnum else None


_YES_RE = _build_confirm_re(BaseChecker._YES_WORDS)
_NO_RE = _build_confirm_re(BaseChecker._NO_WORDS)
_YES_SYMBOLS = tuple(w for w in BaseChecker._YES_WORDS if not any(ch.isalnum() for ch in w))

# Kazakh-specific confirm/cancel tokens — used only to pick a reply language
# without an LLM call. The confirm buttons are localized, so a
# "Растаймын✅"/"Бас тартамын❌" reply implies kk, while "Подтверждаю✅"/"Отмена❌"
# (and anything ambiguous) defaults to ru.
_CONFIRM_KK_WORDS = {
    "иә", "ия", "иа", "растаймын", "жарайды", "дұрыс", "дурыс",
    "жоқ", "жок", "бас тартамын", "болмайды", "өзгерт", "бастапқы",
}


def _confirm_intent(text: str) -> str | None:
    """Return 'yes'/'no'/None for a confirmation, using word-boundary matching."""
    lower = text.lower().strip()
    if (_YES_RE and _YES_RE.search(lower)) or any(s in lower for s in _YES_SYMBOLS):
        return "yes"
    if _NO_RE and _NO_RE.search(lower):
        return "no"
    return None


def _infer_confirm_lang(text: str) -> str:
    lower = text.lower()
    return "kk" if any(w in lower for w in _CONFIRM_KK_WORDS) else "ru"


def _own_bookings_note(bookings: list[dict]) -> str:
    """The client's upcoming bookings, for the router and the free-form LLM: payment is
    confirmed outside the chat (ApiPay, website, admin), so history never shows it."""
    return (
        "--- Брони этого клиента (актуальные данные из базы) ---\n"
        f"{booking.format_user_booking_context(bookings, 'ru')}\n"
        "Эти брони уже оформлены: не говори клиенту, что брони нет, и не предлагай "
        "оформить её заново, если он сам не просит ещё одну.\n---"
    )


_ROUTER_OWN_BOOKINGS_RULE = (
    "\n«Оплатил», «төледім», «чек отправил», «мы уже забронировали», подтверждение или "
    "вопрос об этой брони → booking_status, а не booking_continue."
)

_ANOTHER_BOOKING_HINT = {
    "ru": "Если нужна ещё одна бронь — напишите «забронировать» и дату со временем.",
    "kk": "Тағы бір бронь керек болса — «брондау» деп, күні мен уақытын жазыңыз.",
}


def _is_about_paid_booking(intent: str, extracted: dict, draft: dict | None,
                           bookings: list[dict]) -> bool:
    """True when a "booking data" message is really about a booking already confirmed:
    a bare «Оплатил», or the date and start time of the client's own slot.

    An explicit booking_new always goes to the flow. With a draft open, only bookings
    made after it count (the client finished on the website, or the admin booked for
    them); a draft newer than the booking is a genuine second booking.
    """
    if intent not in ("booking_continue", "question_slots"):
        return False
    own = [b for b in bookings if b["state"] == "confirmed"
           and (not draft or b["id"] > draft["id"])]
    if not own:
        return False
    if not any(extracted.get(k) for k in
               ("date", "time_start", "time_end", "duration_minutes", "field")):
        return intent == "booking_continue"

    draft = draft or {}
    day = str(extracted.get("date") or draft.get("date") or "")
    start = str(extracted.get("time_start") or draft.get("time_start") or "")[:5]
    end, fmt = extracted.get("time_end"), extracted.get("field")
    return any(
        str(b["date"]) == day and str(b["time_start"])[:5] == start
        and (not end or display_end_time(end) == display_end_time(b["time_end"]))
        and (not fmt or fmt == b["format"])
        for b in own
    )


# Distinct user-facing messages per payment_validation rejection code.
# Format placeholders {paid} and {required} are filled in for the "amount" code.
_PAYMENT_REJECT_MESSAGES: dict[str, tuple[str, str]] = {
    "unreadable": (
        "❌ Не удалось распознать чек.\n"
        "Отправьте, пожалуйста, официальный PDF-чек из приложения Kaspi или Halyk "
        "(не скриншот и не фото).",
        "❌ Чекті тану мүмкін болмады.\n"
        "Kaspi немесе Halyk қосымшасынан ресми PDF-чекті жіберіңіз "
        "(скриншот немесе фото емес).",
    ),
    "recipient": (
        "❌ Платёж отправлен не на счёт «Допши».\n"
        "Проверьте, что получатель — это БИН/телефон из инструкции к оплате, "
        "и отправьте новый чек.",
        "❌ Төлем «Допши» шотына түспеген.\n"
        "Алушы — төлем нұсқаулығындағы БСН/телефон екеніне көз жеткізіп, "
        "жаңа чек жіберіңіз.",
    ),
    "amount": (
        "❌ Сумма в чеке меньше необходимой предоплаты ({paid}₸ < {required}₸).\n"
        "Доплатите разницу и отправьте новый чек, либо чек на полную сумму.",
        "❌ Чектегі сома қажетті алдын ала төлемнен кем ({paid}₸ < {required}₸).\n"
        "Айырмашылықты төлеп жаңа чек жіберіңіз немесе толық сомаға чек жіберіңіз.",
    ),
    "date": (
        "❌ Чек устарел или дата некорректна.\n"
        "Отправьте свежий чек (не старше 24 часов).",
        "❌ Чек ескірген немесе күні дұрыс емес.\n"
        "Жаңа чек жіберіңіз (24 сағаттан аспаған).",
    ),
}

_PAYMENT_REJECT_FOOTER_RU = (
    "Вы можете отправить корректный чек ещё раз, пока бронь не истекла. "
    "Если нужна помощь — свяжитесь с администратором."
)
_PAYMENT_REJECT_FOOTER_KK = (
    "Бронь мерзімі біткенше дұрыс чекті қайта жіберуге болады. "
    "Қажет болса — әкімшімен хабарласыңыз."
)

_CANCEL_STATUS = (
    """По вашему номеру не найдено записей.
    \n\n–––\n\n"Сіздің нөміріңізге белсенді жазба табылмады.""",
    """Бронирование отменено. Если захотите снова — просто напишите, что хотите забронировать поле. 🙂
    \n\n–––\n\nБрондау тоқтатылды. Қайта қаласаңыз — алаңды брондағыңыз келетінін жазыңыз. 🙂"""
)

_LOCATION_MESSAGE = (
    "📍 Сыганак 6Ф, напротив ТЦ Mechta и ТЦ Tumar.\n"
    "Вход и заезд со стороны улицы Тәттімбета.\n"
    "Оттуда же въезд на парковку\n"
    "Ссылка на 2GIS: https://2gis.kz/astana/geo/70000001074875383\n\n"
    "–––\n\n"
    "📍 Сығанақ 6Ф, Mechta және Tumar СО қарсы.\n"
    "Кіру және кіреберіс Тәттімбет көшесі жағынан.\n"
    "Көлік тұрағы да сол жерде\n"
    "2GIS сілтемесі: https://2gis.kz/astana/geo/70000001074875383\n"
)

# WhatsApp sends voice notes as "audio" (transcribed and handled as text);
# round video notes arrive as "video".
_VOICE_TYPES = {"audio", "voice"}
_VOICE_FAILED_REPLY = (
    "Не удалось распознать голосовое сообщение, напишите, пожалуйста, текстом. / "
    "Дауыстық хабарламаны тану мүмкін болмады, мәтінмен жазыңызшы."
)
_ACADEMY_VIDEO_REPLY = (
    "Кешіріңіз, бейне хабарламаларды көре алмаймын 🙏 Сұрағыңызды мәтінмен жазыңыз "
    "немесе дауыстық хабарлама жіберіңіз — бірден жауап беремін.\n\n"
    "–––\n\n"
    "Извините, я не могу посмотреть видеосообщения 🙏 Напишите, пожалуйста, вопрос "
    "текстом или отправьте голосовое — я сразу отвечу."
)
_NON_TEXT_REPLY = (
    "Извините, я понимаю только текстовые и голосовые сообщения. Напишите, пожалуйста, "
    "текстом или отправьте голосовое. / Кешіріңіз, мен тек мәтіндік және дауыстық "
    "хабарламаларды түсінемін. Мәтінмен жазыңыз немесе дауыстық хабарлама жіберіңіз."
)


def _transcribe_voice(channel: OutboundChannel, media: WhatsAppMedia | None,
                      sender_id: str = "") -> str | None:
    """Download and transcribe a voice note; None when either step fails or the
    note is over config.VOICE_MAX_BYTES."""
    if not media:
        return None
    audio = download_media(channel, media)
    if not audio:
        return None
    if len(audio) > config.VOICE_MAX_BYTES:
        logger.warning("[VOICE] too large from %s: %d bytes", sender_id, len(audio))
        return None
    try:
        return transcribe_audio(audio, media.mime_type).strip() or None
    except Exception:
        logger.exception("[VOICE] Transcription failed")
        return None

_ACADEMY_UNCLEAR_REPLY = {
    "kk": "Күте тұрыңыз, сізбен мектеп әкімшісі байланысады.",
    "ru": "Подождите, пожалуйста, с вами свяжется администратор школы.",
}

# An unclear message first gets one clarifying question; only if the next one
# is unclear too does the client go to the admin (_ACADEMY_UNCLEAR_REPLY).
# Mid-signup the clarification is a lead-in to the question being waited on.
_ACADEMY_CLARIFY_REPLY = {
    "kk": "Нақтылап жіберіңізші: сынақ сабағына жазылғыңыз келе ме, әлде кесте, баға немесе басқа сұрағыңыз бар ма?",
    "ru": "Уточните, пожалуйста: вы хотите записаться на пробное занятие или у вас вопрос о расписании, цене или о чём-то другом?",
}
_ACADEMY_CLARIFY_LEAD = {
    "kk": "Түсінбей қалдым, нақтылап жіберіңізші.",
    "ru": "Извините, не совсем понятно — уточните, пожалуйста.",
}


def _academy_unclear_reply(history: list, lang: str, pending: str | None) -> str:
    """One clarifying question, then the admin line if the bot just asked one."""
    last_bot = next((m.get("content") or "" for m in reversed(history or [])
                     if m.get("role") == "assistant"), "")
    clarifications = (*_ACADEMY_CLARIFY_REPLY.values(), *_ACADEMY_CLARIFY_LEAD.values())
    if last_bot.startswith(clarifications):
        return _ACADEMY_UNCLEAR_REPLY.get(lang, _ACADEMY_UNCLEAR_REPLY["kk"])
    if pending:
        return f"{_ACADEMY_CLARIFY_LEAD.get(lang, _ACADEMY_CLARIFY_LEAD['kk'])}\n\n{pending}"
    return _ACADEMY_CLARIFY_REPLY.get(lang, _ACADEMY_CLARIFY_REPLY["kk"])

_PHONE_RE = re.compile(r"\+?\d[\d\s()\-]{8,}\d")


def _has_foreign_phone(text: str, bot_name: str) -> bool:
    """True if the text names any phone number other than the academy admins'.

    Academy replies must never carry the arena's or an invented number. The
    other section's admin is allowed: football sends boxing questions there
    and back (academy_rules 14, 19).
    """
    allowed = {re.sub(r"\D", "", phone) for phone in ACADEMY_ADMIN_PHONES.values()}
    for match in _PHONE_RE.finditer(text or ""):
        digits = re.sub(r"\D", "", match.group())
        if len(digits) == 11 and digits.startswith("8"):
            digits = "7" + digits[1:]
        # Full KZ numbers (+7 7xx… mobile, +7 71xx… city) are 11 digits starting
        # with 77 — this keeps price ranges like "10 000 - 15 000" from matching.
        if len(digits) == 11 and digits.startswith("77") and digits not in allowed:
            return True
    return False


# The client declines: a short polite reply, no reason asked, no new invite.
# Distance / a plain no cancel the draft; "later" keeps it to come back to.
_DECLINE_REPLIES = {
    "decline_distance": {
        "kk": "Түсінемін, орналасқан жеріміз сіздерге ыңғайсыз болуы мүмкін. "
              "Егер кейін ыңғайлы болса, сізді қуана күтеміз!",
        "ru": "Понимаю, наше расположение может быть вам неудобно. "
              "Если в будущем будет удобно — будем рады вас видеть!",
    },
    "decline_later": {
        "kk": "Жақсы, асықпаңыз. Ыңғайлы кезде жазыңыз — қуана күтеміз!",
        "ru": "Хорошо, не торопитесь. Напишите, когда будет удобно — будем рады!",
    },
    "decline": {
        "kk": "Түсінікті. Егер кейін қаласаңыз, жазыңыз — қуана күтеміз!",
        "ru": "Понятно. Если передумаете — пишите, будем рады!",
    },
}
_DECLINE_CANCELS = {"decline_distance", "decline"}

# question_adult_training and question_child_training are not here: questions
# about the groups (schedule, trainers, ages) are answered by RAG/LLM
# (documents/academy_*_faq.md). These are the ones only the admin can answer.
_ACADEMY_INFO_INTENTS = {
    "question_personal_training",
    "question_payment",
    "question_invoice",
    "question_discounts",
    "question_contacts",
}

builder = BasePromptBuilder({}, "", (), ())


def _academy_info_reply(intent: str, bot_name: str, lang: str) -> str:
    is_boxing = bot_name == "dopsy_boxing"
    phone = ACADEMY_ADMIN_PHONES[bot_name]

    if intent == "question_personal_training":
        if lang == "kk":
            return (
                "Жеке жаттығулар бойынша баға мен бос уақытты "
                f"әкімші нақтылайды: {phone}."
            )
        subject = "персональным тренировкам" if is_boxing else "индивидуальным условиям"
        return (
            f"По {subject} стоимость и свободное время уточняет администратор: "
            f"{phone}."
        )

    if intent == "question_payment":
        if lang == "kk":
            return f"Төлем шарттарын әкімші нақтылайды: {phone}."
        return f"Условия оплаты уточнит администратор: {phone}."

    if intent == "question_invoice":
        if lang == "kk":
            return f"Төлемге шотты мектеп әкімшісі жібереді. Әкімші телефоны: {phone}."
        return f"Счёт на оплату отправит администратор школы. Телефон администратора: {phone}."

    if intent == "question_discounts":
        if lang == "kk":
            return f"Жеңілдіктер мен арнайы шарттарды әкімші нақтылайды: {phone}."
        return f"Скидки и специальные условия уточнит администратор: {phone}."

    if lang == "kk":
        return (
            f"Мекенжай: Астана, Сығанақ 6Ф. Әкімші телефоны: {phone}."
        )
    return f"Адрес: Астана, Сыганак 6Ф. Телефон администратора: {phone}."


def _without_closing_question(reply: str | None) -> str:
    """The side answer without a closing question of its own: the flow's step
    comes next, and two questions in one message leave the client unsure."""
    paragraphs = (reply or "").strip().split("\n\n")
    while paragraphs and paragraphs[-1].rstrip().endswith("?"):
        paragraphs.pop()
    return "\n\n".join(paragraphs)


_TRIAL_INVITE = {
    "ru": "Хотите записаться на пробное занятие? Напишите, сколько лет ученику — подберём группу.",
    "kk": "Сынақ сабағына жазылғыңыз келе ме? Оқушының жасын жазыңыз — топ таңдап береміз.",
}


def _with_pending(answer: str, pending: str | None) -> str:
    return f"{answer}\n\n{pending}" if pending else answer


# Any link the client sends: the bot never opens or judges one — the admin does.
_URL_RE = re.compile(r"https?://|www\.|\b[\w-]+\.(?:kz|ru|com|net|org|me|ly|link|app|site)/", re.I)


def _pause_for_admin(sender_id: str, bot_name: str) -> None:
    """Pause the bot for this contact so the admin answers next.

    The pause shows in the manager UI (reason 'handover') and holds until the
    admin turns the bot back on — the bot must not keep talking over them.
    """
    try:
        set_bot_paused(sender_id, True, reason="handover", paused_by=bot_name)
    except Exception:
        logger.exception("[HANDOVER] Could not pause the bot for %s", sender_id)


def _promises_admin(reply: str | None) -> bool:
    """True when the reply tells the client the admin will contact them."""
    # The LLM says the same line by rule 7, maybe without the closing period.
    return any(line.rstrip(".") in (reply or "") for line in _ACADEMY_UNCLEAR_REPLY.values())


def _hand_over_to_admin(sender_id: str, bot_name: str) -> str:
    """Pause the bot for this contact (_pause_for_admin); returns the reply."""
    _pause_for_admin(sender_id, bot_name)
    phone = ACADEMY_ADMIN_PHONES.get(bot_name, "")
    return (
        f"Передал администратору, он ответит вам здесь. Телефон администратора: {phone}.\n\n"
        f"Әкімшіге жеткіздім, ол осы жерде жауап береді. Әкімші телефоны: {phone}."
    )


def _has_letters(text: str) -> bool:
    return bool(re.search(r"[^\W\d_]", text or ""))


def _active_trial_draft(sender_id: str, bot_name: str) -> dict | None:
    """The trial draft of a signup in progress, or None. A draft left too long
    is abandoned before this is asked (_abandon_stale_trial_draft)."""
    return academy_repo.get_existing_trial_draft(sender_id, bot_name)


def _abandon_stale_trial_draft(chat_id: str, sender_id: str, bot_name: str) -> bool:
    """Cancel a draft untouched for TRIAL_DRAFT_KEEP_SECONDS. True when one
    was abandoned (the chat is wiped)."""
    draft = academy_repo.get_existing_trial_draft(sender_id, bot_name)
    if not draft or not is_draft_abandoned(draft):
        return False
    logger.info("[TRIAL] Draft id=%d abandoned", draft["id"])
    trial_service.abandon_draft(bot_name, chat_id, draft)
    return True


# Words with no language of their own («да», «ок») — the signup's language is kept.
_SHORT_REPLY_INTENTS = {"greeting", "thanks", "bot_identity", "confirm_yes", "confirm_no"}
_FLOW_INTENTS = {None, "trial_new", "trial_continue", "trial_edit", *_SHORT_REPLY_INTENTS}

# Greet once per conversation; again only after this much silence.
GREET_AGAIN_AFTER_HOURS = 24
_GREETING = {"ru": "Здравствуйте! Чем могу помочь?", "kk": "Сәлеметсіз бе! Қалай көмектесе аламын?"}
_LISTENING = {"ru": "Слушаю вас 🙂", "kk": "Тыңдап тұрмын 🙂"}
_THANKS_REPLY = {
    "ru": "Хорошо. Если появятся вопросы по тренировкам или пробному занятию, напишите.",
    "kk": "Жақсы. Жаттығулар немесе сынақ сабағы бойынша сұрақ болса, жазыңыз.",
}
_NO_GREETING_HINT = (
    "\n\nВАЖНО: с клиентом уже здоровались — НЕ здоровайся и не начинай ответ с приветствия, "
    "сразу отвечай по сути."
)
_SILENT_REPEAT_INTENTS = {"greeting", "thanks", "bot_identity"}
_KK_LETTERS = set("әіңғүұқөһ")


def _kazakh_letters_lang(text: str, lang: str) -> str:
    """'kk' when a router-'ru' message has a word with Kazakh-only letters.

    Capitalised words after the first are skipped: names like «Мұрат» in a
    Russian sentence must not flip it.
    """
    if lang != "ru":
        return lang
    for i, word in enumerate(re.findall(r"[^\W\d_]+", text or "")):
        if i and word[0].isupper():
            continue
        if _KK_LETTERS & set(word.lower()):
            return "kk"
    return lang


def _norm(text: str | None) -> str:
    return " ".join((text or "").split())


def _send_academy_reply(channel, chat_id: str, sender_id: str, bot_name: str, user_text: str,
                        reply: str, history: list, *, may_greet: bool, lang: str | None,
                        intent: str | None, in_signup: bool) -> None:
    """The one place an academy reply is recorded and sent.

    Within GREET_AGAIN_AFTER_HOURS of the last activity a leading greeting is
    stripped, and a reply identical to the last bot message is a loop: small
    talk (hello/thanks/who are you) gets no reply, anything else outside a
    signup goes to the admin (the signup flow keeps its own stall logic, and a
    yes/no there is never dropped).
    """
    lang = lang if lang in _LISTENING else "kk"
    if not may_greet:
        reply = strip_leading_greeting(reply) or _LISTENING[lang]
        last_bot = next((m.get("content") for m in reversed(history or []) if m.get("role") == "assistant"), "")
        if _norm(reply) == _norm(last_bot):
            if intent in _SILENT_REPEAT_INTENTS:
                append_message(chat_id, "user", user_text)
                return
            if not in_signup:
                logger.info("[LOOP] Same reply twice for %s — handing over", sender_id)
                reply = _hand_over_to_admin(sender_id, bot_name)
    append_message(chat_id, "user", user_text)
    append_message(chat_id, "assistant", reply)
    if send_text_message(channel, sender_id, reply) is not None:
        logger.info("Replied to %s via bot %s", sender_id, bot_name)


def _bot_content_context(bot_name: str) -> str:
    """The panel's «Контент бота» for this academy, only the filled fields.

    adminPhone/whatsappNumber are left out: the admin phone comes from
    academy_rules, and a wrong one must never reach a client.
    """
    try:
        content = academy_repo.get_bot_content("boxing" if bot_name == "dopsy_boxing" else "football") or {}
    except Exception:
        logger.exception("[BOT-CONTENT] Could not read academy_bot_content for %s", bot_name)
        return ""
    lines = []
    prices = content.get("prices") or {}
    for key, label in (("trial", "Пробное занятие"), ("full", "Абонемент"), ("discounted", "Абонемент со скидкой")):
        if str(prices.get(key) or "").strip():
            lines.append(f"{label}: {str(prices[key]).strip()}")
    for key, label in (("paymentDay", "День оплаты"), ("kaspiLink", "Ссылка Kaspi для оплаты")):
        if str(content.get(key) or "").strip():
            lines.append(f"{label}: {str(content[key]).strip()}")
    for item in content.get("faq") or []:
        ru, kz = str(item.get("ru") or "").strip(), str(item.get("kz") or "").strip()
        if ru or kz:
            answer = f"{ru} / {kz}" if ru and kz else (ru or kz)
            lines.append(f"{item.get('topic') or item.get('id') or ''}: {answer}")
    if not lines:
        return ""
    return "--- Данные из панели академии (важнее документов) ---\n" + "\n".join(lines) + "\n---"


def _dispatch_in_trial_signup(
    intent: str | None,
    pending: str | None,
    chat_id: str,
    sender_id: str,
    bot_name: str,
    user_text: str,
    history: list,
    lang: str,
) -> str | None:
    """Route one message that arrived while a trial draft is in progress.

    Returns the reply, or None to fall through to RAG/LLM (the caller then
    appends the pending step). A None intent means the router failed — the
    message stays in the flow.
    """
    if intent in _FLOW_INTENTS:
        flow = LlmTrialFlowHandler()
        reply = flow.handle(chat_id, sender_id, bot_name, user_text, history, lang, intent=intent)
        if flow.stalled:
            # The same step asked again and again: the admin takes over, the
            # draft stays for them to finish.
            logger.warning("[TRIAL] Same step asked %d times for %s — handing over", _STALL_LIMIT, sender_id)
            return _hand_over_to_admin(sender_id, bot_name)
        if not flow.extractor_failed:
            return reply
        # The answer was lost: ask once more, then the admin. The draft stays.
        logger.warning("[TRIAL] Extractor failed for %s", sender_id)
        reply = _academy_unclear_reply(history, lang, pending)
        if _promises_admin(reply):
            _pause_for_admin(sender_id, bot_name)
        return reply
    if intent == "trial_cancel":
        return handle_cancel_trial_request(chat_id, sender_id, bot_name, lang)
    if intent == "trial_status":
        return _with_pending(handle_trial_status_request(sender_id, bot_name, lang), pending)
    if intent == "human_help":
        return _hand_over_to_admin(sender_id, bot_name)
    # Info questions (schedule, trainers, prices, ...) are answered by RAG/LLM;
    # the signup answers they carry («8 жаста, бағасы қанша?») are saved first.
    # Answers that leave no class to pick come back as the admin handover.
    return LlmTrialFlowHandler().absorb(chat_id, sender_id, bot_name, user_text, history, lang)


def _format_payment_reject_message(
        code: str, parsed: dict, booking: dict
) -> str:
    """Build the bilingual user message for a rejected payment receipt."""
    ru, kk = _PAYMENT_REJECT_MESSAGES.get(code, _PAYMENT_REJECT_MESSAGES["unreadable"])
    if code == "amount":
        paid = int(parsed.get("amount") or 0)
        required = int(float(booking.get("price_total") or 0) * config.PAYMENT_MIN_FRACTION)
        ru = ru.format(paid=paid, required=required)
        kk = kk.format(paid=paid, required=required)
    return (
        f"{ru}\n\n{_PAYMENT_REJECT_FOOTER_RU}\n\n"
        f"— — —\n\n"
        f"{kk}\n\n{_PAYMENT_REJECT_FOOTER_KK}"
    )


def handle_incoming_message(payload: IncomingWhatsAppMessage) -> None:
    """
    Parse a WhatsApp Cloud API webhook payload and respond.
    Supports both individual and group messages.
    """
    sender_id = ""
    # channel = None
    try:
        phone_number_id = config.resolve_inbound_phone_number_id(
            payload.provider,
            payload.business.phone_number_id,
            payload.business.phone,
        )

        bot_config = config.get_bot_config(phone_number_id)

        channel = OutboundChannel(
            provider=payload.provider,
            phone_number_id=phone_number_id
        )

        if not bot_config:
            logger.warning("Unknown phone_number_id from webhook: %s", phone_number_id)
            return


        msg_type = payload.message_type
        message_id = payload.whatsapp_message_id
        sender_id = payload.customer.phone  # sender phone number

        # Local test instance (BOT_ONLY_NUMBERS): everyone else belongs to the
        # production bot — no reply, not even marked as read.
        if not config.bot_number_allowed(sender_id):
            logger.info("[ALLOWLIST] %s не в списке тестовых номеров — пропуск", sender_id)
            return

        # Opens the 24h window in which free-form messages reach this client
        # (outside it the consent question needs a Meta template).
        client_notify.touch_inbound(sender_id)

        # Bot paused for this contact — a manager is handling them. Mark the
        # message read so their inbox stays clean, but send no auto-reply.
        if is_bot_paused(sender_id):
            if message_id:
                mark_as_read(channel, message_id)
            logger.info("[PAUSED] Bot paused for %s — skipping auto-reply", sender_id)
            return

        # Existing academy clients are handled by managers: the bot has no record
        # of their earlier chats. Left unread so the message stays visible to them.
        is_academy = bot_config["name"] != "dopsy_bot"
        if is_academy and is_existing_academy_client(sender_id):
            logger.info("[EXISTING] %s is an existing client of %s — skipping auto-reply",
                        sender_id, bot_config["name"])
            return

        # Voice notes (all bots): transcribe, then handle exactly as typed text.
        text = payload.text
        marked_read = False
        if msg_type in _VOICE_TYPES:
            if message_id:
                mark_as_read(channel, message_id)
                marked_read = True
            text = _transcribe_voice(channel, payload.media, sender_id)
            if not text:
                send_text_message(channel, sender_id, _VOICE_FAILED_REPLY)
                return
            logger.info("[VOICE] Transcribed from %s: %.80s", sender_id, text)
            msg_type = "text"

        if is_academy and msg_type not in ("text", "interactive"):
            # Video notes get a polite "please write or send a voice note".
            if msg_type == "video":
                if message_id:
                    mark_as_read(channel, message_id)
                send_text_message(channel, sender_id, _ACADEMY_VIDEO_REPLY)
                return
            # Receipts, photos, files, reactions: no reply, and left unread so
            # the school admin notices and handles them manually.
            logger.info("[SKIP] %s message from %s via %s — no auto-reply",
                        msg_type, sender_id, bot_config["name"])
            return

        # Photos / PDFs (often a payment receipt): never answered. Payment is
        # confirmed only by the ApiPay webhook; an unpaid booking whose file got
        # no payment within ~3 min alerts the admin (sweeper.alert_unpaid_receipts).
        # A caption is the client's text and is answered like a typed message.
        if msg_type in ("image", "document"):
            try:
                booking_repo.mark_receipt_seen(sender_id)
            except Exception:
                logger.exception("[RECEIPT] Не удалось отметить файл от %s", sender_id)
            if not (text or "").strip():
                logger.info("[RECEIPT] %s от %s без подписи — без ответа", msg_type, sender_id)
                return  # left unread so the admin sees it
            msg_type = "text"

        # Mark as read immediately
        if message_id and not marked_read:
            mark_as_read(channel, message_id)

        # Only handle text messages
        if msg_type not in ["text", "interactive"]:
            send_text_message(channel, sender_id, _NON_TEXT_REPLY)
            return

        user_text = ""
        if (msg_type == "interactive" and payload.interactive
                and payload.interactive.button_reply
                and payload.interactive.button_reply.title):
            user_text = str(payload.interactive.button_reply.title)

        if msg_type == "text":
            user_text = str(text)

        # Determine chat context key.
        # For group messages Meta Cloud API includes a "context" object; we use
        # sender_id so each person in a group gets a shared thread identified by
        # their own number (simplest approach — change to group JID if needed).
        chat_id = f"{phone_number_id}:{sender_id}"


        # Handle reset command
        if user_text.lower() in RESET_COMMANDS:
            logger.info("[RESET] Reset command by user %s: command -> %s", sender_id, user_text)
            if bot_config["name"] == "dopsy_bot":
                draft = get_existing_draft(sender_id)
                if draft:
                    cancel_booking_trial(bot_config["name"], draft["id"])
                consent_flow.cancel_for_phone(sender_id)
                refresh_week_sheet()
                refresh_all_bookings()
            else:
                draft = get_existing_trial_draft(sender_id, bot_config["name"])
                if draft:
                    cancel_booking_trial(bot_config["name"], draft["id"])
                    refresh_all_trials()

            clear_history(chat_id)
            send_text_message(
                channel,
                sender_id,
                "История разговора сброшена. Начнём заново! 🔄\n"
                "Сөйлесу тарихы тазаланды. Қайтадан бастайық! 🔄",
            )
            return

        logger.info(
            "Message from %s via bot %s (%s): %s",
            sender_id,
            bot_config["name"],
            phone_number_id,
            user_text[:80],
        )

        # Offer consent dialog in progress (booking held in awaiting_consent):
        # the message is an answer to it — consent, a Kaspi number — and never
        # goes to the LLM. See integrations/consent_flow.py.
        if bot_config["name"] == "dopsy_bot":
            consent_reply = consent_flow.handle_message(sender_id, user_text)
            if consent_reply is not None:
                append_message(chat_id, "user", user_text)
                append_message(chat_id, "assistant", consent_reply)
                send_text_message(channel, sender_id, consent_reply)
                return

        try:
            context = retrieve_context(user_text, bot_name=bot_config["name"])
            logger.info("[RAG] Retrieved %d chars of context for: %.80s", len(context), user_text)
        except Exception:
            logger.exception(
                "[RAG] Context retrieval failed for: %.80s — continuing without RAG context",
                user_text,
            )
            context = ""

        history = get_history(chat_id)
        logger.info("[LLM] History length: %d messages", len(history))

        # Academy only: a trial draft in progress and the question it waits on.
        trial_draft = None
        draft_lang = "kk"
        pending = None
        trial_intent = trial_lang = None
        # Academy only: greet on first contact and after a day of silence. Read
        # before a stale draft is abandoned (that wipes the chat, not the clock).
        last = last_activity(chat_id) if is_academy else None
        may_greet = last is None or now_almaty() - last >= timedelta(hours=GREET_AGAIN_AFTER_HOURS)

        def academy_reply(reply: str, lang: str | None = None, in_signup: bool | None = None) -> None:
            _send_academy_reply(
                channel, chat_id, sender_id, bot_config["name"], user_text, reply, history,
                may_greet=may_greet, lang=lang or trial_lang or draft_lang, intent=trial_intent,
                in_signup=bool(trial_draft) if in_signup is None else in_signup,
            )

        # 1. Booking handler (Bot 1 — Dopshy field rental)
        #
        # Two-LLM architecture:
        #   a) Active session → existing deterministic step handler
        #      (handles step_date, step_time, … step_confirm)
        #   b) No active session → LLM1 (intent + extraction) → LLM2 (process)
        #   c) If LLM2 returns None → fall through to legacy RAG/LLM pipeline
        if bot_config["name"] == "dopsy_bot":
            logger.info("[BOOKING] Checking booking branch for chat_id=%s", chat_id)

            _session = _pg.get_active_session("dopsy_bot", chat_id)

            if _session:
                # (a) Active booking session → deterministic step handler
                booking_reply = handle_booking_turn(
                    chat_id, phone_number_id, sender_id, user_text
                )
                if booking_reply is not None:
                    logger.info(
                        "[BOOKING] Session handler replied: %.120s", booking_reply,
                    )
                    append_message(chat_id, "user", user_text)
                    append_message(chat_id, "assistant", booking_reply)
                    send_text_message(channel, sender_id, booking_reply)
                    return

            # (a.5) Pre-LLM confirmation short-circuit.
            # When the user already has a draft with every required field filled,
            # a plain "да"/"растаймын"/"нет" is a confirm or cancel of THAT draft.
            # Handle it deterministically here so an LLM1 intent misclassification
            # (e.g. a bare "да" routed to `other`) can't drop a valid confirmation.
            # A message that isn't a yes/no word falls through to the LLM as before,
            # preserving the edit/continue path.
            _ready_draft = get_existing_draft(sender_id)
            if _ready_draft and LlmBookingFlowHandler.helper.is_ready_for_confirm(_ready_draft):
                _confirm = _confirm_intent(user_text)
                if _confirm in ("yes", "no"):
                    _lang = _infer_confirm_lang(user_text)
                    logger.info(
                        "[BOOKING] Pre-LLM confirm short-circuit (%s) for draft id=%s",
                        _confirm, _ready_draft["id"],
                    )
                    handler = LlmBookingFlowHandler()
                    reply = handler.handle(
                        {}, chat_id, user_text, sender_id, _lang, channel.provider
                    )
                    append_message(chat_id, "user", user_text)
                    _send_flow_reply(channel, sender_id, chat_id, handler, reply)
                    return

            # Button taps (date / field / time of day) go straight into the flow with NO
            # extractor run, so a bare "Вечер" can't be misrouted or given an LLM-guessed time.
            if _ready_draft and booking_buttons.is_button_tap(user_text, today_almaty()):
                handler = LlmBookingFlowHandler()
                reply = handler.handle(
                    {}, chat_id, user_text, sender_id, booking_buttons.tap_lang(user_text), channel.provider
                )
                append_message(chat_id, "user", user_text)
                _send_flow_reply(channel, sender_id, chat_id, handler, reply)
                return

            own_bookings = booking_repo.get_user_upcoming_bookings(sender_id)
            own_note = _own_bookings_note(own_bookings) if own_bookings else ""
            intent, lang = route_incoming_message(
                history, user_text,
                prompt=f"{INTENT_PROMPT}\n\n{own_note}{_ROUTER_OWN_BOOKINGS_RULE}" if own_note else None,
            )
            logger.info("[BOOKING] Intent detection replied, Intent is %s, lang=%s", intent, lang)

            free = booking.get_free_windows()
            availability_ctx = booking.format_availability_context(free, lang)
            logger.info("[BOOKING] Injecting availability context (%d free windows) into LLM call", len(free))
            context = f"{availability_ctx}\n\n{context}" if context else availability_ctx
            if own_note:
                context = f"{own_note}\n\n{context}"

            if intent == 'question_price':
                send_text_message(channel, sender_id, process_field_prices(lang))
                return

            elif intent == 'question_location':
                send_text_message(channel, sender_id, _LOCATION_MESSAGE)
                return

            elif intent in ['booking_new', 'booking_continue', 'question_slots']:
                if has_awaiting_payments(sender_id):
                    send_text_message(channel, sender_id,
                                      'Вы не можете создать новую бронь пока не оплатите предыдущую! \n'
                                      '\n----\n'
                                      'Осығын дейінгі брондарыңызды төлемей жаңа брондар қоя алмайсыз! \n')
                    clear_history(chat_id)
                    return
                extracted_data = extract_booking_details(history, user_text)
                logger.info("[BOOKING] Data Extracted: %s", extracted_data)
                if _is_about_paid_booking(intent, extracted_data, _ready_draft, own_bookings):
                    logger.info("[BOOKING] Message is about a confirmed booking — showing it")
                    reply = (f"{booking.format_user_booking_context(own_bookings, lang)}"
                             f"\n\n{_ANOTHER_BOOKING_HINT[lang]}")
                    append_message(chat_id, "user", user_text)
                    append_message(chat_id, "assistant", reply)
                    send_text_message(channel, sender_id, reply)
                    return
                handler = LlmBookingFlowHandler()
                reply = handler.handle(extracted_data, chat_id, user_text, sender_id, lang,
                                       channel.provider)
                append_message(chat_id, "user", user_text)
                logger.info("[LLM2] reply: %s", reply)
                _send_flow_reply(channel, sender_id, chat_id, handler, reply)
                return

            elif intent == 'booking_edit':
                logger.info("[EDIT] Intent booking_edit detected for %s", sender_id)
                extracted = extract_booking_details(history, user_text)

                target = get_existing_draft(sender_id)
                if target:
                    handler = LlmBookingFlowHandler()
                    reply = handler.handle(extracted, chat_id, user_text, sender_id, lang,
                                           channel.provider)
                    append_message(chat_id, "user", user_text)
                    _send_flow_reply(channel, sender_id, chat_id, handler, reply)
                    return

                diff = {}
                if extracted.get("date"):
                    diff["date"] = extracted["date"]
                if extracted.get("time_start"):
                    diff["time_start"] = extracted["time_start"]
                if extracted.get("time_end"):
                    diff["time_end"] = extracted["time_end"]
                if extracted.get("field"):
                    format_str = extracted["field"]
                    diff["format"] = format_str
                    diff["field"] = None
                    if format_str:
                        diff["field"] = LlmBookingFlowHandler()._resolve_field_id(format_str, diff)
                if extracted.get("players"):
                    diff["players"] = extracted["players"]
                if extracted.get("name"):
                    diff["customer_name"] = extracted["name"]
                reply = handle_edit_booking_request(chat_id, sender_id, diff)
                append_message(chat_id, "user", user_text)
                append_message(chat_id, "assistant", reply)
                send_text_message(channel, sender_id, reply)
                return

            elif intent == 'booking_status':
                logger.info("[BOOKING] Fetching user's own bookings")
                reply = booking.format_user_booking_context(own_bookings, lang)
                append_message(chat_id, "user", user_text)
                append_message(chat_id, "assistant", reply)
                send_text_message(channel, sender_id, reply)
                return

            elif intent == 'booking_cancel':
                logger.info("[BOOKING] Cancelling all drafts of the user")
                cancelled = booking_repo.cancel_draft_awaiting_payment(sender_id)
                clear_history(chat_id)
                refresh_all_bookings()
                refresh_week_sheet()
                send_text_message(channel, sender_id, _CANCEL_STATUS[cancelled])
                return

            # (c) Neither handled the message → fall through to RAG/LLM
            logger.info("[BOOKING] Two-LLM flow did not handle — falling through to RAG/LLM")

        else:
            # Academy bots (chatbot_2, dopsy_boxing) — mirrors the arena branch:
            #   (a) Active deterministic session → the old step handler finishes it
            #   (b) Otherwise → LLM1 (intent + extraction) → LLM2 (trial flow)
            #   (c) Questions and anything else → fall through to RAG/LLM
            bot_name = bot_config["name"]
            logger.info("[TRIAL] Checking trial branch for chat_id=%s", chat_id)

            # (a) A step-flow conversation started before the LLM flow, or a
            # cancel selection, must be allowed to finish; both flows write the
            # same draft row, so the session has to win while it exists. A row
            # left by the old session-based LLM flow is dropped there.
            session = _pg.get_active_session(bot_name, chat_id)
            if session:
                trial_reply = handle_trial_turn(
                    chat_id, phone_number_id, sender_id, user_text, bot_name
                )
                if trial_reply is not None:
                    logger.info(
                        "[TRIAL] Session handler replied: %.120s", trial_reply,
                    )
                    academy_reply(trial_reply, builder.detect_lang(user_text), in_signup=True)
                    return

            # A signup in progress is a draft row — like the arena, the LLM
            # flow keeps no session of its own.
            if _abandon_stale_trial_draft(chat_id, sender_id, bot_name):
                history = []
            trial_draft = _active_trial_draft(sender_id, bot_name)
            draft_lang = (trial_draft or {}).get("language") or "kk"

            # A link is never opened or answered by the LLM: it may be a fake
            # payment page, so the admin looks at it.
            if _URL_RE.search(user_text or ""):
                logger.info("[TRIAL] Link from %s — handing over to the admin", sender_id)
                academy_reply(_hand_over_to_admin(sender_id, bot_name))
                return

            pending = LlmTrialFlowHandler().pending_prompt(bot_name, trial_draft, draft_lang)
            bare_greeting_lang = is_bare_greeting(user_text)
            if bare_greeting_lang:
                # A plain hello needs no router call (and the router misses
                # transliterated Kazakh like «Салепетсизбе»).
                trial_intent, trial_lang = "greeting", bare_greeting_lang
            else:
                trial_intent, trial_lang = route_trial_message(
                    history, user_text, pending=pending,
                    # Router failure mid-signup keeps the message in the flow.
                    fallback=None if trial_draft else "other",
                )
                trial_lang = _kazakh_letters_lang(user_text, trial_lang)
            logger.info("[TRIAL] Intent detection replied, Intent is %s, lang=%s",
                        trial_intent, trial_lang)

            # Greetings, "who are you" and thanks get a fixed reply — mid-signup
            # the flow gives it, adding the question it is waiting on.
            if not trial_draft and trial_intent in ("greeting", "thanks", "bot_identity"):
                if trial_intent == "greeting":
                    handle_reply = (_GREETING if may_greet else _LISTENING).get(trial_lang, _GREETING["kk"])
                elif trial_intent == "bot_identity":
                    handle_reply = (
                        "Я бот-ассистент академии. Могу ответить на вопросы о тренировках "
                        "и помочь записаться на пробное занятие.\n\n"
                        "Мен академияның бот-ассистентімін. Жаттығулар туралы сұрақтарға "
                        "жауап беріп, сынақ сабағына жазуға көмектесемін."
                    )
                else:
                    handle_reply = _THANKS_REPLY.get(trial_lang, _THANKS_REPLY["kk"])
                academy_reply(handle_reply)
                return

            # Mid-signup the LLM sees only the classes this client fits, so a
            # "any other time on Friday?" isn't answered from every group's times.
            # At the class list the bot shows the classes itself, so the LLM
            # gets no times at all.
            choosing_class = LlmTrialFlowHandler().choosing_class(bot_name, trial_draft)
            fitting_ctx = LlmTrialFlowHandler().fitting_slots_context(bot_name, trial_draft)
            availability_ctx = fitting_ctx
            if choosing_class:
                availability_ctx = ""
            elif availability_ctx:
                logger.info("[TRIAL] Injecting this signup's fitting classes into LLM call")
            else:
                free = trial.get_trial_daytime(bot_config["name"], None)
                availability_ctx = trial.format_availability_context(free)
                logger.info("[TRIAL] Injecting availability context (%d free trial times) into LLM call", len(free))
            closed_ctx = trial.format_closed_dates_context(bot_name)
            if closed_ctx:
                availability_ctx = f"{closed_ctx}\n\n{availability_ctx}"
            context = f"{availability_ctx}\n\n{context}" if context else availability_ctx
            bot_content_ctx = _bot_content_context(bot_name)
            if bot_content_ctx:
                context = f"{context}\n\n{bot_content_ctx}"
            if trial_draft:
                # Who the signup is for and how far it got, from the saved
                # draft — the chat history alone may be stale or cut short.
                state_ctx = LlmTrialFlowHandler().draft_state_context(bot_name, trial_draft)
                if state_ctx:
                    context += f"\n\n{state_ctx}"
                # Last, so it is the final thing the LLM reads.
                context += (
                    "\n\nВАЖНО: идёт запись на пробное занятие. Ответь только на вопрос клиента, коротко, и "
                    "НЕ задавай в конце никаких вопросов и не предлагай выбрать — следующий шаг "
                    "записи бот добавит сам. Не перечисляй занятия, дни и время и не составляй своих "
                    "списков — нумерованный список бот покажет сам. О тренерах говори только о тех, "
                    "кто есть в занятиях этого клиента, без полного расписания, и не выбирай тренера за клиента."
                )

            if trial_draft:
                flow = LlmTrialFlowHandler()
                # «Тимурдың уақыттары?», «кешке бар ма?» at the class list: the
                # answer is the list itself, narrowed to that wish.
                if trial_intent == "question_schedule" and choosing_class:
                    trial_intent = "trial_continue"
                # The step shown after a side answer, not the same list the
                # last message already had.
                pending = shorten_repeated_list(
                    flow.pending_prompt(bot_name, trial_draft, draft_lang), history, draft_lang,
                )

            if trial_intent in _DECLINE_REPLIES:
                if trial_draft and trial_intent in _DECLINE_CANCELS:
                    trial_service.cancel_trial(bot_name, chat_id, trial_draft["id"], "client_declined")
                replies = _DECLINE_REPLIES[trial_intent]
                handle_reply = replies.get(trial_lang, replies["kk"])
                academy_reply(handle_reply)
                return

            if trial_draft:
                # "2." or "17:00" carries no language — keep the signup's own.
                if not _has_letters(user_text) or trial_intent in _SHORT_REPLY_INTENTS:
                    trial_lang = draft_lang
                handle_reply = _dispatch_in_trial_signup(
                    trial_intent, pending, chat_id, sender_id,
                    bot_name, user_text, history, trial_lang,
                )
                if handle_reply is not None:
                    academy_reply(handle_reply)
                    return
                # The question may have answered a step — show the one still open.
                trial_draft = _active_trial_draft(sender_id, bot_name)
                pending = shorten_repeated_list(
                    LlmTrialFlowHandler().pending_prompt(bot_name, trial_draft, draft_lang),
                    history, draft_lang,
                )

            if trial_intent in _ACADEMY_INFO_INTENTS:
                handle_reply = _with_pending(
                    _academy_info_reply(trial_intent, bot_config["name"], trial_lang), pending,
                )
                academy_reply(handle_reply)
                return

            if trial_intent == "question_schedule":
                # A factual "what's on Wednesday and Thursday" lookup, answered
                # with the real schedule regardless of whether a signup is in
                # progress. Only handled here when a weekday was actually named
                # — otherwise this falls through to RAG/LLM exactly as before.
                # Mid-signup, once the client's classes are known, the LLM
                # answers from those instead (fitting_ctx).
                weekdays = parse_weekdays(user_text) or parse_relative_weekdays(user_text)
                if weekdays and not fitting_ctx:
                    classes = trial.list_classes_by_weekday(bot_config["name"], weekdays)
                    handle_reply = _with_pending(trial.format_weekday_schedule(classes, trial_lang), pending)
                    academy_reply(handle_reply)
                    return
                # No weekday named: the whole week by group, from the DB — the
                # docs hold no class times and the LLM must not invent them.
                # Birth years in the question narrow it to those years' groups.
                years = {int(y) for y in re.findall(r"\b(20(?:0[5-9]|1\d|2[0-5]))\b", user_text or "")}
                summary = "" if (weekdays or fitting_ctx) else trial.format_week_schedule_summary(
                    bot_name, trial_lang, years or None,
                )
                if summary:
                    summary = _with_pending(summary, pending or _TRIAL_INVITE[trial_lang])
                    last_bot = next((m.get("content") for m in reversed(history or [])
                                     if m.get("role") == "assistant"), "")
                    # Already sent within 24h: a follow-up the summary can't
                    # narrow goes to the LLM rather than tripping the
                    # identical-reply guard (which only runs inside 24h).
                    if may_greet or _norm(summary) != _norm(last_bot):
                        academy_reply(summary)
                        return

            if trial_intent in ("trial_new", "trial_continue"):
                handle_reply = LlmTrialFlowHandler().handle(
                    chat_id, sender_id, bot_config["name"], user_text, history, trial_lang
                )
                academy_reply(handle_reply)
                return

            if trial_intent == "trial_cancel":
                handle_reply = handle_cancel_trial_request(chat_id, sender_id, bot_config["name"], trial_lang)
                academy_reply(handle_reply)
                return

            if trial_intent == "trial_status":
                handle_reply = handle_trial_status_request(sender_id, bot_config["name"], trial_lang)
                academy_reply(handle_reply)
                return

            if trial_intent == "trial_edit":
                handle_reply = handle_edit_trial_request(
                    chat_id, sender_id, {}, bot_config["name"], user_text, history, trial_lang
                )
                academy_reply(handle_reply)
                return

            if trial_intent == "human_help":
                handle_reply = _hand_over_to_admin(sender_id, bot_name)
                academy_reply(handle_reply)
                return

            # Voucher questions: the LLM answers from the full voucher guide only,
            # instead of the usual top-k chunks and availability.
            if trial_intent == "question_voucher":
                voucher_doc = intent_context(bot_name, trial_intent)
                if voucher_doc:
                    context = voucher_doc

            # Meaning unclear: ask once, then hand over to the admin — never let
            # the LLM guess.
            if trial_intent == "unclear":
                handle_reply = _academy_unclear_reply(history, trial_lang, pending)
                if _promises_admin(handle_reply):
                    _pause_for_admin(sender_id, bot_name)
                academy_reply(handle_reply)
                return

        if is_academy and not may_greet:
            context = f"{context}{_NO_GREETING_HINT}"

        # 4. Generate response
        reply, tool_call = get_ai_response(
            phone_number_id=phone_number_id,
            chat_id=chat_id,
            user_message=user_text,
            history=history,
            context=context,
        )
        logger.info("[LLM] Raw reply (%.120s) | tool_call=%s", reply, tool_call)

        if is_academy and _has_foreign_phone(reply, bot_config["name"]):
            logger.warning("[LLM] Academy reply named a foreign phone number — replaced: %.200s", reply)
            reply = _ACADEMY_UNCLEAR_REPLY.get(builder.detect_lang(user_text), _ACADEMY_UNCLEAR_REPLY["kk"])

        # 5a. Mid-signup the flow already owns the draft: starting a signup is
        # a no-op and an edit goes through the current step, which only resets
        # the chosen day when a slot-affecting field really changed.
        if tool_call and trial_draft:
            if tool_call["name"] == "start_trial":
                logger.info("[TRIAL] Ignoring start_trial tool — signup already in progress")
                tool_call = None
            elif tool_call["name"] == "edit_trial":
                flow = LlmTrialFlowHandler()
                edit_reply = flow.handle(
                    chat_id, sender_id, bot_config["name"], user_text, history, draft_lang
                )
                if flow.stalled:
                    edit_reply = _hand_over_to_admin(sender_id, bot_config["name"])
                if flow.handed_over or flow.stalled:
                    reply = edit_reply
                else:
                    reply = f"{reply}\n\n{edit_reply}" if reply else edit_reply
                tool_call = None
                pending = None

        # 5. LLM may have asked us to launch a deterministic sub-flow.
        if tool_call:
            handle_reply = reply
            if tool_call["name"] == "start_trial":
                lang = builder.detect_lang(user_text)
                logger.info("[TRIAL] LLM called start_trial tool — starting gated trial flow (lang=%s)", lang)
                handle_reply = LlmTrialFlowHandler().handle(
                    chat_id, sender_id, bot_config["name"], user_text, history, lang
                )

            elif tool_call["name"] == "edit_trial":
                logger.info("[EDIT] LLM called edit_trial tool — diff=%s", tool_call["args"])
                handle_reply = handle_edit_trial_request(
                    chat_id, sender_id, tool_call["args"], bot_config["name"], user_text, history, builder.detect_lang(user_text)
                )

            elif tool_call["name"] == "cancel_trial":
                logger.info("[CANCEL] LLM called cancel_trial tool")
                handle_reply = handle_cancel_trial_request(
                    chat_id, sender_id, bot_config["name"], builder.detect_lang(user_text)
                )

            reply = (reply + "\n\n" + handle_reply) if reply else handle_reply

        # 5b. A side question answered mid-signup: remind the pending step.
        elif pending:
            reply = _without_closing_question(reply)
            reply = f"{reply}\n\n{pending}" if reply else pending

        # Told the client the admin will contact them (rule 7, or the foreign
        # phone fallback above): the bot steps back until the admin is done.
        if is_academy and _promises_admin(reply):
            _pause_for_admin(sender_id, bot_config["name"])

        if is_academy:
            academy_reply(reply)
            return

        # 6. Save to history
        append_message(chat_id, "user", user_text)
        append_message(chat_id, "assistant", reply)

        # 7. Send reply
        if send_text_message(channel, sender_id, reply) is not None:
            logger.info("Replied to %s via bot %s", sender_id, bot_config["name"])

    except Exception as exc:
        logger.exception("Error handling message: %s", exc)
        # Best-effort fallback reply
        try:
            phone_number_id = config.resolve_inbound_phone_number_id(
                payload.provider,
                payload.business.phone_number_id,
                payload.business.phone,
            )

            bot_config = config.get_bot_config(phone_number_id)

            if sender_id and bot_config:
                send_text_message(
                    channel,
                    sender_id,
                    "Произошла ошибка. Попробуйте позже или свяжитесь с администратором.\n"
                    "Қате орын алды. Кейінірек немесе әкімшімен хабарласыңыз.",
                )
        except Exception:
            pass


def _refresh_booking_sheet(booking: dict, state: str) -> None:
    """Push a booking's current state to the flat Bookings sheet (background)."""
    row = {
        "id": booking["id"],
        "field": booking["field"],
        "date": booking["date"],
        "time_start": booking["time_start"],
        "time_end": booking["time_end"],
        "customer_name": booking.get("customer_name", ""),
        "players": booking.get("players"),
        "state": state,
        "notes": "",
    }

    def _run():
        try:
            upsert_booking_row(row)
        except Exception as exc:
            logger.error("[PAYMENT] Sheet update failed for booking id=%s: %s", booking["id"], exc)

    threading.Thread(target=_run, daemon=True).start()


def _already_confirmed_reply(phone: str) -> str | None:
    """Reply to a receipt whose booking is already confirmed, or None if there is none."""
    paid = [b for b in booking_repo.get_user_upcoming_bookings(phone) if b["state"] == "confirmed"]
    if not paid:
        return None
    return (
        "✅ Спасибо! Ваша бронь уже подтверждена.\n"
        f"{booking.format_user_booking_context(paid, 'ru')}\n\n— — —\n\n"
        "✅ Рахмет! Броніңіз расталған.\n"
        f"{booking.format_user_booking_context(paid, 'kk')}"
    )


def _handle_payment_receipt(channel: OutboundChannel, sender_phone: str,
                            media: WhatsAppMedia | None = None) -> None:
    """
    Called when a user sends a document (assumed to be a payment receipt).
    Finds their most recent awaiting_payment booking, confirms it via the
    service layer, and refreshes Google Sheets in the background.
    """
    booking = booking_repo.get_awaiting_payment_booking(sender_phone)

    if not booking:
        # ApiPay usually confirms the payment before the client sends the PDF.
        paid_reply = _already_confirmed_reply(sender_phone)
        if paid_reply:
            logger.info("[PAYMENT] Document from %s — booking already confirmed", sender_phone)
            send_text_message(channel, sender_phone, paid_reply)
            return
        logger.info("[PAYMENT] Document from %s — no awaiting_payment booking found", sender_phone)
        send_text_message(
            channel,
            sender_phone,
            "У вас нет активной брони. Если это ошибка, свяжитесь с администратором."
            "\n\nСізде белсенді бронь табылмады. Егер бұл қателік болса администратормен хабарласыңыз.",
        )
        return

    # TRANSITIVE BOOKING: use combined price of both bookings for payment validation
    combined_price = booking_repo.get_transitive_total_price(booking["id"])
    if combined_price is not None:
        booking["price_total"] = combined_price

    # Download the receipt PDF and validate it before confirming.
    pdf = download_media(channel, media) if media else None
    if not pdf:
        logger.warning("[PAYMENT] Could not download media for booking id=%d", booking["id"])
        send_text_message(
            channel, sender_phone,
            "Не удалось загрузить чек. Пожалуйста, отправьте PDF-чек ещё раз.\n"
            "Чекті жүктеу мүмкін болмады. PDF-чекті қайта жіберіңіз.",
        )
        return

    result = payment_validation.validate_receipt(booking, pdf)

    if not result["ok"]:
        booking_service.reject_payment(booking["id"], result["reason"], result["parsed"])
        logger.info("[PAYMENT] Booking id=%d receipt rejected: %s", booking["id"], result["code"])
        send_text_message(
            channel, sender_phone,
            _format_payment_reject_message(result["code"], result["parsed"], booking),
        )
        return

    res = booking_service.submit_payment_proof(
        booking["id"], parsed=result["parsed"], proof_media_id=media.id
    )
    if not res["ok"]:
        msg = ("Этот чек уже был использован. Свяжитесь с администратором.\n"
               "Бұл чек бұрын қолданылған. Әкімшімен хабарласыңыз."
               if res["code"] == "PAYMENT_DUPLICATE"
               else "Не удалось подтвердить оплату. Свяжитесь с администратором.\n"
                    "Төлемді растау мүмкін болмады. Әкімшімен хабарласыңыз.")
        logger.error("[PAYMENT] submit_payment_proof failed for id=%d: %s", booking["id"], res)
        send_text_message(channel, sender_phone, msg)
        return

    logger.info("[PAYMENT] Booking id=%d confirmed for phone=%s", booking["id"], sender_phone)

    _refresh_booking_sheet(booking, "confirmed")

    booking_date = booking["date"]
    ts = str(booking["time_start"])[:5]
    te = display_end_time(booking["time_end"])  # show an end-of-day 23:59 as 00:00
    price_line = fmt_price(booking["price_total"]) if booking.get("price_total") else ""

    paid = float(result["parsed"].get("amount") or 0)
    total = float(booking.get("price_total") or 0)
    remainder = max(0, total - paid)
    remainder_ru = f"\n💳 Остаток к оплате: {fmt_price(remainder)} — при желании можно оплатить заранее." if remainder > 0 else ""
    remainder_kk = f"\n💳 Төлем қалдығы: {fmt_price(remainder)} — қаласаңыз алдын ала төлей аласыз." if remainder > 0 else ""

    send_text_message(
        channel,
        sender_phone,
        f"✅ Оплата получена! Бронь подтверждена.\n\n"
        f"📅 {booking_date}\n"
        f"⏰ {ts}–{te}\n"
        f"⚽ {booking['format']}\n"
        f"💰 {price_line}"
        f"{remainder_ru}\n\n"
        f"Ждём вас! 🙌\n\n"
        f"— — —\n"
        f"✅ Төлем қабылданды! Брондау расталды.\n\n"
        f"📅 {booking_date}\n"
        f"⏰ {ts}–{te}\n"
        f"⚽ {booking['format']}\n"
        f"💰 {price_line}"
        f"{remainder_kk}\n\n"
        f"Сізді күтеміз! 🙌",
    )
