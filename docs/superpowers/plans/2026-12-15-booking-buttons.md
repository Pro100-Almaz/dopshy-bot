# Booking Buttons + Website Push Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Bot 1 answers slot/booking questions with a website "Забронировать" link button and then a tap-driven chat path: date → field → time of day → typed time.

**Architecture:** Pure helpers (titles, tap parsing, bucket math) live in a new `handlers/booking_buttons.py`. `LlmBookingFlowHandler` uses them: taps are applied deterministically before the existing rules, and `_evaluate_and_respond` / `BaseChecker` return button payloads at the date, field, and time-of-day steps. The website link stops being prepended text and becomes a separate `cta_url` message, which the handler exposes as `pending_link` and `message_handler` sends first.

**Tech Stack:** Python 3.12, Flask, psycopg2, pytest. WhatsApp interactive JSON via the existing `send_text_message` (Meta + YCloud).

**Spec:** `docs/superpowers/specs/2026-12-15-booking-buttons-design.md`

## Global Constraints

- WhatsApp: ≤ 3 reply buttons per message, button title ≤ 20 chars, body ≤ 1024 chars; `cta_url` `display_text` ≤ 20 chars. A message is either reply buttons or `cta_url`, never both.
- Every "today/now" via `utils.today_almaty()` / `utils.now_almaty()`; never `date.today()`.
- Taps are parsed with regexes, never by the LLM.
- Languages `ru` and `kk` for every new string; unknown lang falls back to `ru` (as `BaseAsker.localize` does).
- The website link is best-effort: no failure may raise into or block the chat reply. Once per chat per 24h (`platform_prefill.claim_offer`) stays.
- A client who typed date+time(+format) in one message must never be shown date/field/bucket buttons.
- Model params untouched (`tests/test_model_params.py`).
- Tests: `POSTGRES_DSN=postgresql://dopshy:changeme@localhost:55433/dopshy POSTGRES_MAX_CONN=60 poetry run pytest`. Master already has ~81 failures, so compare the failure set before and after, not the count. Lint: `~/.pyenv/versions/3.13.1/bin/ruff check .`.

**Deviation from spec (my call):** time-of-day buckets are kept inside the chosen calendar date: Утро 00:00–12:00, День 12:00–18:00, Вечер 18:00–24:00. The spec's "Вечер 18:00–06:00" would put after-midnight windows of the *next* date under the chosen date, and a typed "01:00–03:00" would then be booked on the wrong day (`resolve_booking_times` only shifts *today*).

## Review Focus

1. **Tapping `Поле 3 (5x5)` must book field 3**, not "any free 5x5". Today `_FORMAT_BTN_RE` (`\b(\d+x\d+)\b`) also matches that title and wins, which skips the `_FIELD_BTN_RE` branch → Task 2 test `test_field_tap_keeps_exact_field`.
2. **Typed-everything bypass:** "завтра 19:00-21:00 5x5" goes straight to the slot check with no buttons → Task 2 test `test_full_request_gets_no_buttons`.
3. **Stale or out-of-range date tap:** tapping yesterday's `Завтра 15.12` on 16.12 must not book a past date → Task 1 test `test_stale_date_tap_is_ignored`. The year rollover `Завтра 01.01` tapped on 31.12 must resolve to next year → `test_date_tap_crosses_year`.
4. **A tap misrouted by the intent LLM** (bare "Вечер" classified as `other`) must still reach the flow → Task 3 `test_is_button_tap` + the short-circuit. **Bucket tap without context** (no draft, or draft missing date/field, or time already set) must fall through to the normal flow, not reply with an empty list → Task 2 test `test_bucket_tap_without_date_field_falls_through`.
5. **Link send fails** (YCloud rejects `cta_url`, network error): the chat reply still goes out, with the old text note prepended → Task 3 test `test_link_send_failure_falls_back_to_text_note`.

---

### Task 1: Button helpers (pure)

