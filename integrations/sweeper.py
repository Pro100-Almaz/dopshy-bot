"""Per-row cleanup for the expired-booking sweeper (kept import-light for tests)."""
import logging

import config
from chat.conversation import clear_history
from integrations.repo import postgres
from integrations.repo.utils import phone_variants

logger = logging.getLogger(__name__)


def cancel_expired_row(b: dict) -> bool:
    """Cancel one expired booking, then drop the client's Bot-1 chat history so a
    stale time from the abandoned conversation cannot resurface in a new one.

    True only when THIS call released the row — an awaiting_payment booking
    paid (or released by the other worker) since it was read is left alone."""
    pid = config.WHATSAPP_PHONE_NUMBER_ID_BOT_1
    hold = b.get("state") == "awaiting_payment"
    res = postgres.cancel_booking_trial(
        config.BOT_CONFIGS[pid]['name'], b["id"],
        actor_type="system", reason="ttl_expired",
        target_state="unpaid" if hold else "cancelled", only_expired=hold,
    )
    released = isinstance(res, dict) and bool((res.get("data") or {}).get("cancelled"))
    if not released:  # paid, closed or taken by the other worker: the chat is not ours to wipe
        return False
    # bookings.phone is digits-only; the live chat key uses the raw sender id
    # (Meta: digits, YCloud: '+digits'), so clear every spelling.
    for variant in phone_variants(b["phone"]):
        try:
            clear_history(f"{pid}:{variant}")
        except Exception as exc:
            logger.error("[SWEEPER] clear_history failed for booking %s: %s", b["id"], exc)
    return True


def sweep_expired_bookings() -> None:
    """Release expired awaiting_payment holds + abandoned drafts, tell the clients.

    Runs every minute in every gunicorn worker (app.py): a client is told only
    about a row this worker itself released, so never twice, and never about a
    booking paid between the SELECT and the release."""
    from integrations import apipay_service, client_notify, consent_flow
    from integrations.repo import booking_repo
    from integrations.sheets import booking_sheets as sheets

    # Bookings held for offer consent (awaiting_consent) the client never
    # answered: cancelled, and the client told (template outside 24h).
    try:
        consent_flow.expire_stale()
    except Exception:
        logger.exception("[CONSENT] Sweep of expired consent requests failed")

    expired = booking_repo.get_expired_bookings(config.BOOKING_SESSION_TTL)
    if not expired:
        return

    # Cancel the ApiPay invoices BEFORE releasing the slots — otherwise the
    # client could still confirm the payment in their Kaspi app for a
    # booking that no longer exists.
    #
    # Done in bulk here, deliberately: cancel_booking_trial below also
    # cancels invoices, but re-issues one for any booking of the batch that
    # is still awaiting payment. In a TTL sweep the whole batch expires
    # together, so the per-booking path would raise a new invoice for a
    # booking that is about to expire microseconds later — a pointless Kaspi
    # push to the client. Cancelling up front makes those calls no-ops.
    # A payment that still lands is handled by apipay_service.apply_paid.
    apipay_service.cancel_invoices_for_bookings(
        [b["id"] for b in expired], reason="ttl_expired")

    # Only awaiting_payment expiries are user-facing (drafts never reserved a slot).
    to_notify = [b for b in expired
                 if cancel_expired_row(b) and b["state"] == "awaiting_payment"]
    logger.info(
        "[PAYMENT] Auto-cancelled expired booking(s): ids=%s (notify=%d)",
        [b["id"] for b in expired], len(to_notify),
    )

    if to_notify:
        try:
            sheets.refresh_all_bookings()
            sheets.refresh_week_sheet()
        except Exception as exc:
            logger.error("[PAYMENT] Sheet refresh failed: %s", exc)

    for b in to_notify:
        try:
            # Through client_notify: outside the client's 24h window this
            # goes out as the `booking_cancelled` template.
            client_notify.send(b["phone"], "ttl_unpaid", slots=client_notify.fmt_slot(b))
        except Exception as exc:
            logger.error("[PAYMENT] Failed to notify %s about cancelled booking %d: %s",
                         b["phone"], b["id"], exc)


# A file came in from a client with an unpaid booking (ТЗ item 5): the bot did
# not answer it; if ApiPay has not confirmed within this long, the admin checks.
RECEIPT_ALERT_DELAY_SECONDS = 180


def alert_unpaid_receipts() -> int:
    """One admin alert per client whose file got no ApiPay payment within
    RECEIPT_ALERT_DELAY_SECONDS. The claim is atomic, so both workers may run
    this; a delivery that fails is released and retried by the next sweep.
    Returns the number of alerts delivered."""
    from integrations import client_notify
    from integrations.consent_flow import canonical_phone, display_phone
    from integrations.repo import booking_repo

    by_client: dict[str, list[dict]] = {}
    for row in booking_repo.claim_receipt_alerts(RECEIPT_ALERT_DELAY_SECONDS):
        by_client.setdefault(canonical_phone(row["phone"]), []).append(row)
    sent = 0
    for rows in by_client.values():
        try:
            reason = ("клиент прислал файл (возможно чек) по оплате ссылкой"
                      if any(r.get("payment_method") == "link" for r in rows) else
                      "клиент прислал файл (возможно чек), оплата через ApiPay за 3 мин не пришла")
            name = next((r["customer_name"] for r in rows if r.get("customer_name")), None) or "без имени"
            booking = (f"{client_notify.fmt_slots(rows)} "
                       f"({', '.join(f'#{r['id']} {r['state']}' for r in rows)})")
            delivered = client_notify.alert_admin(
                reason, f"{name}, {display_phone(rows[0]['phone'])}", booking,
                action="Проверьте чек и подтвердите бронь вручную, если оплата есть.") != "failed"
        except Exception:
            logger.exception("[RECEIPT] Алерт по %s не собран", [r["id"] for r in rows])
            delivered = False
        if delivered:
            sent += 1
        else:
            booking_repo.release_receipt_alerts([r["id"] for r in rows])
    return sent


def note_receipt_file(phone: str) -> None:
    """A photo/PDF (possibly a receipt) came from `phone` and was not answered.

    Invoiced, unpaid booking → stamped; alert_unpaid_receipts alerts the admin
    if ApiPay does not confirm within ~3 min. A paid booking not over yet →
    nothing (the usual post-payment screenshot). No booking at all (none, or
    its link booking already expired/cancelled) → nothing can confirm it,
    so the admin is alerted now, once per number per day. A booking still in
    the consent dialog → nothing: no invoice exists yet.
    """
    from integrations import client_notify
    from integrations.consent_flow import display_phone
    from integrations.repo import booking_repo

    if booking_repo.mark_receipt_seen(phone) or booking_repo.has_active_booking(phone):
        return
    if not booking_repo.claim_no_booking_receipt_alert(phone):
        return
    try:
        delivered = client_notify.alert_admin(
            "клиент без неоплаченной брони прислал файл (возможно чек)",
            display_phone(phone), "неоплаченной брони нет",
            action="Проверьте файл: возможно, оплата по истёкшей или отменённой брони.")
    except Exception:
        delivered = "failed"
        logger.exception("[RECEIPT] no-booking alert for %s raised", phone)
    if delivered == "failed":
        booking_repo.release_no_booking_receipt_alert(phone)
