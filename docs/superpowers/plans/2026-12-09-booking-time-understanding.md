# Booking Time Understanding Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Bot 1 stops re-asking for a booking time the client already gave (durations, start-only, typos, time-before-date) and stops rejecting tonight's after-midnight bookings as "past".

**Architecture:** The LLM extractor additionally reports `duration_minutes`; one pure function `utils.resolve_booking_times()` turns (date, start, end, duration, now) into a final (date, start, end), including the night date-shift. `LlmBookingFlowHandler.handle()` calls it after merging with the draft, before saving. The generic "give start and end" re-ask splits into two messages that echo what is known. A replay eval over real client messages measures the extractor + resolver end to end.

**Tech Stack:** Python 3.12, OpenAI chat completions (strict function tool), psycopg2/PostgreSQL, pytest.

**Spec:** `docs/superpowers/specs/2026-12-09-booking-time-understanding-design.md`

## Global Constraints

- Scope is Bot 1 LLM flow only: `handlers/llm_booking_flow.py`, `handlers/extractor.py`, `chat/tools/arena_tools.py`, `chat/system_prompts/sp_1.py`, `utils.py`. Do not touch `handlers/sessions/*` or Bots 2/3.
- The bot never invents an end time: without a stated end or duration, `time_end` stays `None`.
- Night shift applies only when `date == today`, `time_start < 06:00`, `time_start <= now`, and `now >= 06:00`.
- Accepted `duration_minutes`: 30 ≤ d ≤ 720; anything else is ignored (treated as `None`).
- Times are `"HH:MM"` strings, dates `"YYYY-MM-DD"` strings; "now" always comes from `utils.now_almaty()` (never `datetime.now()`).
- Every user-facing string exists in both `ru` and `kk`.
- Test command (needs the disposable DB, see Task 1 Step 0):
  `POSTGRES_DSN=postgresql://dopshy:changeme@localhost:55432/dopshy_test POSTGRES_MAX_CONN=60 OPENAI_API_KEY=x WHATSAPP_TOKEN=x WHATSAPP_SECOND_TOKEN=x WHATSAPP_VERIFY_TOKEN=x WHATSAPP_PHONE_NUMBER_ID_BOT_1=1 WHATSAPP_PHONE_NUMBER_ID_BOT_2=2 WHATSAPP_PHONE_NUMBER_ID_BOT_3=3 YCLOUD_API_KEY_1=x YCLOUD_API_KEY_2=x YCLOUD_FROM_BOT_1=x YCLOUD_FROM_BOT_2=x YCLOUD_FROM_BOT_3=x poetry run pytest <path> -q -p no:randomly`
  — check the pass/skip counts; "all skipped" means the env is wrong, not green.
- Lint: `~/.pyenv/versions/3.13.1/bin/ruff check <files>` — no new errors versus `master`/`main` on touched files.
- Commit messages end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. `git add` only the files the task names.

## Review Focus

1. Explicit date typed just after midnight («27.06 00:00-02:00» sent at 00:30 on 27.06) → must NOT shift to 28.06 (now < 06:00). → Task 1 test `test_night_no_shift_when_now_is_night`.
2. Duration crossing midnight (22:00 + 150 min) → end `00:30`, downstream transitive logic already handles end < start. → Task 1 `test_duration_wraps_midnight`.
3. LLM returns a nonsense duration (0, -60, 1440) → ignored, bot asks for the end. → Task 1 `test_duration_out_of_range_ignored`.
4. Draft already 19:00–21:00, client writes «давай на 3 часа» → 19:00–22:00, not the stale 21:00. → Task 4 `test_new_duration_overrides_stale_end`.
5. Client gives a fresh explicit end in the same turn as a duration from history → explicit end wins. → Task 4 `test_explicit_end_beats_duration`.

---

### Task 1: `resolve_booking_times` pure resolver

**Files:**
- Modify: `utils.py` (add next to `is_past_booking_time`)
- Test: `tests/test_booking_times.py` (create)

**Interfaces:**
- Produces: `resolve_booking_times(date_str: str | None, time_start: str | None, time_end: str | None, duration_minutes: int | None, now: datetime) -> tuple[str | None, str | None, str | None]` returning `(date_str, time_start, time_end)`; module constant `NIGHT_CUTOFF = time(6, 0)`.

- [ ] **Step 0: Start the disposable test DB (once per session)**

