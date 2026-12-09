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
