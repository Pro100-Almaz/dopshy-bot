# Booking time understanding — design

Date: 2026-12-09 · Scope: Bot 1 (Dopshy), LLM booking flow

## Why

Clients write booking times in their own words. When the format isn't `HH:MM-HH:MM`
the bot re-asks for a time the client already gave ("Укажите время начала и окончания"),
which irritates clients and loses bookings. A sample of production conversations
(`conversations.db` on the `dopsy` server, ~50 re-asks where the client had sent numbers)
shows five failure types:

| # | Client writes | What breaks |
|---|---|---|
| 1 | Duration: «19:30 5х5 1 сағатқа», «в 21:00 на полтора часа», «на 22:00 по времени 2:30» | extractor returns no `time_end` → generic re-ask |
| 2 | Start only: «ертенге 20:00», «12 де барамыз» | generic template re-ask; known start is not echoed back |
| 3 | Typos: «21:00-23-00», «19:00-21:000», «22:00-00.00», «21:00:23:00» | not recognised at all |
| 4 | Time before date, across messages: «23:00-00:30 6 ға 6» → «31/07/26» | time from the earlier message is lost |
| 5 | Night bookings: «бүгін 03:00-05:00» (said in the evening), «четверг→пятница түні 23:30-01:00» | rejected as "time already passed" |

## Goals

- Types 1–5 get a correct reply: either the right booking or exactly one short, specific follow-up question.
- A repeatable check over real client messages so we can see the improvement and stop regressions.

## Non-goals

- The legacy step-by-step flow (`handlers/sessions/booking_session.py`, strict `TIME_RANGE_RE`).
  Only reached through old `booking_sessions` rows; not changed.
- Bots 2 and 3 (trial flow).
- Rewriting re-ask messages with an LLM (approach B, rejected).

## Anti-goals

- The bot must never *invent* an end time. Without a stated end or duration it asks.
- No silently booking the wrong night: the night date-shift must only apply to early-morning
  hours that have already passed today.

## Approaches

- **A. Teach the extractor + smart follow-up (chosen).** Add a duration field to the
  extraction schema, compute the missing end/start in code, add prompt rules for typos,
  night phrasing and earlier messages; replace the generic re-ask with one that echoes what is known.
- B. LLM-written follow-ups. More natural wording, but unpredictable and does not fix types 1–4.
- C. Regex pre-normalisation before the extractor. Too brittle for mixed RU/KZ free text.

## Design

1. **Duration** — `EXTRACT_DATA_LLM` (`chat/tools/arena_tools.py`) gets `duration_minutes`
   (int|null): «на 2 часа» → 120, «полтора часа», «1 жарым сағат» → 90, «2:30 мин» → 150.
   The extractor prompt (`sp_1.py`, RU + KZ parts) stops forbidding this one computation:
   it reports duration, code does the arithmetic.
2. **Compute the missing time in code** (`handlers/llm_booking_flow.py`), *after* merging with
   the draft, so a start saved earlier combines with a duration sent later:
   start + duration → end (wraps past midnight); end − duration → start.
   Duration is not stored in the DB (no column); the extractor re-reads it from history.
3. **Smart follow-up** — rule 6 (`provide_both_times`) becomes two messages:
   start known → «Начало в 20:00. До скольки или на сколько часов?»;
   end known → «До 23:00. Во сколько начало?» (RU + KZ). Examples in `ask_time` /
   `write_time` mention «с 19 до 21» and «в 19 на 2 часа».
4. **Prompt rules** — typos (`23-00`, `21:000`, `00.00`, `21:00:23:00` = a range); if the
   latest message has no time, take it from the client's earlier messages in history (type 4);
   «ночь с четверга на пятницу» / «түні»: date = the evening's day if start ≥ 12:00,
   the next day if start is after midnight.
5. **Night date shift** (type 5) — in the LLM flow, before the past-time check: if
   `date == today` and `time_start < 06:00` and that time has already passed today, move
   the date to tomorrow instead of rejecting. Shared helper in `utils.py` next to
   `is_past_booking_time`.

## Verification ("harness")

- **Replay eval**: `tests/eval/time_cases.json`, ~40 anonymised real client messages (with
  short history where relevant) and expected `date`/`time_start`/`time_end`, plus a script
  `scripts/eval_time_extraction.py` that runs them through the live extractor + the
  post-processing with a frozen "now" and prints a pass rate. Run before and after; not part of
  `pytest` (costs API calls).
- **Unit tests** for the pure parts: duration arithmetic (incl. midnight wrap), night shift
  boundaries (05:59 vs 06:00, not-yet-passed time stays today), new follow-up branch.

## Left to the builder

Exact wording of the new messages, the eval case list, where the duration helper lives.
