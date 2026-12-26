"""OpenAI GPT-4.1 integration."""
import config
import json
import logging


# Shared instrumented client: the agent-test console traces model, system
# prompt, tokens and latency for every call made through it.
from chat.openai_client import client as _client
from chat.conversation import Message
from chat.system_prompts.sp_1 import INTENT_PROMPT
from chat.tools.arena_tools import SELECT_INTENT_LLM
from chat.tools.academy_tools import (
    EDIT_TRIAL_TOOL,
    CANCEL_TRIAL_TOOL,
    SELECT_TRIAL_INTENT_LLM,
)

logger = logging.getLogger(__name__)

_AUDIO_EXT = {"ogg": "ogg", "mpeg": "mp3", "mp4": "m4a", "aac": "aac", "amr": "amr",
              "wav": "wav", "x-wav": "wav", "webm": "webm"}


def transcribe_audio(audio: bytes, mime_type: str | None = "audio/ogg") -> str:
    """Speech-to-text for WhatsApp audio messages. Auto-detects RU/KZ."""
    mime = (mime_type or "audio/ogg").split(";")[0].strip().lower()
    ext = _AUDIO_EXT.get(mime.split("/")[-1], "ogg")
    result = _client.audio.transcriptions.create(
        model=config.TRANSCRIBE_MODEL,
        file=(f"voice.{ext}", audio, mime),
    )
    return result.text.strip()


def get_ai_response(
        phone_number_id: str,
        chat_id: str,
        user_message: str,
        history: list[Message],
        context: str,
) -> tuple[str, dict | None]:
    """
    Build the full prompt with RAG context and conversation history,
    then call GPT-4o-mini.

    Returns:
        (reply_text, tool_call)
        tool_call is None if the LLM produced a plain reply, otherwise a dict
        of shape {"name": "start_booking" | "edit_booking", "args": {...}}.
        The handler dispatches on `name` to launch the corresponding flow.
    """
    is_dopsy = config.BOT_CONFIGS[phone_number_id]["name"] == "dopsy_bot"
    system_content = config.BOT_CONFIGS[phone_number_id]["system_prompt"]

    # Inject factual field list for Bot 1 so the LLM never hallucinates field formats
    if is_dopsy and config.BOOKING_FIELDS:
        formats = sorted({f["format"] for f in config.BOOKING_FIELDS})
        fields_lines = "\n".join(f"  - {fmt}" for fmt in formats)
        system_content += f"\n\n--- Доступные размеры полей ---\n{fields_lines}\n---"

    if context:
        system_content += f"\n\n--- База знаний / Білім базасы ---\n{context}\n---"

    messages = [{"role": "system", "content": system_content}]
    messages.extend(history)
    messages.append({"role": "user", "content": user_message})

    kwargs = dict(
        model=config.MODEL_NAME,
        messages=messages,
        temperature=0.2 if is_dopsy else 0.6,
        reasoning_effort="none",
        max_completion_tokens=1024,
    )
    if not is_dopsy:
        # start_trial retired: trial_new / trial_continue reach LlmTrialFlowHandler
        # through the intent router, before this call happens.
        kwargs["tools"] = [EDIT_TRIAL_TOOL, CANCEL_TRIAL_TOOL]
        kwargs["tool_choice"] = "auto"

    response = _client.chat.completions.create(**kwargs)
    msg = response.choices[0].message
    preamble = (msg.content or "").strip()

    if msg.tool_calls:
        for tc in msg.tool_calls:
            name = tc.function.name
            if name in ("edit_trial", "cancel_trial"):
                args: dict = {}
                if name in ("edit_trial"):
                    try:
                        args = json.loads(tc.function.arguments or "{}")
                    except json.JSONDecodeError:
                        logger.warning(
                            "[LLM] edit_booking returned unparseable arguments: %r",
                            tc.function.arguments,
                        )
                        args = {}
                return preamble, {"name": name, "args": args}

    return preamble, None


