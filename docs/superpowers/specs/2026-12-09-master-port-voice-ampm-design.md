# Port to master, voice for all bots, morning/evening clarification — design

Date: 2026-12-09 · Builds on `2026-12-09-booking-time-understanding-design.md`

## Why

The booking-time work was built on the stale local `main`. Production runs `master`
(203 commits ahead; heavily rewritten `message_handler.py`, Meta + YCloud channels).
On `master`, voice notes hit two stubs: academy bots reply «не могу прослушать голосовые
и видео», Bot 1 replies «могу распознавать только текст». And for «ертең сағат 9» the bot
guesses 09:00 when the client may mean 21:00.

## Decisions (approved by the user)

1. **Port.** New branch from `origin/master`; carry over the booking-time commits
   (resolver, eval, extractor rules, flow wiring, sweeper history clear, fixes, docs).
   Re-do (not cherry-pick) the voice and model-upgrade work on master's structures.
   Model upgrade = every `chat.completions.create` on master (incl. academy extractor and
   trial router) moves to gpt-5.5 with `reasoning_effort="none"` and no `temperature`;
   transcription model `gpt-4o-transcribe`.
2. **Voice in all three bots, no stubs.** Both providers (Meta, YCloud) parse `audio`
   messages into `WhatsAppMedia` (id, link, mime_type). The handler downloads via the
   existing `download_media(channel, media)`, transcribes, and continues exactly like a
   text message (booking for Bot 1, trial signup/RAG for academies). On download or
   transcription failure: the existing bilingual "couldn't recognise, please type" reply
   (error handling, not a stub). Video notes keep a polite reply, reworded to mention
   only video and to invite text or voice. Bot 1's generic non-text reply now says it
   understands text and voice.
3. **Morning/evening clarification (Bot 1 booking flow).** When the client's start hour is
   1–12 written without a time-of-day marker (утра/дня/вечера/ночи, таңертең/түсте/кешке/
   түнде) and not in unambiguous 24h form (13–23, or leading zero like 09:00), and BOTH
   readings (h and h+12; for 12: 12:00 and 00:00) are still in the future for the booking
   date, the bot does not guess: it stores no times and asks
   «⏰ Уточните, пожалуйста: утро или вечер?» / «⏰ Нақтылаңызшы: таңертең бе, әлде кешке ме?»
   with two buttons, e.g. `09:00–11:00` / `21:00–23:00` (end shown when known or derived
   from a duration; otherwise just `09:00` / `21:00`). If only one reading is in the future,
   it is used without asking (today 14:30 «на 10» → 22:00, as now). The extractor reports
   the ambiguity as a boolean; the code checks the clock and builds the buttons.

## Non-goals

Video-note transcription (needs ffmpeg), academy trial-time clarification, audio size cap,
CLAUDE.md edits (user approves separately).

## Verification

Unit tests per task; full suite FAILED-set diff against a fresh `master` baseline;
eval (`scripts/eval_time_extraction.py`) stays 41/41 after the port and gains cases for the
ambiguity flag; mocked end-to-end voice tests for both providers and all three bots.