```bash
docker run -d --rm --name dopshy-test-pg -e POSTGRES_USER=dopshy -e POSTGRES_PASSWORD=changeme -e POSTGRES_DB=dopshy -p 55432:5432 postgres:16
sleep 3 && docker exec dopshy-test-pg psql -U dopshy -c "CREATE DATABASE dopshy_test" && docker exec dopshy-test-pg psql -U dopshy -d dopshy_test -c "CREATE EXTENSION btree_gist"
```
Expected: `CREATE DATABASE`, `CREATE EXTENSION`. If the container already exists, reuse it.

- [ ] **Step 1: Write the failing tests** (`now` = tz-aware `datetime(2026,12,9,H,M,tzinfo=ZoneInfo("Asia/Almaty"))`)

```python
def test_duration_fills_end():            assert resolve_booking_times("2026-12-10","19:30",None,60,NOW15) == ("2026-12-10","19:30","20:30")
def test_duration_fills_start_from_end(): assert resolve_booking_times(None,None,"12:00",90,NOW15) == (None,"10:30","12:00")
def test_duration_wraps_midnight():       assert resolve_booking_times("2026-12-09","22:00",None,150,NOW15)[2] == "00:30"
def test_explicit_end_kept():             assert resolve_booking_times(None,"19:00","21:00",180,NOW15) == (None,"19:00","21:00")
@pytest.mark.parametrize("d", [0, -60, 29, 721, 1440, None])
def test_duration_out_of_range_ignored(d): assert resolve_booking_times(None,"19:00",None,d,NOW15) == (None,"19:00",None)
def test_no_times_untouched():            assert resolve_booking_times("2026-12-10",None,None,120,NOW15) == ("2026-12-10",None,None)
def test_night_shift_tonight():           assert resolve_booking_times("2026-12-09","03:00","05:00",None,NOW22)[0] == "2026-12-10"
def test_night_shift_boundary_0559():     assert resolve_booking_times("2026-12-09","05:30","07:00",None,NOW22)[0] == "2026-12-10"
def test_no_shift_at_0600():              assert resolve_booking_times("2026-12-09","06:00","08:00",None,NOW22)[0] == "2026-12-09"
def test_no_shift_daytime_past():         assert resolve_booking_times("2026-12-09","10:30","12:00",None,NOW15)[0] == "2026-12-09"
def test_no_shift_future_date():          assert resolve_booking_times("2026-12-11","03:00","05:00",None,NOW22)[0] == "2026-12-11"
def test_night_no_shift_when_now_is_night(): assert resolve_booking_times("2026-12-09","00:00","02:00",None,NOW0030)[0] == "2026-12-09"
def test_night_shift_after_duration():    assert resolve_booking_times("2026-12-09","03:00",None,120,NOW22) == ("2026-12-10","03:00","05:00")
```
(`NOW15`=15:00, `NOW22`=22:00, `NOW0030`=00:30 on 2026-12-09.)

- [ ] **Step 2: Run** `<test command> tests/test_booking_times.py` → FAIL (ImportError).
- [ ] **Step 3: Implement `resolve_booking_times` in `utils.py`.** Duration first (fill end from start, else start from end, only when the other is missing; arithmetic on minutes modulo 1440), then night shift on the resulting start. Stdlib only.
- [ ] **Step 4: Run** → all PASS.
- [ ] **Step 5: Commit** `git add utils.py tests/test_booking_times.py && git commit -m "feat(booking): resolve duration and night date for booking times"`

---

### Task 2: Replay eval harness + baseline

**Files:**
- Create: `tests/eval/time_cases.json`, `scripts/eval_time_extraction.py`

**Interfaces:**
- Consumes: `handlers.extractor.extract_booking_details(history, text) -> dict`; `utils.resolve_booking_times(...)` (Task 1).
- Produces: `poetry run python scripts/eval_time_extraction.py [--min PCT]` printing one line per case and a final `PASS n/N (p%)`; exit code 1 if `p < --min` (default 0).

Case format: `{"id": str, "now": "YYYY-MM-DDTHH:MM", "history": [{"role","content"}...], "text": str, "expect": {"date"?: str|null, "time_start"?: str|null, "time_end"?: str|null}}` — only keys present in `expect` are compared. Script freezes "now" by monkeypatching `utils.now_almaty` to return the case's `now` in `Asia/Almaty`, calls the extractor, then `resolve_booking_times(d["date"], d["time_start"], d["time_end"], d.get("duration_minutes"), now)`. Runs cases in a `ThreadPoolExecutor(8)` (patch is global, so group cases by `now` and run each group under its own patch, or run sequentially — implementer's call). Needs the real `OPENAI_API_KEY` from `.env`.