def get_booking_reply(
        user_text: str,
        booking_context: str,
        system_hint: str = "",
) -> str:
    """
    Generate a natural-language reply for booking-related queries.
    Responds in the same language the user wrote in (Russian or Kazakh).
    """
    system_content = (
        "Ты — ассистент по бронированию футбольных полей «Допши». "
        "Всегда отвечай на том языке, на котором написал пользователь (русский или казахский). "
        "Будь кратким и дружелюбным. Не придумывай информацию. "
        "ВСЕГДА обращайся к клиенту только на «вы», никогда не переходи на «ты», "
        "даже если клиент пишет неформально. "
        "Клиентке ӘРҚАШАН тек «сіз» деп қарата сөйле, ешқашан «сен» деп ауыспа, "
        "клиент бейресми жазса да."
    )
    if system_hint:
        system_content += f"\n\nИнструкция: {system_hint}"
    if booking_context:
        system_content += f"\n\n--- Данные о бронировании ---\n{booking_context}\n---"

    response = _client.chat.completions.create(
        model=config.MODEL_NAME,
        messages=[
            {"role": "system", "content": system_content},
            {"role": "user", "content": user_text},
        ],
        temperature=0.5,
        reasoning_effort="none",
        max_completion_tokens=400,
    )
    return response.choices[0].message.content.strip()


def get_question_reply(lang: str, template: str, history: list, actor: str | None = None,
                       audience: str | None = None) -> str:
    """The trial signup question `template`, phrased for this chat: about the
    client for `actor` "self", about the child for "other", neutral when None.
    `audience` is the draft's stored group ("adult" / "child" / None); when set
    it decides the wording over anything the chat history suggests."""
    group = {
        "adult": "Группа записи (из сохранённой заявки): ВЗРОСЛАЯ. Занимается взрослый. "
                 "Никогда не упоминай ребёнка, детей, школу, школьную смену, детский сад или родителей "
                 "(ни «бала», ни «мектеп», ни «ата-ана»). Говори с клиентом как со взрослым, напрямую. ",
        "child": "Группа записи (из сохранённой заявки): ДЕТСКАЯ. Занимается ребёнок. "
                 "Не упоминай взрослую группу. ",
    }.get(audience, "")
    if group:
        group += ("Группа взята из сохранённой заявки — это факт. Если история чата ниже ему "
                  "противоречит или в ней чего-то не хватает, верь заявке, а не истории. ")
    who = {
        "self": "Клиент записывает САМ СЕБЯ — спрашивай о нём самом («ваше имя», «сколько вам лет»), "
                "никогда не о ребёнке. ",
        "other": "Клиент записывает ребёнка — спрашивай о ребёнке, никогда не имя самого клиента. ",
    }.get(actor, "Неизвестно, кто записывается — спрашивай нейтрально, не упоминая ни ребёнка, ни "
                 "самого клиента («Как зовут того, кто будет заниматься?», «Кім қатысады, есімі кім?»). ")
    if audience == "adult" and actor == "other":
        # Someone signing up another adult: ask about that person, not a child.
        who = ("Клиент записывает другого взрослого — спрашивай о том, кто будет заниматься "
               "(«Как зовут того, кто будет заниматься?», «Сколько ему/ей лет?»), "
               "никогда не о ребёнке и не имя самого клиента. ")
    system_content = (
        "Ты — ассистент спортивной академии и ведёшь запись на пробное занятие. "
        "Не обращайся к клиенту по имени. "
        "Задай клиенту ОДИН короткий вежливый вопрос с тем же смыслом, что и шаблон ниже. "
        f"{group}"
        f"{who}"
        "Не пересказывай клиенту его же просьбу. "
        "Если последнее сообщение клиента — не ответ на предыдущий вопрос бота, сначала коротко и тепло откликнись "
        "на него (одной фразой, без советов и фактов), затем задай вопрос. "
        "Не добавляй фактов, списков, вариантов ответа и других вопросов. "
        "Обращайся только на «вы» («сіз»). "
        "О себе говори только в мужском роде: «понял», а не «поняла» или «понял(а)». "
        "Весь ответ — на одном языке: в казахском ответе «Түсіндім», а не «Понял». "
        "Не здоровайся. "
        "Откликайся естественно и коротко («Рад это слышать», «Хорошо»), без шаблонных фраз вроде "
        "«Рад вашему сообщению». "
        "Если клиент поправляет тебя — признай это («Понял», «Түсіндім»), не начинай с «Хорошо»/«Жақсы». "
        f"Отвечай только на {'русском' if lang == 'ru' else 'казахском'} языке.\n\n"
        f"Шаблон: {template}"
    )
    messages = [{"role": "system", "content": system_content}] + [
        {"role": m["role"], "content": m["content"]}
        for m in history[-6:] if m.get("role") in ("user", "assistant") and m.get("content")
    ]
    response = _client.chat.completions.create(
        model=config.MODEL_NAME,
        messages=messages,
        temperature=0.3,
        reasoning_effort="none",
        max_completion_tokens=100,
    )
    return response.choices[0].message.content.strip()


