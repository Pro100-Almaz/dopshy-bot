# Booking by buttons + website push (Bot 1)

Date: 2026-12-15 · Branch: `feat/booking-buttons`

## Why

When a client asks "есть свободные слоты?", the bot dumps a wall of bilingual
text (every free window for 7 days) and asks them to type a date, time, and
format. Typing a time range on a phone is where clients get stuck. The goal is
better conversation quality: get the client to book on the website, where
everything is a tap and their data is already filled in. If they stay in the
chat, they should mostly tap, not type.

## Goals

1. **Push the website first.** The first answer to a slots/booking question
   comes with a real "Забронировать" link button (WhatsApp `cta_url`) that opens
   the prefilled website booking page.
2. **Autofill the website:** phone (already sent), plus the date/time/field
   collected so far (already sent), plus the client's **name from their last
   booking** (new).
3. **Chat path by buttons**, in this order:
   1. **Date:** 3 buttons, *Сегодня · Завтра · Послезавтра*, plus the text "or
      write another date".
   2. **Field:** up to 3 buttons, `Поле 1 (6x6)` / `Поле 2 (5x5)` / `Поле 3 (5x5)`.
   3. **Time of day:** *Утро · День · Вечер*.
   4. **Time:** the bot lists that field's free windows in that part of the
      day; the client **types** the time (e.g. `19:00–21:00`).
   After that the existing flow continues unchanged (name → confirm → payment).

## Non-goals

- Picking the exact time from a list message. The client types it (user's choice).
- WhatsApp Flows (native forms), and reviving `handlers/sessions/booking_session.py`.
- Academy bots (2, 3).
- Changing how the website handles the prefill.

## Anti-goals (failure even if it "works")

- Offering a button for a field or time of day that has no free time.
- Forcing button steps on a client who already typed everything ("завтра 19–21
  на 5x5" must go straight to the slot check, like today).
- The link failing in a way that breaks or delays the chat reply. It stays
  best-effort, as it is today.
- Spamming the link: it stays once per chat per 24h (`claim_offer`).

## Constraints

- WhatsApp: at most 3 reply buttons, each title ≤ 20 characters, body ≤ 1024
  characters. **A single message can't have both reply buttons and a `cta_url`
  button**, so the website push is its own message, sent just before the
  question.
- Both providers (Meta and YCloud) must work. `send_text_message` already sends
  any JSON body as `interactive`. YCloud support for `cta_url` must be checked
  against their docs before building on it.
- Russian and Kazakh labels. Taps are parsed deterministically with regexes,
  never by the LLM. That is the pattern the existing `_FIELD_BTN_RE` /
  `_FORMAT_BTN_RE` / earlier-start buttons use.
- Opening hours are 00:00–23:59 (stage `.env`), so the time-of-day buckets
  must cover the night.
- Timezone: every "today" goes through `utils.today_almaty()`.

## Approaches considered

- **A. Extend the current chat booking flow (picked).** Change
  `_evaluate_and_respond` so that a date with no field gives field buttons, and
  a date + field with no time gives time-of-day buttons; route `question_slots`
  into the same flow. It touches the least code, keeps one booking flow, and
  keeps the recent time-understanding fixes.
- B. Revive the deterministic step machine in `booking_session.py`. It's
  already scripted, but that would mean two flows that drift apart, and it lacks
  the am/pm and duration fixes.
- C. WhatsApp Flows forms. A large separate build, YCloud support is unclear,
  and it competes with the website we want to push.

## Design

### Entry: the `question_slots` intent (`message_handler.py`)
Replace the text dump. Hand the message to `LlmBookingFlowHandler.handle()` (as
`check_slots` already does when a date was given), so a draft exists and the
next tap continues the booking. With no date, the flow answers with the date
buttons.

### Website push
`_with_platform_link` keeps its rules (once per 24h, skip at the confirm step,
skip when the requested slot is taken), but instead of prepending text it
produces a separate `cta_url` interactive message sent **before** the reply:
body = the existing `_NOTES` text minus the inline URL and the
"continue here" tail; button = "Забронировать" / "Брондау". It applies on
every entry to the booking flow, including `question_slots`.

If `cta_url` can't be sent (provider error), fall back to today's text note
prepended to the reply.

### Autofill name
When building the prefill payload with no `customer_name` from the draft, look
up the name on the client's most recent booking by phone (a read in
`integrations/postgres.py` / the booking repo) and send it.

### Step 1: date buttons
Shown when the flow has no date (replacing `ask_date_priority`'s plain
question). Titles carry the date so a tap parses without the LLM:
`Сегодня 15.12`, `Завтра 16.12`, `Послезавтра 17.12` (kk: `Бүгін 15.12`,
`Ертең 16.12`, `Бүрсігүні 17.12`). A regex for `\d{2}\.\d{2}` maps a tap to an
ISO date in the next 7 days. The body says "или напишите другую дату". Days
with no free time are left out. If none of the 3 is free, fall back to today's
text list of available dates.

### Step 2: field buttons
`date` set, no `field`, no time → buttons for the fields with any free window
that day, titled exactly `Поле N (fmt)` / `Алаң N (fmt)`, so the existing
`_FIELD_BTN_RE` handling picks the tap up as `explicit_field`. One free field:
skip this step and say which field it is. No free fields: the existing
"no slots that date" reply.

### Step 3: time-of-day buttons
`date` + `field`, no time → buttons for the buckets where that field has free
time. **Buckets (my call, adjust freely):** Утро 06:00–12:00, День
12:00–18:00, Вечер 18:00–06:00 (covers the night; labelled `Вечер/ночь` if it
fits in 20 characters). One non-empty bucket: skip straight to step 4.

### Step 4: typed time
A bucket tap (regex on the bucket labels, only when a draft has date + field
and no time) replies with that field's free windows clipped to the bucket,
plus the existing `ask_time` prompt. Nothing new is stored: the next typed time
is read with that reply in the history, like any other message, so the am/pm
logic applies unchanged.

## Left to the builder

- How the second (link) message is plumbed out of `handle()`: e.g. returning
  a list, or a side-channel the handler sends first. Keep `handle()`'s other
  callers working.
- Exact wording of new `T` strings (ru/kk), within the 20/1024 character limits.
- Tests: tap parsing (date/field/bucket, ru/kk), button filtering by free time,
  the skip-when-one-option rules, typed-everything bypass, and link message
  ordering/fallback.

## Rollout / blockers

- **Stage backend has no `PLATFORM_BOOKING_URL`**, so every prefill request
  returns 503 and no link has been sent (verified 2026-12-15). Set it in
  `/srv/dopshy-backend/.env` and restart `backend_app`. The bot side
  (`PLATFORM_HANDOFF_ENABLED=1`, URL, key) is already configured.
- Confirm that the `dopsy` host is stage, not prod, before changing it.
