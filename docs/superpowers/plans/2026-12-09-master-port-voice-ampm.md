# Port to master, Voice for All Bots, AM/PM Clarification — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The booking-time improvements run on `master`; voice notes work in all three bots with no stubs; ambiguous hours («ертең сағат 9») get a morning/evening question with buttons.

**Architecture:** New branch `feat/booking-time-master` from `origin/master`; booking-time commits are cherry-picked with conflicts resolved onto master's code; voice and the gpt-5.5 switch are re-implemented on master's structures (`IncomingWhatsAppMessage`, `OutboundChannel`, `download_media(channel, media)`, Meta + YCloud providers). The AM/PM check is a pure helper in `utils.py` plus one extractor flag and one branch in `LlmBookingFlowHandler.handle()`.

**Tech Stack:** Python 3.12, Flask, OpenAI SDK (chat completions + audio transcriptions), PostgreSQL, pytest.

**Spec:** `docs/superpowers/specs/2026-12-09-master-port-voice-ampm-design.md` (and its parent `docs/superpowers/specs/2026-12-09-booking-time-understanding-design.md`)

## Global Constraints

- Base is `origin/master`. Never merge/push/open a PR — the controller asks the user first.
- Old branch `feat/booking-time-understanding` (on stale `main`) is the SOURCE of commits; do not modify it.
- All "now" from `utils.now_almaty()`. Every user-facing string in `ru` and `kk`.
- gpt-5.5 rejects `temperature`; every chat-completions call uses `reasoning_effort="none"` (required for function tools) and no `temperature`/`max_tokens` (`max_completion_tokens` is fine).
- Test DB: container `dopshy-test-pg` on port **55433** (never 55432 — another project). Test command (zsh, inline):
  `POSTGRES_DSN=postgresql://dopshy:changeme@localhost:55433/dopshy_test POSTGRES_MAX_CONN=60 OPENAI_API_KEY=x WHATSAPP_TOKEN=x WHATSAPP_SECOND_TOKEN=x WHATSAPP_VERIFY_TOKEN=x WHATSAPP_PHONE_NUMBER_ID_BOT_1=1 WHATSAPP_PHONE_NUMBER_ID_BOT_2=2 WHATSAPP_PHONE_NUMBER_ID_BOT_3=3 YCLOUD_API_KEY_1=x YCLOUD_API_KEY_2=x YCLOUD_FROM_BOT_1=x YCLOUD_FROM_BOT_2=x YCLOUD_FROM_BOT_3=x poetry run pytest <paths> -q -p no:randomly`
  (if `master`'s `config.py` requires more env vars, add dummy values and record them in the report). Judge by diffing the FAILED set against the master baseline file the controller provides.
- Eval: `PYTHONPATH=. poetry run python scripts/eval_time_extraction.py` from the repo root WITHOUT dummy env (real `.env`); never print the key.
- Commits end with a blank line + `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`; `git add` only touched files; no `git stash` (a user stash exists).

## Review Focus

1. YCloud audio message whose payload has `link` but the media `id` is absent → `download_media` returns None (it checks `media.id` first) → must fall back gracefully, and the voice test for YCloud must cover the real payload shape. → Task 3 `test_ycloud_audio_parsed`.
2. Academy bot receives a voice note mid trial-signup → transcript must go through the same path as typed text (trial session continues). → Task 3 `test_academy_voice_reaches_text_pipeline`.
3. «сегодня в 9» at 22:00 (both 09:00 and 21:00 passed) → no question; existing past-time handling. «12» → candidates 12:00 / 00:00. → Task 4 `test_ampm_candidates_*`.
4. Button reply «21:00–23:00» must not be mistaken for the earlier-start button (`_EARLIER_BTN_RE`) and must be read by the extractor as an explicit range with flag false. → Task 4 `test_ampm_button_title_not_earlier_button` + eval case.
5. Ambiguity flag true but extractor gives 24h form (e.g. «21:00»), or hour 13–23 → never ask. → Task 4 `test_ampm_ignored_for_24h_hours`.

---

### Task 1: Port booking-time commits onto master

**Files:** whatever the cherry-picks touch: `utils.py`, `tests/test_booking_times.py`, `scripts/eval_time_extraction.py`, `tests/eval/time_cases.json`, `chat/tools/arena_tools.py`, `handlers/extractor.py`, `chat/system_prompts/sp_1.py`, `tests/test_extractor_schema.py`, `handlers/llm_booking_flow.py`, `tests/test_llm_flow_times.py`, `integrations/sweeper.py`, `tests/test_sweeper_history.py`, `app.py`, `docs/superpowers/**`.

**Interfaces:**
- Produces on master: `utils.resolve_booking_times(...)`, extractor key `duration_minutes`, `LlmBookingFlowHandler._resolve_times(target, extracted, user_message)`, `T["ask_end_time"|"ask_start_time"]`, `integrations.sweeper.cancel_expired_row(b)`, the eval harness (41 cases).

- [ ] **Step 1:** `git fetch origin && git checkout -b feat/booking-time-master origin/master`.
- [ ] **Step 2:** Cherry-pick, in order, from the old branch: `26fa5c9 fa8c68d 81936a9 23dc2bb 18eb943 da93819 79f8d2b 85b0ed9 abfe95b 5ea5c3e f58a798`. SKIP `369e476` (voice+models, redone in Tasks 2–3) and `b53a319` (voice mime, redone in Task 3). Resolve conflicts by applying each commit's INTENT to master's current code (master's `llm_booking_flow.py`, `sp_1.py`, `extractor.py`, `app.py` sweeper differ); never drop master behaviour. If `handlers/extractor.py` on master lacks `reasoning_effort`, keep master's call as is here (Task 2 migrates models).
- [ ] **Step 3:** Run the ported unit tests (`tests/test_booking_times.py tests/test_extractor_schema.py tests/test_llm_flow_times.py tests/test_sweeper_history.py`) → all pass; full suite → FAILED set ⊆ master baseline.
- [ ] **Step 4:** Eval → record the line (the extractor still runs on master's model; ≥ 38/41 expected; Task 2 re-measures).
- [ ] **Step 5:** Report each conflict and how it was resolved (file, what master had, what the commit wanted, result).

---

### Task 2: gpt-5.5 on master

**Files:** `config.py` (`MODEL_NAME`, `EXTRACTOR_MODEL`, `INTENT_MODEL` = `"gpt-5.5"`; new `TRANSCRIBE_MODEL = "gpt-4o-transcribe"`), every `chat.completions.create` call (`chat/llm.py` ×5, `handlers/academy_extractor.py`, `handlers/extractor.py`, plus any `git grep` finds).
- Test: `tests/test_model_params.py` (create)

- [ ] **Step 1: Failing test** `test_no_temperature_in_chat_calls`: parse every `.py` under `chat/`, `handlers/`, `integrations/` with `ast`; for each call whose attribute chain ends in `completions.create`, assert no `temperature`/`max_tokens` keyword and that `reasoning_effort` is passed. Plus `test_models_are_gpt_5_5`.
- [ ] **Step 2:** Run → FAIL. **Step 3:** Migrate every call. **Step 4:** Run → PASS; full-suite diff vs baseline.
- [ ] **Step 5:** Live smoke (real `.env`, one call each, don't print the key): `route_incoming_message`, `route_trial_message` (or master's academy router), the academy extractor, `extract_booking_details`, `get_ai_response` for each of the 3 bots → no API errors; paste short outputs.
- [ ] **Step 6:** Eval twice → 41/41 expected; any miss: show returned values.
- [ ] **Step 7:** Commit `feat: switch all chat models to gpt-5.5 (reasoning_effort none)`.

---

### Task 3: Voice notes in all bots, stubs removed

**Files:** `integrations/providers/meta.py`, `integrations/providers/ycloud.py` (parse `audio`), `chat/llm.py` (`transcribe_audio`), `handlers/message_handler.py`, `handlers/whatsapp_client.py` (only if `download_media` cannot fetch a YCloud audio with a link but no id).
- Test: `tests/test_voice_notes.py` (create)

**Interfaces:**
- Produces: `transcribe_audio(audio: bytes, mime_type: str | None = "audio/ogg") -> str` in `chat/llm.py` (port the logic of old commit `b53a319`: base mime from `split(";")[0]`, ext map ogg/mpeg→mp3/mp4→m4a/aac/amr/wav/x-wav/webm, unknown→ogg, `None`→ogg; model `config.TRANSCRIBE_MODEL`); providers set `payload.media = WhatsAppMedia(id, link, mime_type)` for `msg_type == "audio"` (Meta voice notes are type `audio` with `audio.voice: true`).

- [ ] **Step 1: Failing tests** (mock OpenAI and HTTP; no network):
  - `test_meta_audio_parsed` / `test_ycloud_audio_parsed` — provider parsers turn a real-shaped audio webhook into `message_type == "audio"` with media id/link/mime_type (use the real payload shapes: Meta `messages[0].audio {id, mime_type, voice}`; YCloud `whatsappInboundMessage.audio {id?, link, mime_type}` — check master's ycloud parser for field names).
  - `test_bot1_voice_reaches_booking_pipeline` — Bot 1 audio → `download_media` stub returns bytes → `transcribe_audio` stub returns «завтра в 20:00 на 2 часа» → the same downstream function a text message reaches is called with that text; no "только текст" reply sent.
  - `test_academy_voice_reaches_text_pipeline` — same for an academy bot (Bot 2 and Bot 3 parametrized); no «не могу прослушать» reply.
  - `test_voice_failure_sends_fallback` — download None or transcription raises → bilingual fallback sent, pipeline not reached.
  - `test_academy_video_still_gets_reply` — `video` → the reworded video-only reply.
  - `test_transcribe_audio_mime` — mpeg → `voice.mp3`/`audio/mpeg`; `"audio/ogg; codecs=opus"` → `voice.ogg`/`audio/ogg`; `None` → ogg.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3: Implement.** In `handle_incoming_message`, BEFORE the academy non-text branch and the Bot-1 non-text reply: if `msg_type == "audio"` (and `"voice"` if a provider emits it): mark as read, download, transcribe; on success continue as a text message (set the variables the rest of the function reads, e.g. `msg_type = "text"` and the text field, so academy and Bot-1 paths treat it as typed text); on failure send RU+KZ «Не удалось распознать голосовое сообщение, напишите, пожалуйста, текстом. / Дауыстық хабарламаны тану мүмкін болмады, мәтінмен жазыңызшы.» and return. Log `[VOICE] Transcribed from %s: %.80s`.
  Remove `audio`/`voice` from `_ACADEMY_VOICE_VIDEO_TYPES` (rename to a video-only constant) and replace its reply with exact copy: «Кешіріңіз, бейне хабарламаларды көре алмаймын 🙏 Сұрағыңызды мәтінмен жазыңыз немесе дауыстық хабарлама жіберіңіз — бірден жауап беремін.\n\n–––\n\nИзвините, я не могу посмотреть видеосообщения 🙏 Напишите, пожалуйста, вопрос текстом или отправьте голосовое — я сразу отвечу.» Bot 1 generic non-text reply becomes exact: «Извините, я понимаю только текстовые и голосовые сообщения. Напишите, пожалуйста, текстом или отправьте голосовое. / Кешіріңіз, мен тек мәтіндік және дауыстық хабарламаларды түсінемін. Мәтінмен жазыңыз немесе дауыстық хабарлама жіберіңіз.»
- [ ] **Step 4:** Run → PASS; full-suite diff vs baseline.
- [ ] **Step 5:** Commit `feat(voice): transcribe voice notes in all bots (Meta + YCloud), remove voice stubs`.

---

### Task 4: Morning/evening clarification

**Files:** `utils.py` (`ampm_candidates`), `chat/tools/arena_tools.py` + `handlers/extractor.py` + `chat/system_prompts/sp_1.py` (flag), `handlers/llm_booking_flow.py` (question + buttons), `tests/eval/time_cases.json` (cases + optional `expect.time_ampm_ambiguous`), `scripts/eval_time_extraction.py` (compare that key when present).
- Test: `tests/test_ampm.py` (create)

**Interfaces:**
- Produces: `utils.ampm_candidates(date_str: str, time_start: str, time_end: str | None, now: datetime) -> list[tuple[str, str | None]]` — for an hour h in 1–12 returns the readings (h, h+12; 12 → 12 and 0) shifted together with the end (same offset, modulo 24h), keeping only those whose start is still in the future for `date_str` (a start before 06:00 on today counts as tonight via the existing night rule — use `resolve_booking_times` semantics, do not duplicate them); returns `[]` for hours 0 or 13–23. Extractor key `time_ampm_ambiguous: bool` (strict, required).
- `LlmBookingFlowHandler._ampm_question(self, target: dict, extracted: dict, lang: str) -> str | None` — when `extracted["time_ampm_ambiguous"]` and `len(ampm_candidates(...)) == 2`: sets `target["time_start"] = target["time_end"] = None` and returns `self.buttons.get_buttons(T["ask_ampm"][lang], titles)` where titles are `"HH:MM–HH:MM"` (en dash) or `"HH:MM"`; else None. Called in both branches of `handle()` right after `_resolve_times`, before saving; when it returns a question, save the draft (without times) and return the question.
- `T["ask_ampm"]`: ru `"⏰ Уточните, пожалуйста: утро или вечер?"`, kk `"⏰ Нақтылаңызшы: таңертең бе, әлде кешке ме?"`.

- [ ] **Step 1: Failing tests** (`now` tz-aware Asia/Almaty 2026-12-09):
  - `test_ampm_candidates_future_date` («2026-12-10», "09:00", "11:00", now 15:00) → `[("09:00","11:00"),("21:00","23:00")]`
  - `test_ampm_candidates_one_left_today` («2026-12-09», "10:00", None, now 14:30) → `[("22:00", None)]`
  - `test_ampm_candidates_none_left` («2026-12-09», "09:00", None, now 22:00) → `[]` (both passed; 21:00 < 22:00)
  - `test_ampm_candidates_twelve` («2026-12-10», "12:00", None, now 15:00) → `[("12:00",None),("00:00",None)]`
  - `test_ampm_ignored_for_24h_hours` ("21:00" → `[]`; "00:30" → `[]`)
  - `test_ampm_question_two_buttons` — handler with extracted flag true, target date 2026-12-10, ts 09:00, te 11:00 → reply contains «утро или вечер», both titles «09:00–11:00» and «21:00–23:00», target times cleared.
  - `test_ampm_no_question_when_flag_false` and `test_ampm_no_question_when_one_candidate`.
  - `test_ampm_button_title_not_earlier_button` — `_EARLIER_BTN_RE.search("21:00–23:00") is None`.
- [ ] **Step 2:** Run → FAIL.
- [ ] **Step 3: Extractor flag.** Schema `time_ampm_ambiguous` (boolean, RU+KZ description) in `required`; `empty_result` → False. Prompt (both halves): true only when the client's start hour is written as 1–12 without a time-of-day marker (утра/дня/вечера/ночи/таңертең/түсте/кешке/түнде…) and not as a 24h time (13–23 or a leading zero like 09:00); still return the best `time_start` as today; a reply that picks one of the bot's offered options (e.g. «21:00–23:00») is NOT ambiguous.
- [ ] **Step 4:** Implement `ampm_candidates`, `_ampm_question`, wire into `handle()`.
- [ ] **Step 5:** Run → PASS; full-suite diff.
- [ ] **Step 6: Eval.** Add cases (and teach the script to compare `time_ampm_ambiguous` when present in `expect`): «ертең сағат 9-дан бастап екі сағат» → flag true; «завтра в 9 вечера» → flag false, ts 21:00; «завтра 21:00-23:00» → false; history assistant «⏰ Уточните, пожалуйста: утро или вечер?» + text «21:00–23:00» → false, 21:00, 23:00; «завтра в 7 утра на час» → false, 07:00, 08:00. Run twice → all pass (any miss: returned values + rule fix, max 2 iterations, never copy eval text into the prompt).
- [ ] **Step 7:** Commit `feat(booking): ask morning or evening for ambiguous hours`.