def route_incoming_message(history: list, user_message: str,
                           prompt: str | None = None,
                           tool: dict | None = None) -> tuple[str, str]:
    """Classify the intent and language of the latest user message.

    Defaults to the arena classifier. The academy bots pass sp_academy's
    TRIAL_INTENT_PROMPT with SELECT_TRIAL_INTENT_LLM — a different intent enum
    over the same call shape. "other" remains the failure value in both enums.

    Returns:
        (intent, lang) — intent is one of the strict enum values ("other" on failure),
        lang is "ru" or "kk".
    """
    prompt = prompt or INTENT_PROMPT
    tool = tool or SELECT_INTENT_LLM

    messages = [{"role": "system", "content": prompt}]
    messages.extend(history)
    messages.append({"role": "user", "content": user_message})

    try:
        response = _client.chat.completions.create(
            model=config.INTENT_MODEL,
            temperature=0,
            reasoning_effort="none",
            messages=messages,
            tools=[tool],
            tool_choice={"type": "function",
                         "function": {"name": tool["function"]["name"]}}
        )

        tool_calls = response.choices[0].message.tool_calls
        if not tool_calls:
            return "other", "ru"

        raw_args = tool_calls[0].function.arguments
        if not raw_args:
            return "other", "ru"

        data = json.loads(raw_args)
        return data.get("type", "other"), data.get("lang", "ru")

    except Exception as err:
        logging.error(f"route_incoming_message failed: {err}")
        return "other", "ru"