**Files:**
- Create: `handlers/booking_buttons.py`
- Modify: `handlers/base_classes/base_button.py` (add `get_cta_url`)
- Test: `tests/test_booking_buttons.py` (`pytestmark = pytest.mark.no_db`)

**Interfaces:**
- Produces (all in `handlers/booking_buttons.py`):
  - `DATE_WORDS = {"ru": ("Сегодня", "Завтра", "Послезавтра"), "kk": ("Бүгін", "Ертең", "Бүрсігүні")}`
  - `BUCKETS = {"morning": ("00:00", "12:00"), "day": ("12:00", "18:00"), "evening": ("18:00", "24:00")}` (order matters)
  - `BUCKET_LABELS = {"ru": {"morning": "Утро", "day": "День", "evening": "Вечер"}, "kk": {"morning": "Таңертең", "day": "Күндіз", "evening": "Кешке"}}`
  - `date_buttons(today: date, free_dates: set[str], lang: str) -> list[str]`: titles like `"Завтра 16.12"` for today, +1, +2, keeping only ISO dates in `free_dates`.
  - `parse_date_tap(text: str, today: date) -> str | None`: ISO date for `<any DATE_WORDS word> DD.MM` when that date is within `[today, today+6]`, else `None`. Match the word in either language.
  - `free_field_ids(windows: list[dict], date_str: str) -> list[int]`: sorted unique `w["field"]` for windows on that date.
  - `field_title(field_id: int, lang: str) -> str`: `"Поле 2 (5x5)"` / `"Алаң 2 (5x5)"`. The format comes from `config.BOOKING_FIELDS`, and the shape must match the existing `_FIELD_BTN_RE`.
  - `bucket_windows(windows: list[dict], date_str: str, field_id: int, bucket: str) -> list[tuple[str, str]]`: that field's windows on that date clipped to the bucket, as `("HH:MM","HH:MM")`; an end at the bucket edge `24:00` or `23:59` is returned as `"23:59"` (the caller shows it with `display_end_time`).
  - `free_buckets(windows, date_str, field_id) -> list[str]`: bucket keys (in `BUCKETS` order) with a non-empty `bucket_windows`.
  - `parse_bucket_tap(text: str) -> str | None`: bucket key when the stripped text equals a label (either language, case-insensitive), else `None`.
- Produces (`BaseButton`): `get_cta_url(text: str, display_text: str, url: str) -> str`, returning JSON `{"type": "cta_url", "body": {"text": text}, "action": {"name": "cta_url", "parameters": {"display_text": display_text, "url": url}}}`.

Window dicts are `get_free_windows()` rows: `{date, time_start: time, time_end: time, field, format}`. Compare dates with `str(w["date"])`.

- [ ] **Step 1: Write the failing tests**