- [ ] **Step 1: Write `tests/eval/time_cases.json` with exactly these cases** (anonymised production messages + regression cases; default now `2026-12-09T15:00`, a Wednesday):

| id | now | history (user/assistant) | text | expect |
|---|---|---|---|---|
| kz_start_only | 15:00 | – | брат ертенге 20:00 броньдап койш да | date 2026-12-10, ts 20:00, te null |
| kz_dur_1h | 15:00 | – | 19:30 5х5 1 сағатқа | ts 19:30, te 20:30 |
| typo_dash_end | 15:00 | – | 21:00-23-00 | ts 21:00, te 23:00 |
| typo_colon_sep | 15:00 | – | 21:00:23:00? 5*5 | ts 21:00, te 23:00 |
| typo_000 | 15:00 | – | Бүгін  19:00-21:000 | date 2026-12-09, ts 19:00, te 21:00 |
| typo_dot_midnight | 15:00 | – | 22:00-00.00 сегодня | date 2026-12-09, ts 22:00, te 00:00 |
| ru_fri_1_5h | 15:00 | – | 5х5 в пятницу в 21:00 на полтора часа | date 2026-12-11, ts 21:00, te 22:30 |
| ru_dur_2_30 | 15:00 | – | Так 5 на 5 давайте сегодня на 22:00 По времени  2:30 мин | date 2026-12-09, ts 22:00, te 00:30 |
| ru_date_dur | 2026-08-30T12:00 | – | Хотел бы забронировать на 6 сентября 14:00 2 часа | date 2026-09-06, ts 14:00, te 16:00 |
| ru_date_start_only | 2026-08-30T12:00 | – | 6 сентября на 13:00 | date 2026-09-06, ts 13:00, te null |
| kz_dur_then_end | 2026-12-09T08:00 | user «Брат 1 жарым сағат ка» / assistant «Укажите время начала и окончания.» | 12 ге дейін | ts 10:30, te 12:00 |
| time_then_date | 2026-07-25T12:00 | user «23:00-00:30 6 ға 6» / assistant «📅 На какую дату хотите забронировать?» | 31/07/26 | date 2026-07-31, ts 23:00, te 00:30 |
| kz_tonight_0300 | 22:00 | – | Бүгін 03:00-05:00 | date 2026-12-10, ts 03:00, te 05:00 |
| ru_tonight_1_3 | 22:00 | – | сегодня с 1 до 3 ночи | date 2026-12-10, ts 01:00, te 03:00 |
| ru_tonight_dur | 22:00 | – | сегодня в 3 ночи на 2 часа | date 2026-12-10, ts 03:00, te 05:00 |
| kz_thu_fri_night | 15:00 | – | Четвергтен Пятница караган туны, 23:30-01:00, 6х6 поле. | date 2026-12-10, ts 23:30, te 01:00 |
| past_daytime_stays | 15:00 | – | Бүгін сол 10:30-12:00 жазу керек болған | date 2026-12-09, ts 10:30, te 12:00 |
| thu_start_only | 15:00 | – | Можем бронь поставить на четверг в 22:00 6х6 Поле | date 2026-12-10, ts 22:00, te null |
| players_not_time | 15:00 | – | Біз 10 адамбыз | ts null, te null |
| sat_night_no_time | 15:00 | – | Суббота куны, тунге карай? 2 сагатка 15 адам болып 3 коммандага ойнасак деп едык | date 2026-12-12, ts null |
| ru_7pm_2h | 15:00 | – | завтра в 7 вечера на 2 часа | date 2026-12-10, ts 19:00, te 21:00 |
| ru_2h_from_18 | 15:00 | – | на 2 часа с 18:00 | ts 18:00, te 20:00 |
| ru_19_1_5h | 15:00 | – | в 19 на полтора часа | ts 19:00, te 20:30 |
| ru_approx_8_2h | 15:00 | – | на завтра вечер, часов в 8, на два часа | date 2026-12-10, ts 20:00, te 22:00 |
| ru_19_2h | 15:00 | – | с 19:00 2 часа | ts 19:00, te 21:00 |
| reg_range_words | 15:00 | – | Завтра с 19 до 21 | date 2026-12-10, ts 19:00, te 21:00 |
| reg_dots | 15:00 | – | 13.30-17 | ts 13:30, te 17:00 |
| reg_kz_range | 15:00 | – | Ертең 19-дан 21-ге дейін | date 2026-12-10, ts 19:00, te 21:00 |
| reg_midnight_words | 15:00 | – | с 23 до часу ночи | ts 23:00, te 01:00 |
| reg_compact | 15:00 | – | завтра 1930-2100 | date 2026-12-10, ts 19:30, te 21:00 |

