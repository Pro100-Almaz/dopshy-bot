# Payment system — overview

Two independent payment paths lead to the same booking-state transition
(`awaiting_payment → confirmed`). This doc is the map of both; for the full
detail on the online path see [`apipay.md`](apipay.md).

## 1. The two paths

**A. ApiPay online avans (primary, when configured)**
Client gets a Kaspi Pay push notification and pays in-app. Driven entirely
server-side via webhook. See `apipay.md` for the full flow, webhook contract,
reconciliation, and cancellation/re-issue rules.

**B. Payment link + admin (fallback)**
When the payment number has no Kaspi (after one retry ask) or the Kaspi check
fails, the client gets the Kaspi payment link and the admin is alerted; the
admin confirms the booking by hand (`consent_flow.switch_to_link`).

Receipt files are **never read by the bot** (ТЗ item 5, Dec 2026): payment is
confirmed only by the ApiPay webhook (or by an admin). See §3.

## 2. Booking state machine (payment-relevant states)

```
draft → awaiting_payment → confirmed
                ↓
             unpaid / cancelled   (TTL expiry, ApiPay failure, manager action)
```

- `awaiting_payment` is entered via `booking_service.request_payment`, which
  reserves the slot with a TTL (`config.BOOKING_SESSION_TTL`, default 1800s /
  30 min).
- A scheduled job `_cancel_expired_bookings` (`app.py:88`) sweeps expired
  `awaiting_payment` rows, releasing the slot to `unpaid` and cancelling any
  still-open ApiPay invoice **before** releasing, so a client can't pay into a
  booking that no longer exists.

## 3. Receipt files (photo / PDF)

The old receipt reader (`receipt_parser` / `payment_validation` /
`submit_payment_proof`) was removed. Now (`handlers/message_handler.py`):

1. An image/document **without a caption** gets no reply and is left unread.
   With a caption, the caption is handled as a normal text message.
2. `sweeper.note_receipt_file`: if the sender has an invoiced booking
   (`awaiting_payment`), `booking_repo.mark_receipt_seen` stamps
   `bookings.receipt_seen_at` (first file only; migration 074). A booking
   still in the consent dialog (`awaiting_consent`, no invoice yet) is not
   stamped and triggers nothing.
3. `sweeper.alert_unpaid_receipts` (1-minute job in `app.py`, both workers)
   claims, in one atomic `UPDATE … RETURNING`, bookings still unpaid 3+ min
   after the file (and within the last hour), sets `receipt_alerted_at`, and
   sends **one** admin alert per client via `client_notify.alert_admin`. A
   booking paid via ApiPay meanwhile is `confirmed` and never alerted. A
   failed delivery releases the claim, so the next sweep retries it.
4. A file from a number with **no** unpaid booking (none, or its link booking
   already expired/cancelled) alerts the admin immediately — once per number
   per day (`receipt_no_booking_alerts`, migration 075, atomic
   `INSERT … ON CONFLICT`). ТЗ item 5, acceptance case 2.

## 4. Shared `payments` table

Historical rows from the removed receipt path keep this shape: `booking_id, method
('apipay'|'bank_transfer'), bank, amount, transaction_ref, status
('accepted'|'rejected'), verified_by, verified_at, reject_reason`. This is
what lets manager reporting treat ApiPay pushes and manual Kaspi/Halyk
transfers uniformly.

## 5. Pricing (separate from the avans)

`handlers/payment/pricing.py` computes the **full booking price** (not the
avans) — used for display:

- `calculate_booking_price()` — time-of-day tiered pricing
  (`morning_day`/`evening`/`late_night`/`after_midnight`), per format
  (`5x5`/`6x6`), sourced from `pricing_repo`. On Mon–Fri, 12:00–16:00 and
  18:30–20:00 are charged at `weekday_special` instead; weekends use the
  ordinary periods (there is no weekend/holiday rate).
- `calculate_full_booking_price()` — handles midnight-crossing bookings by
  summing two segments.
- The avans (`PAYMENT_MIN` / `APIPAY_AVANS_PER_BOOKING`, both 10 000 ₸ by
  default) is a **flat deposit, independent of this computed total** — not a
  percentage of price, just a fixed prepayment amount.

## 6. Key invariants worth knowing before touching this code

- **Commit-then-call.** Bookings/invoice rows are always committed to
  Postgres before any outbound call to ApiPay. Never reorder this — it's what
  makes the outbox/retry model correct. See `apipay.md` §5.
- **No invoice → no booking.** A failed ApiPay send always rolls back the
  reservation synchronously in the request path; only the background sweeper
  retries silently, because in that case the client was never told anything
  yet.
- **One invoice ↔ one batch, no partial amounts.** ApiPay can't reprice a
  live invoice, so any change to what a batch invoice covers means cancel +
  re-issue, never a mutation. See `apipay.md` §5a.
- **Idempotency is transaction-scoped.** Webhook claim+apply happens in one
  DB transaction, specifically to avoid a "claimed but not applied" window
  that would strand a paid booking.
