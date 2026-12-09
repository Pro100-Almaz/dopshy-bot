"""Per-row cleanup for the expired-booking sweeper (kept import-light for tests)."""
import logging

import config
from chat.conversation import clear_history
from integrations.repo import postgres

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
    try:
        clear_history(f"{pid}:{b['phone']}")
    except Exception as exc:
        logger.error("[SWEEPER] clear_history failed for booking %s: %s", b["id"], exc)