```python
D = date(2026, 12, 15)

def test_date_buttons_three_days_ru():
    assert date_buttons(D, {"2026-12-15", "2026-12-16", "2026-12-17"}, "ru") == [
        "Сегодня 15.12", "Завтра 16.12", "Послезавтра 17.12"]

def test_date_buttons_skip_full_days_kk():
    assert date_buttons(D, {"2026-12-16"}, "kk") == ["Ертең 16.12"]

def test_all_titles_fit_whatsapp_limit():
    for lang in ("ru", "kk"):
        assert all(len(t) <= 20 for t in date_buttons(D, {"2026-12-15","2026-12-16","2026-12-17"}, lang))
        assert all(len(v) <= 20 for v in BUCKET_LABELS[lang].values())

def test_parse_date_tap():
    assert parse_date_tap("Завтра 16.12", D) == "2026-12-16"
    assert parse_date_tap("Бүрсігүні 17.12", D) == "2026-12-17"
    assert parse_date_tap("16.12 в 19", D) is None   # no button word: left to the extractor

def test_stale_date_tap_is_ignored():
    assert parse_date_tap("Завтра 15.12", date(2026, 12, 16)) is None

def test_date_tap_crosses_year():
    assert parse_date_tap("Завтра 01.01", date(2026, 12, 31)) == "2027-01-01"

def test_bucket_windows_clip_and_filter():
    w = [{"date": "2026-12-16", "field": 2, "format": "5x5", "time_start": time(10), "time_end": time(20)},
         {"date": "2026-12-16", "field": 3, "format": "5x5", "time_start": time(0), "time_end": time(23, 59)}]
    assert bucket_windows(w, "2026-12-16", 2, "day") == [("12:00", "18:00")]
    assert bucket_windows(w, "2026-12-16", 2, "evening") == [("18:00", "20:00")]
    assert free_buckets(w, "2026-12-16", 2) == ["morning", "day", "evening"]
    assert free_field_ids(w, "2026-12-16") == [2, 3]

def test_parse_bucket_tap():
    assert parse_bucket_tap("Вечер") == "evening"
    assert parse_bucket_tap(" таңертең ") == "morning"
    assert parse_bucket_tap("вечером в 7") is None

def test_field_title_matches_existing_regex():
    from handlers.llm_booking_flow import _FIELD_BTN_RE
    m = _FIELD_BTN_RE.search(field_title(2, "kk"))
    assert m and m.groups() == ("2", "5x5")

def test_cta_url_payload():
    p = json.loads(BaseButton.get_cta_url("Текст", "Забронировать", "https://x/y"))
    assert p["type"] == "cta_url" and p["action"]["parameters"] == {"display_text": "Забронировать", "url": "https://x/y"}
```

- [ ] **Step 2: Run to verify they fail**

Run: `poetry run pytest tests/test_booking_buttons.py -v`
Expected: FAIL (ImportError: `handlers.booking_buttons`)

- [ ] **Step 3: Implement the helpers and `BaseButton.get_cta_url`** with the signatures above. In `parse_date_tap`, try year `today.year` and then `today.year + 1`, and accept the first date inside `[today, today+6]`.

- [ ] **Step 4: Run to verify they pass**

Run: `poetry run pytest tests/test_booking_buttons.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add handlers/booking_buttons.py handlers/base_classes/base_button.py tests/test_booking_buttons.py
git commit -m "feat(booking): button title/tap/bucket helpers and cta_url payload"
```

---

### Task 2: Button steps in the chat booking flow

**Files:**
- Modify: `handlers/llm_booking_flow.py` (T strings, `handle()` tap handling, `_evaluate_and_respond` final branch)
- Modify: `handlers/base_classes/base_checker.py` (`check_date_only`, `check_date_and_field`)
- Test: `tests/test_booking_button_flow.py` (`no_db`; monkeypatch `integrations.booking.get_free_windows` and `handlers.llm_booking_flow.today_almaty`/`now_almaty`)