- [ ] **Step 2: Write `scripts/eval_time_extraction.py`** per the interface above (stdlib + project modules only).
- [ ] **Step 3: Run the baseline** `PYTHONPATH=. poetry run python scripts/eval_time_extraction.py` → completes, prints `PASS n/30`. Expected: duration, typo and night cases mostly FAIL. Record the exact baseline line in the commit message body.
- [ ] **Step 4: Commit** `git add tests/eval/time_cases.json scripts/eval_time_extraction.py && git commit -m "test(eval): replay harness for booking time extraction" -m "Baseline: PASS n/30"`

---

### Task 3: Extractor learns duration, typos, history, night phrasing

**Files:**
- Modify: `chat/tools/arena_tools.py` (`EXTRACT_DATA_LLM`), `handlers/extractor.py` (`empty_result`), `chat/system_prompts/sp_1.py` (`_DATA_EXTRACT_PROMPT_TEMPLATE`, `get_data_extract_prompt`)
- Test: `tests/test_extractor_schema.py` (create)

**Interfaces:**
- Produces: `extract_booking_details()` result always contains key `duration_minutes: int | None`; prompt template has a `{weekday}` placeholder.

- [ ] **Step 1: Write failing tests**

```python
def test_schema_has_duration():
    p = EXTRACT_DATA_LLM["function"]["parameters"]
    assert p["properties"]["duration_minutes"]["type"] == ["integer", "null"]
    assert "duration_minutes" in p["required"]           # strict mode requires every key
def test_empty_result_has_duration(monkeypatch):          # make the client raise → empty_result
    monkeypatch.setattr(extractor.client.chat.completions, "create", lambda **k: (_ for _ in ()).throw(RuntimeError()))
    assert extractor.extract_booking_details([], "x")["duration_minutes"] is None
def test_prompt_has_weekday():
    assert any(w in get_data_extract_prompt() for w in ("понедельник","вторник","среда","четверг","пятница","суббота","воскресенье"))
```

- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Schema** — add `duration_minutes` (`["integer","null"]`, RU+KZ description: length of the booking in minutes when the client states a duration — «на 2 часа»→120, «полтора часа»/«1 жарым сағат»→90, «2:30»/«2 сағат 30 минут» as a length→150, «час»/«1 сағатқа»→60; null if no duration is stated). Add it to `required`. Change `time_end` description to: explicit end time only; do NOT compute it from a duration.
- [ ] **Step 4: `empty_result`** gets `"duration_minutes": None`.
- [ ] **Step 5: Prompt** (`sp_1.py`, add the same rules to the RU and KZ halves):
  - Replace «вычислять отсутствующие значения» with an explicit exception: a stated duration goes to `duration_minutes`; never compute `time_end` yourself.
  - Typos are a range: «21:00-23-00», «19:00-21:000», «22:00-00.00», «21:00:23:00», «1930-2100» → start/end.
  - If the latest message has no time but an earlier *user* message in this conversation states one (and nothing later contradicts it), return that time.
  - Night phrasing: «ночь с четверга на пятницу», «четвергтен пятницаға қараған түні», «түнде»: the date is the evening's day when start ≥ 12:00, the next day when the start is after midnight. «сегодня/бүгін» + a time 00:00–05:59 means the coming night — return today's date as written (code shifts it).
  - Today line becomes `сегодня {today} ({weekday})` / `бүгін {today} ({weekday})`; `get_data_extract_prompt()` passes the Russian weekday name (tuple indexed by `now.weekday()`).
  - Add examples: «19:30 1 сағатқа» → ts 19:30, te null, duration 60; «в 21:00 на полтора часа» → ts 21:00, duration 90; «21:00-23-00» → 21:00/23:00.