def route_trial_message(
    history: list,
    user_message: str,
    pending: str | None = None,
    fallback: str | None = "other",
) -> tuple[str | None, str]:
    """Classify the latest academy/QA bot message into a strict trial intent.

    `pending` is the question the bot is waiting on during a signup; it lets
    the router tell an answer from a side question. `fallback` is returned
    when classification fails — None lets a mid-signup caller keep the
    message in the flow instead of treating it as "other".
    """
    system_content = (
        "You route WhatsApp messages for academy trial signup bots. "
        "Use greeting for a greeting or small talk and nothing else — e.g. hello/hi/привет/сәлем/"
        "салем/Сәлеметсіз бе/Ассалаумағалейкум/саламатсыз ба/че там/как дела. "
        "Use thanks for thanks or a plain acknowledgement and nothing else — e.g. спасибо/рахмет/"
        "понял/понятно/түсіндім/ок/хорошо. "
        "Use bot_identity for questions about the bot itself — e.g. 'что это за бот', 'кто ты', "
        "'что ты умеешь', 'сен кімсің', 'не істей аласың'. "
        "A greeting that comes with a request is that request: 'Здравствуйте, хочу записаться' is trial_new. "
        "Return one intent only. Use trial_new when the user wants to sign up, "
        "try a child/group trial class, join child/group training, or asks to come to a trial. "
        "Asking to hear about the trial class in general (often from an ad) is trial_new too — "
        "e.g. 'Сынақ жаттығуы туралы білгім келеді', 'сынақ сабағы туралы айтып беріңізші', "
        "'хочу узнать про пробное занятие', 'расскажите о пробной тренировке'. "
        "When the bot's latest message invited the client to sign up for the trial class and the client "
        "agrees — e.g. 'да', 'иә', 'давайте', 'хочу', 'хорошо', 'жарайды', 'жазылайық' — that is trial_new, "
        "not thanks or unclear. "
        "Signing up for the adult group (17–60) is a signup like any other: trial_new, or "
        "trial_continue mid-signup — e.g. 'ересектер тобына жазылғым келеді', 'хочу во взрослую "
        "группу', 'Мен 25 жастамын, сынақ сабағына жазылғым келеді', 'мне 30 лет, хочу на пробное', "
        "'да, для себя с нуля'. "
        "Do not use trial_new or trial_continue for individual, personal, one-on-one, "
        "or consultation-only threads; use question_personal_training instead. "
        "Use question_schedule/price/location/age/trial_rules for factual questions. "
        "A factual question (price, schedule, address, age, what to bring) is one of these, never "
        "trial_new, even if it mentions the trial class or the client also wants to join — e.g. "
        "'сколько стоит пробное?', 'где вы находитесь?', 'с какого возраста берёте?', "
        "'сынақ сабағы қанша тұрады?', 'неше жастан аласыздар?'. "
        "Use question_personal_training for personal/individual/one-on-one training questions. "
        "Use question_adult_training for factual questions about the adult group that do not "
        "ask to book — e.g. 'ересектерге бокс бар ма?', 'ересектер тобының кестесі қандай?', "
        "'есть бокс для взрослых?', 'жұмыстан кейін келуге бола ма?'. "
        "Use question_child_training for factual child group questions that do not yet ask to book, "
        "including who the trainers are — e.g. 'тренерлер кім?', 'кто тренирует детей?'. "
        "A question asked mid-signup (about trainers, other times, the schedule) is a question, "
        "never trial_continue — e.g. 'жұма күнге басқа уақыттар жоқ па?'. "
        "Use question_payment for payment method/payment day questions, question_discounts for discounts/promotions, "
        "and question_contacts for phone/address/contact questions. "
        "Use question_invoice when the user asks to be sent an invoice, bill or payment "
        "details — e.g. 'шот жіберіңіз', 'маған шот жіберіңіз', 'төлемге шот керек', "
        "'скиньте счёт', 'выставьте счёт', 'реквизиты для оплаты'. This is never "
        "trial_status or trial_cancel. "
        "Use question_voucher for anything about a voucher (ваучер, Qosymsha, ED24, "
        "госзаказ, перевод/ауысу по ваучеру from another section, исторический ваучер, "
        "очередь на ваучер / ваучер кезегіне тұру, Kezek сайты, which provider or trainer "
        "to choose, voucher application status/approval, mistakes made while applying, "
        "documents or steps for voucher enrolment) — e.g. 'ваучермен ауысуға бола ма', "
        "'ваучерді қалай ауыстырамын', 'как перевести ваучер к вам', 'у нас есть ваучер', "
        "'ваучерді қай сайттан рәсімдеймін', 'қай жаттықтырушыны таңдаймын', "
        "'ваучерге өтінім бердім', 'ваучер қашан мақұлданады', 'өтінім беру кезінде қате жібердім', "
        "'Local Academy тізімде жоқ', 'я подал заявку на ваучер, что дальше'. "
        "A voucher application is never trial_status or unclear. "
        "This is never question_payment or trial_new, even if they also want to join. "
        "Use trial_continue only when the user is clearly providing missing signup details "
        "for an already-started child/group trial signup, such as child name, birth year, "
        "experience, school shift, or preferred date/time. "
        "Use trial_status when the user asks about a signup they already have — e.g. "
        "'мои занятия', 'какие у меня есть пробные', 'моя запись', 'когда у меня занятие', "
        "'жазылымым', 'менің сабағым' — this is a lookup, not a new signup, even if the "
        "wording overlaps with trial_new. "
        "Use trial_cancel when the user wants to cancel or withdraw an existing signup — "
        "e.g. 'хочу отменить', 'отмените запись', 'больше не хочу заниматься', 'бас тартамын'. "
        "Only the latest message counts: a cancellation earlier in the history does not make "
        "a later greeting, thanks or question trial_cancel. "
        "Use trial_edit when the user wants to change a detail of an existing signup — "
        "e.g. 'перенесите на другое время', 'поменяйте дату', 'измените имя ребенка'. "
        "Use human_help when they ask for an administrator or a live person — e.g. "
        "'маған адам жауап берсін', 'соедините с администратором' — when they are irritated that the "
        "bot repeats itself or does not understand — e.g. 'вы мне опять это пишете', 'я же уже "
        "написала', 'түсінбейсіз бе' — "
        "and when the message "
        "is something staff must act on today about the child's safety or attendance — e.g. "
        "'бүгін баламды әжесі алып кетеді', 'сегодня ребёнка заберёт папа', "
        "'балам бүгін келмейді'. "
        "Use decline_distance when the client says the academy is too far for them — e.g. "
        "'Сіздер бізден алыссыздар', 'бізге алыс екен', 'біз келмейміз, алыс екен', 'далеко от нас'. "
        "Use decline_later when they put it off — e.g. 'кейін хабарласамын', 'ойланып көрейік', "
        "'подумаем', 'позже напишу', 'пока не можем'. "
        "Use decline when they say they won't come or don't need it, with no other reason — e.g. "
        "'келмейміз', 'керек емес', 'не придём', 'не нужно'. "
        "A decline is never trial_continue, question_location or unclear. "
        "Use confirm_yes or confirm_no only as told below for a pending confirmation. "
        "Use unclear when you cannot tell what the user means: garbled or random text, "
        "a fragment with no clear question or request, or a message whose meaning is "
        "ambiguous even with the conversation history. Do not use unclear for greetings, "
        "thanks, or a short answer to the bot's own question. "
        "Detect Russian as ru and Kazakh as kk. Kazakh is often typed in Russian letters and "
        "misspelled — 'Салеметсизбе', 'Салепетсизбе', 'Растап койдым', 'Сатып алды', 'канша турады', "
        "'кай уакытта', 'жаксы', 'рахмет' — that is kk, not ru and not unclear: read it as the Kazakh "
        "it spells ('Растап койдым' = I confirmed, 'Сатып алды' = bought)."
    )
    if pending:
        system_content += (
            " The client is in the middle of a trial signup. The bot's pending question was:\n"
            f"{pending}\n"
            "Use trial_continue only if the message answers that question or changes signup data — "
            "choosing the children's or adult group ('1', '2', 'ересектер тобы', 'балалар тобы'), "
            "picking an option from a numbered list by its number, date or time ('2', '2.', "
            "'1 17:00 орта', '17:00 ге') answers it, and so does a wish for a day or time "
            "('ертеңге болса жақсы болар еді', 'давайте на завтра', 'кешкі уақыт ыңғайлы'). "
            "A bare yes or no ('да', 'иә', 'жарайды', 'нет', 'жоқ') answers it too. "
            "So does a wish or a complaint about the classes offered, by time, day or trainer — "
            "e.g. 'маған кешкі уақыттар керек', 'түстен кейін болмай ма', 'мынау чисто Тимур ғо, "
            "кешкі уақыттар емес', 'после обеда можно?', 'Мадидің жаттығулары'. "
            "But when the pending question asks the client to confirm the signup: "
            "use confirm_yes when they agree — e.g. 'да', 'иә', 'иә, бәрі дұрыс', 'всё верно', "
            "'хорошо', 'ага', 'жарайды', 'подтверждаю', 'растаймын' — and confirm_no when they refuse "
            "or cancel and name no change — e.g. 'нет', 'жоқ', 'жоқ, рахмет', 'отмена', "
            "'хочу отменить все', 'бас тартамын'. "
            "A refusal that names a change is trial_continue, and so is a request to change something — "
            "e.g. 'нет, давайте в 17:00', 'нет, ему оказывается 9', 'поменяйте время'. "
            "A question is never confirm_yes or confirm_no, and a '?' makes the message a question: "
            "'да?' only asks back, so it is unclear. So are 'жұма күнге басқа уақыттар жоқ па?' and "
            "'кстати можешь дать информацию по тренерам?' questions. "
            "'ок', 'понятно' and 'рахмет' are confirm_yes only when the bot's latest message shows the "
            "signup details (it has 📋). When it answered a side question instead, they acknowledge "
            "that answer, even if it ended by asking to confirm: thanks. "
            "A question about the schedule, trainers, prices, etc. is NOT trial_continue, even if it "
            "mentions a day or a trainer from the options."
        )
    messages = [{"role": "system", "content": system_content}]
    messages.extend(history)
    messages.append({"role": "user", "content": user_message})

    try:
        response = _client.chat.completions.create(
            model=config.INTENT_MODEL,
            temperature=0,
            reasoning_effort="none",
            messages=messages,
            tools=[SELECT_TRIAL_INTENT_LLM],
            tool_choice={"type": "function", "function": {"name": "route_trial_message"}},
        )

        tool_calls = response.choices[0].message.tool_calls
        if not tool_calls:
            return fallback, "ru"

        raw_args = tool_calls[0].function.arguments
        if not raw_args:
            return fallback, "ru"

        data = json.loads(raw_args)
        return data.get("type", fallback), data.get("lang", "ru")

    except Exception as err:
        logging.error(f"route_trial_message failed: {err}")
        return fallback, "ru"