**Interfaces:**
- Consumes: everything Task 1 produces.
- Produces:
  - `LlmBookingFlowHandler._apply_button_taps(self, data: dict, user_message: str) -> None`. It runs in `handle()` **in place of** the current format/field button blocks, before the draft lookup:
    1. `parse_date_tap` → `data["date"]`.
    2. `_FIELD_BTN_RE` is checked **before** `_FORMAT_BTN_RE`: a field tap sets `data["field"]`, `data["format"]` and marks explicit. Only if there's no field tap does a bare format tap (`"5x5"`) keep today's behaviour.
    The earlier-start block stays where it is.
  - `LlmBookingFlowHandler._bucket_reply(self, current: dict, user_message: str) -> str | None`. In the draft-continuation branch, call it after `merged` is built and before `_evaluate_and_respond`. It returns `None` unless `parse_bucket_tap` hits **and** `merged` has `date` and `field` but no `time_start`. Otherwise it returns `T["bucket_windows"]` (windows list) + `"\n\n"` + `T["ask_time"]`. The draft is not changed.
  - New `T` keys (ru/kk), exact meaning:
    - `ask_date_buttons`: "📅 На какую дату? Выберите или напишите другую дату (напр. *20.12*)"
    - `ask_field_buttons`: "📅 {date}\n⚽ Выберите поле:"
    - `ask_bucket`: "📅 {date}, Поле {fid} ({fmt})\n⏰ Когда удобно?"
    - `bucket_windows`: "Свободно ({bucket}): {times}"
  - `BaseChecker.check_date_only(data)`: if the day has free windows, return `get_buttons(ask_field_buttons, [field_title(f) for f in free_field_ids(...)])` when there are 2–3 fields. With exactly 1 free field, set `data["field"]`/`data["format"]`, call `self.draft_handler.update_draft_in_db(data.get("booking_id"), data)` when `booking_id` is set, and return `self.check_date_and_field(data)`. The no-windows branch is unchanged.
  - `BaseChecker.check_date_and_field(data)`: if `free_buckets` for **this field id** (not "same format") has ≥ 2 entries → `get_buttons(ask_bucket, labels)`. With exactly 1 → that bucket's `bucket_windows` text + `ask_time`. With 0 → keep the existing "field booked" branch.
  - `_evaluate_and_respond` final branch ("nothing specific") → `get_buttons(ask_date_buttons, date_buttons(today_almaty(), {str(w["date"]) for w in get_free_windows()}, lang))`. If that list is empty, return the existing `ask_date_priority(lang)`.

Join `times` as `"18:00–20:00, 21:00–00:00"` using `display_end_time` on each end.

- [ ] **Step 1: Write the failing tests**

```python
def test_no_details_gives_date_buttons(free_all):
    p = json.loads(h._evaluate_and_respond({"lang": "ru"}))
    assert [b["reply"]["title"] for b in p["action"]["buttons"]] == ["Сегодня 15.12", "Завтра 16.12", "Послезавтра 17.12"]

def test_date_only_gives_free_field_buttons(free_fields_2_3):
    p = json.loads(h._evaluate_and_respond({"lang": "ru", "date": "2026-12-16"}))
    assert [b["reply"]["title"] for b in p["action"]["buttons"]] == ["Поле 2 (5x5)", "Поле 3 (5x5)"]

def test_single_free_field_skips_to_buckets(free_field_2_only): ...  # buttons are bucket labels

def test_date_field_gives_bucket_buttons(free_all): ...  # ["Утро","День","Вечер"]

def test_single_bucket_lists_windows_and_asks_time(free_evening_only):
    out = h._evaluate_and_respond({"lang": "ru", "date": "2026-12-16", "field": 2})
    assert "18:00–20:00" in out and T["ask_time"]["ru"] in out

def test_field_tap_keeps_exact_field():
    d = {"field": None, "format": None}
    h._apply_button_taps(d, "Поле 3 (5x5)")
    assert (d["field"], d["format"]) == (3, "5x5")

def test_date_tap_sets_date(today15):
    d = {"date": None}; h._apply_button_taps(d, "Завтра 16.12"); assert d["date"] == "2026-12-16"

def test_bucket_tap_lists_windows(free_all):
    out = h._bucket_reply({"lang": "ru", "date": "2026-12-16", "field": 2, "time_start": None}, "Вечер")
    assert "Вечер" in out and T["ask_time"]["ru"] in out

def test_bucket_tap_without_date_field_falls_through(free_all):
    assert h._bucket_reply({"lang": "ru", "date": "2026-12-16", "field": None, "time_start": None}, "Вечер") is None
    assert h._bucket_reply({"lang": "ru", "date": "2026-12-16", "field": 2, "time_start": "19:00"}, "Вечер") is None

def test_full_request_gets_no_buttons(free_all, monkeypatch):
    # date+time+field present → check_full_slot path, never a button list of dates/fields/buckets
    called = []
    monkeypatch.setattr(h.checker, "check_full_slot", lambda d: called.append(d) or "ok")
    assert h._evaluate_and_respond({"lang": "ru", "date": "2026-12-16", "time_start": "19:00",
                                    "time_end": "21:00", "field": 2}) == "ok" and called
```