- [ ] **Step 6: Run unit tests** → PASS.
- [ ] **Step 7: Run eval** `PYTHONPATH=. poetry run python scripts/eval_time_extraction.py` → strictly higher than the Task 2 baseline; duration and typo cases pass. (Night-shift cases already pass via Task 1 if the extractor returns today's date.)
- [ ] **Step 8: Commit** `git add chat/tools/arena_tools.py handlers/extractor.py chat/system_prompts/sp_1.py tests/test_extractor_schema.py && git commit -m "feat(extractor): duration, typo, history and night-phrase rules" -m "Eval: PASS n/30 (baseline m/30)"`

---

### Task 4: Wire the resolver into the LLM flow + smart follow-up

**Files:**
- Modify: `handlers/llm_booking_flow.py` (`T` dict, `handle()`, `_evaluate_and_respond()`, new `_resolve_times`)
- Test: `tests/test_llm_flow_times.py` (create)

**Interfaces:**
- Consumes: `utils.resolve_booking_times` (Task 1); extractor key `duration_minutes` (Task 3).
- Produces: `LlmBookingFlowHandler._resolve_times(self, target: dict, extracted: dict) -> None` — mutates `target["date"|"time_start"|"time_end"]`. If `extracted` has a valid `duration_minutes` and no `time_end`, clears `target["time_end"]` first (fresh duration beats a stale end), then applies `resolve_booking_times(..., now=now_almaty())`. `now_almaty` is imported into `handlers.llm_booking_flow` so tests can monkeypatch it.

- [ ] **Step 1: Write failing tests** (`h = LlmBookingFlowHandler()`; monkeypatch `handlers.llm_booking_flow.now_almaty` to 2026-12-09 15:00 / 22:00 Almaty)

```python
def test_new_duration_overrides_stale_end():
    t = {"date":"2026-12-10","time_start":"19:00","time_end":"21:00"}
    h._resolve_times(t, {"time_start":None,"time_end":None,"duration_minutes":180}); assert t["time_end"] == "22:00"
def test_explicit_end_beats_duration():
    t = {"date":None,"time_start":"19:00","time_end":"23:00"}
    h._resolve_times(t, {"time_start":"19:00","time_end":"23:00","duration_minutes":120}); assert t["time_end"] == "23:00"
def test_night_shift_in_flow(now22):
    t = {"date":"2026-12-09","time_start":"03:00","time_end":"05:00"}
    h._resolve_times(t, {"duration_minutes":None}); assert t["date"] == "2026-12-10"
def test_ask_end_when_only_start():
    r = h._evaluate_and_respond({"time_start":"20:00","time_end":None,"lang":"ru"})
    assert "20:00" in r and "на сколько" in r.lower()
def test_ask_start_when_only_end():
    r = h._evaluate_and_respond({"time_start":None,"time_end":"23:00","lang":"kk"})
    assert "23:00" in r
```

- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: `T` dict** — replace `provide_both_times` with (exact copy):
  - `ask_end_time`: ru `"⏰ Начало в {ts}. До скольки или на сколько часов бронируем?\nНапр.: *до 21:00* или *на 2 часа*"`, kk `"⏰ Басталуы {ts}. Қай уақытқа дейін немесе неше сағатқа брондаймыз?\nМыс.: *21:00-ге дейін* немесе *2 сағатқа*"`
  - `ask_start_time`: ru `"⏰ До {te}. Во сколько начало?"`, kk `"⏰ {te}-ге дейін. Нешеде басталады?"`
  - `ask_time` and `write_time` examples become ru `(напр. *18:00 - 20:00* или *в 18:00 на 2 часа*)`, kk `(мыс. *18:00 - 20:00* немесе *18:00-де 2 сағатқа*)`.
  Grep the repo for `provide_both_times` and update every user.
- [ ] **Step 4: `_evaluate_and_respond` rule 6** returns `ask_end_time` (ts known) or `ask_start_time` (te known).
- [ ] **Step 5: `handle()`** — call `self._resolve_times(merged, data)` right after `merge_data` (before `_resolve_field_id` and `update_draft_in_db`), and `self._resolve_times(data, data)` in the new-draft branch before `create_kwargs` is built. Keep it below the existing `floor_time_to_30_minutes` loop and the `_EARLIER_BTN_RE` override.
- [ ] **Step 6: Run** task tests + `tests/test_booking_times.py` → PASS; then the whole suite and diff the FAILED set against `main` (no new failures).
- [ ] **Step 7: Run eval** → ≥ Task 3 result.
- [ ] **Step 8: Commit** `git add handlers/llm_booking_flow.py tests/test_llm_flow_times.py && git commit -m "feat(booking): use resolved times in LLM flow, specific time follow-ups"`
