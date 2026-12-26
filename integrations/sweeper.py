"""Per-row cleanup for the expired-booking sweeper (kept import-light for tests)."""
import logging

import config
from chat.conversation import clear_history
from integrations.repo import postgres
from integrations.repo.utils import phone_variants

logger = logging.getLogger(__name__)


def cancel_expired_row(b: dict) -> None:
    """Cancel one expired booking, then drop the client's Bot-1 chat history so a
    stale time from the abandoned conversation cannot resurface in a new one."""
    pid = config.WHATSAPP_PHONE_NUMBER_ID_BOT_1
    target = "unpaid" if b.get("state") == "awaiting_payment" else "cancelled"
    postgres.cancel_booking_trial(
        config.BOT_CONFIGS[pid]['name'], b["id"],
        actor_type="system", reason="ttl_expired", target_state=target,
    )
    # bookings.phone is digits-only; the live chat key uses the raw sender id
    # (Meta: digits, YCloud: '+digits'), so clear every spelling.
    for variant in phone_variants(b["phone"]):
        try:
            clear_history(f"{pid}:{variant}")
        except Exception as exc:
            logger.error("[SWEEPER] clear_history failed for booking %s: %s", b["id"], exc)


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