Fixtures fake `get_free_windows` with 15.12 as today (`today_almaty`/`now_almaty` patched in both `handlers.llm_booking_flow` and `handlers.booking_buttons` if imported there) and window sets named by the fixture. Fill in the `...` tests with the same assertion style.

- [ ] **Step 2: Run to verify they fail**

Run: `poetry run pytest tests/test_booking_button_flow.py -v`
Expected: FAIL (`_apply_button_taps` missing, assertion errors on payloads)

- [ ] **Step 3: Implement** `_apply_button_taps`, `_bucket_reply`, the T keys, the two checker changes, and the `_evaluate_and_respond` final branch as specified.

- [ ] **Step 4: Run the new tests plus the existing flow suites**

Run: `poetry run pytest tests/test_booking_button_flow.py tests/test_llm_flow_times.py tests/test_ampm.py tests/test_platform_prefill.py -v`
Expected: new tests PASS. Existing ones that asserted the old plain "ask date"/"date only" text may need updating to the button payload; update only those, and say which ones in the commit message.

- [ ] **Step 5: Commit**

```bash
git add handlers/llm_booking_flow.py handlers/base_classes/base_checker.py tests/
git commit -m "feat(booking): date, field and time-of-day buttons in the chat flow"
```

---

### Task 3: Website link as its own message + `question_slots` routing

**Files:**
- Modify: `integrations/platform_prefill.py` (add `cta_body`, `CTA_LABEL`)
- Modify: `handlers/llm_booking_flow.py` (`_with_platform_link` sets `self.pending_link`)
- Modify: `handlers/message_handler.py` (`_send_flow_reply` helper; use it at the `booking_new/continue`, `booking_edit`, pre-LLM confirm, and `question_slots` call sites; `question_slots` routes into the flow)
- Delete: `handlers/questions.py` if `check_slots` has no other caller (grep first; `tests/test_contract_billing.py:651` is an unrelated name)
- Test: `tests/test_platform_prefill.py` (update the `_with_platform_link` tests), `tests/test_booking_link_send.py` (`no_db`)

**Interfaces:**
- Consumes: `BaseButton.get_cta_url` (Task 1).
- Produces:
  - `platform_prefill.CTA_LABEL = {"ru": "Забронировать", "kk": "Брондау"}`
  - `platform_prefill.cta_body(lang, *, has_date=False, has_time=False, availability=False) -> str`: the same `_NOTES` variant `note()` picks, cut before `"\n{url}"`, with a trailing `":"` removed. No new copy.
  - `LlmBookingFlowHandler.pending_link: str | None` (instance attribute, `None` in `__init__`/class default). `_with_platform_link` keeps every current rule, but on success it sets `self.pending_link = (cta_json, text_note)` and **returns `reply` unchanged**. `cta_json` is `get_cta_url(cta_body(...), CTA_LABEL[lang], url)` and `text_note` is today's `note(...)`. So the type is `tuple[str, str] | None`.
  - `message_handler._send_flow_reply(channel, sender_id: str, chat_id: str, handler: LlmBookingFlowHandler, reply: str) -> None`:
    - If `handler.pending_link`, try `send_text_message(channel, sender_id, cta_json)`. On any exception, log it and set `reply = platform_prefill.prepend_note(reply, text_note)`.
    - Then `append_message(chat_id, "user", ...)` stays with the caller. This helper does `append_message(chat_id, "assistant", reply)` and `send_text_message(channel, sender_id, reply)`.
    - When the link was sent, also `append_message(chat_id, "assistant", text_note)` *before* the reply, so the LLM's history knows the link went out.
  - **Tap short-circuit** in `message_handler`, next to the existing pre-LLM confirm short-circuit (a.5). If `get_existing_draft(sender_id)` exists and `booking_buttons.is_button_tap(user_text, today_almaty())` is true, call `LlmBookingFlowHandler().handle({}, chat_id, user_text, sender_id, lang, channel.provider)` directly (lang from `_infer_confirm_lang`) and send it via `_send_flow_reply`. That way a bare "Вечер" can never be misrouted by the intent LLM. `is_button_tap(text, today) -> bool` goes in `handlers/booking_buttons.py`: true when `parse_date_tap`, `parse_bucket_tap` or `_FIELD_BTN_RE` matches (import the regex lazily to avoid a cycle). Test: `test_is_button_tap` (date/bucket/field titles → True; "вечером в 7", "привет" → False).
  - `question_slots` branch: apply the same `has_awaiting_payments` guard as `booking_new`, then `extract_booking_details(history, user_text)` → `LlmBookingFlowHandler().handle(...)` → `_send_flow_reply`. The 7-day text dump is removed.

- [ ] **Step 1: Write the failing tests**

```python
def test_flow_sets_pending_link_and_keeps_reply(flow):          # in test_platform_prefill.py, replaces the "appends link" tests
    h, *_ = flow
    out = h._with_platform_link("5x5 свободно. Имя?", _flow_data(), "c", "77011234567")
    assert out == "5x5 свободно. Имя?"
    cta, note = h.pending_link
    p = json.loads(cta)
    assert p["type"] == "cta_url" and p["action"]["parameters"]["url"] == URL
    assert URL not in p["body"]["text"] and URL in note

def test_cta_body_has_no_url_or_tail():
    b = platform_prefill.cta_body("ru", availability=True)
    assert "{url}" not in b and "продолжить" not in b and not b.endswith(":")

def test_link_sent_before_reply(monkeypatch):                    # test_booking_link_send.py
    sent = []; monkeypatch.setattr(mh, "send_text_message", lambda c, to, t: sent.append(t))
    monkeypatch.setattr(mh, "append_message", lambda *a: None)
    h = SimpleNamespace(pending_link=('{"type":"cta_url"}', "NOTE https://x"))
    mh._send_flow_reply(object(), "7", "c", h, "REPLY")
    assert sent == ['{"type":"cta_url"}', "REPLY"]

def test_link_send_failure_falls_back_to_text_note(monkeypatch):
    sent = []
    def fake(c, to, t):
        if "cta_url" in t: raise requests.HTTPError("400")
        sent.append(t)
    monkeypatch.setattr(mh, "send_text_message", fake); monkeypatch.setattr(mh, "append_message", lambda *a: None)
    mh._send_flow_reply(object(), "7", "c", SimpleNamespace(pending_link=('{"type":"cta_url"}', "NOTE")), "REPLY")
    assert sent == ["NOTE\n\nREPLY"]

def test_no_link_sends_only_reply(monkeypatch): ...  # pending_link None → exactly ["REPLY"]
```

Update the existing `_with_platform_link` tests that asserted prepended text (`test_flow_appends_link_to_plain_reply`, `test_flow_keeps_button_json_valid`, `test_flow_offers_on_first_reply_before_any_details`, `test_flow_availability_question_gets_availability_wording`, `test_flow_offers_once`). Their new assertions are on `h.pending_link`; the skip/never-raise tests keep asserting that the reply is unchanged and that `pending_link is None`.

- [ ] **Step 2: Run to verify they fail**

Run: `poetry run pytest tests/test_platform_prefill.py tests/test_booking_link_send.py -v`
Expected: FAIL (`cta_body`, `pending_link`, `_send_flow_reply` missing)

- [ ] **Step 3: Implement** `cta_body`/`CTA_LABEL`, the `pending_link` change, `_send_flow_reply`, the call-site swaps and the `question_slots` rewrite. Remove `handlers/questions.py` and its import if it's unused.

- [ ] **Step 4: Run to verify they pass, then the full suite**

Run: `poetry run pytest tests/test_platform_prefill.py tests/test_booking_link_send.py -v`, then the full suite command from Global Constraints.
Expected: PASS. The full-suite failure set is the same as on master (diff the `FAILED` lines).

- [ ] **Step 5: Commit**

```bash
git add integrations/platform_prefill.py handlers/ tests/
git commit -m "feat(booking): website link as cta_url button before the reply; slots question enters the flow"
```

---

### Task 4: Autofill the returning client's name on the website

**Files:**
- Modify: `integrations/repo/booking_repo.py` (add `get_last_customer_name`)
- Modify: `handlers/llm_booking_flow.py` (`_with_platform_link` passes `customer_name`)
- Test: `tests/test_last_customer_name.py` (DB test, uses the disposable Postgres)

**Interfaces:**
- Produces: `booking_repo.get_last_customer_name(phone: str) -> str | None`. The `customers.name` for any of `phone_variants(phone)` wins; otherwise the `customer_name` of the most recent (`created_at DESC`) non-test booking with a non-empty name for those variants; otherwise `None`.
- `_with_platform_link` calls it only right before `create_prefill_link`, and passes `customer_name=` that value. It is wrapped like everything else there, so a DB error means no name, never no link.

- [ ] **Step 1: Write the failing tests:** `test_name_from_latest_booking` (two bookings for `77011234567`, older "Аян", newer "Ерсултан" → "Ерсултан"), `test_registered_customer_name_wins` (customers row "Арман" + booking "Ерсултан" → "Арман"), `test_phone_spelling_variants` (booking stored as `+77011234567`, lookup with `77011234567`), `test_unknown_phone_is_none`. Insert rows the way neighbouring DB tests do (grep `tests/` for an existing `INSERT INTO bookings` fixture and reuse it).
- [ ] **Step 2: Run to verify they fail:** `poetry run pytest tests/test_last_customer_name.py -v` → FAIL (`AttributeError: get_last_customer_name`)
- [ ] **Step 3: Implement** the query and the one-line pass-through. Add a `no_db` test to `test_platform_prefill.py`, `test_flow_sends_saved_name` (patch `booking_repo.get_last_customer_name` → "Ерсултан"; assert the `create` mock received `customer_name="Ерсултан"`).
- [ ] **Step 4: Run to verify they pass:** both files PASS, then ruff clean.
- [ ] **Step 5: Commit:** `git commit -m "feat(prefill): autofill returning client's name on the website link"`

---

### Task 5: Stage verification (manual, ask the user before deploying)

Stage (`ssh dopsy`, `/srv/dopshy-bot`) runs `master`. **Ask the user before switching it to this branch.**

- [ ] **Step 1:** With the user's OK: on stage, `git fetch && git checkout feat/booking-buttons`, then `docker compose up -d --build bot`. Check `docker logs dopshy-bot-bot-1` for a clean start (migrations OK, no import errors).
- [ ] **Step 2:** The user writes "есть свободные слоты?" to the Bot 1 number from their own phone. Expected: (a) a message with a "Забронировать" link button opening `https://www.dopsy.kz/arena?p=…#booking`, with phone/name filled in; (b) date buttons. Then tap Завтра → field buttons → a time of day → a list of windows → type a time → name → confirm, as today.
- [ ] **Step 3:** Check which provider stage Bot 1 uses (`BOT_CONFIGS`). If it is YCloud, confirm in the logs that the `cta_url` send returned 2xx **and** the button actually arrived on the phone. YCloud's docs only show URL buttons inside templates. If it was rejected, step 2 should show the text-link fallback instead; report that to the user.
- [ ] **Step 4:** Report the results to the user. Switching stage back to `master` is their call.
