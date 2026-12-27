"""Meta WhatsApp Cloud API client — send messages."""
import json
import logging
import uuid

import requests
import config
from integrations import test_context
from integrations.providers.payload import OutboundChannel, WhatsAppMedia

logger = logging.getLogger(__name__)

_GRAPH = "https://graph.facebook.com/v22.0"


def download_media(channel: OutboundChannel, media:WhatsAppMedia) -> bytes | None:
    """Resolve a media_id to its temporary URL and download the bytes. None on failure."""
    if test_context.is_test_mode():
        # The console only sends text; there is no real media to fetch.
        return None
    bot_config = config.get_bot_config(channel.phone_number_id)
    # Meta fetches by media id; YCloud by the inbound link (id may be absent).
    if not bot_config or not (media.id if channel.provider == "meta" else media.link):
        return None
    if channel.provider == "meta":
        headers = {"Authorization": f"Bearer {bot_config['access_token']}"}
        try:
            meta = requests.get(f"{_GRAPH}/{media.id}", headers=headers, timeout=10)
            meta.raise_for_status()
            url = meta.json().get("url")
            if not url:
                return None
            response = requests.get(url, headers=headers, timeout=30)
            response.raise_for_status()
            return response.content
        except Exception as exc:
            logger.error("Media download failed for %s: %s", media.id, exc)
            return None
    else:
        try:
            response = requests.get(
                media.link,
                headers={"X-API-Key": bot_config['ycloud_api_key']},
                timeout=30
            )
            response.raise_for_status()
            return response.content
        except Exception as exc:
            logger.error("Media download failed for %s: %s", media.id or media.link, exc)
            return None


def send_text_message(channel: OutboundChannel, to: str, text: str) -> dict:
    """
    Send a plain-text WhatsApp message.

    Args:
        to: Recipient's phone number in international format (e.g. "77001234567")
           or a group JID.
        text: Message body.
    Returns:
        API response JSON.
    """
    if test_context.is_test_mode():
        # Agent-test console: collect the reply instead of delivering it. This is
        # the single seam every flow module's outbound send passes through.
        test_context.capture_reply(to, text)
        return {"messages": [{"id": f"console-{uuid.uuid4().hex}"}]}

    # Local test instance: never message a number outside BOT_ONLY_NUMBERS
    # (the local DB holds real clients' bookings; its sweepers must stay quiet).
    if not config.bot_number_allowed(to):
        logger.warning("Outbound to %s refused — not in BOT_ONLY_NUMBERS", to)
        return {"messages": [{"id": "refused-not-allowlisted"}]}
    # «FS Dopsy» system customer (ТЗ item 2): not a person, never messaged.
    if config.is_fs_dopsy_phone(to):
        logger.info("Outbound to FS Dopsy number %s skipped", to)
        return {"messages": [{"id": "refused-fs-dopsy"}]}

    # Context-free backstop. contextvars can be lost (a raw threading.Thread, a
    # scheduler job acting on a sandbox row), and the ambient flag is then gone.
    # A console phone is never a real subscriber, so refuse rather than dial it.
    from integrations.repo.agent_test_repo import is_test_phone

    if is_test_phone(to):
        logger.error(
            "Refusing outbound send to console test phone %s — sandbox context was lost.", to
        )
        return {"messages": [{"id": "refused-test-phone"}]}

    provider = channel.provider
    bot_config = config.get_bot_config(channel.phone_number_id)
    if not bot_config:
        raise ValueError(f"Bot config not found for phone number ID: {channel.phone_number_id}")

    if provider == 'meta':
        headers = {
            "Authorization": f"Bearer {bot_config['access_token']}",
            "Content-Type": "application/json",
        }
        payload = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to,
            "type": "text",
            "text": {"preview_url": False, "body": text},
        }
        try:
            payload["interactive"] = json.loads(text)
            payload["type"] = "interactive"
            payload.pop("text")
        except Exception:
            pass

        url = config.get_whatsapp_api_url(channel.phone_number_id)

    else:
        headers = {
            "X-API-Key": bot_config['ycloud_api_key'],
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        payload = {
            "from": bot_config["ycloud_from"],
            "to": to,
            "type": "text",
            "text": {"preview_url": False, "body": text},
        }
        try:
            payload["interactive"] = json.loads(text)
            payload["type"] = "interactive"
            payload.pop("text")
        except Exception:
            pass

        url = config.get_ycloud_api_url()

    response = requests.post(
        url,
        json=payload,
        headers=headers,
        timeout=10
    )
    if not response.ok:
        # Surface Meta's error body — it carries the OAuthException code/subcode
        # that explains a 403 (expired token, wrong WABA, missing permission, …).
        logger.error(
            "send_text_message failed: %s %s → %s",
            response.status_code, url, response.text,
        )
    response.raise_for_status()
    return response.json()


def send_template_message(channel: OutboundChannel, to: str, name: str,
                          language: str, body_params: list[str] | None = None) -> dict:
    """Send a Meta-approved template message (Meta Cloud API or YCloud).

    The only way to reach a client who has not written in the last 24 hours —
    free-form text is rejected outside that window. `body_params` fill the
    template's {{1}}, {{2}}, … in order (no newlines allowed by Meta).
    Raises on an HTTP error, like `send_text_message`.
    """
    if test_context.is_test_mode():
        test_context.capture_reply(to, f"[template {name}] {' | '.join(body_params or [])}")
        return {"messages": [{"id": f"console-{uuid.uuid4().hex}"}]}

    from integrations.repo.agent_test_repo import is_test_phone

    if not config.bot_number_allowed(to):
        logger.warning("Template to %s refused — not in BOT_ONLY_NUMBERS", to)
        return {"messages": [{"id": "refused-not-allowlisted"}]}
    if config.is_fs_dopsy_phone(to):
        logger.info("Template to FS Dopsy number %s skipped", to)
        return {"messages": [{"id": "refused-fs-dopsy"}]}
    if is_test_phone(to):
        logger.error("Refusing template send to console test phone %s.", to)
        return {"messages": [{"id": "refused-test-phone"}]}

    bot_config = config.get_bot_config(channel.phone_number_id)
    if not bot_config:
        raise ValueError(f"Bot config not found for phone number ID: {channel.phone_number_id}")

    template = {"name": name, "language": {"code": language}}
    if body_params:
        template["components"] = [{
            "type": "body",
            "parameters": [{"type": "text", "text": str(p)} for p in body_params],
        }]

    if channel.provider == "meta":
        headers = {"Authorization": f"Bearer {bot_config['access_token']}",
                   "Content-Type": "application/json"}
        payload = {"messaging_product": "whatsapp", "recipient_type": "individual",
                   "to": to, "type": "template", "template": template}
        url = config.get_whatsapp_api_url(channel.phone_number_id)
    else:
        headers = {"X-API-Key": bot_config["ycloud_api_key"],
                   "Accept": "application/json", "Content-Type": "application/json"}
        payload = {"from": bot_config["ycloud_from"], "to": to,
                   "type": "template", "template": template}
        url = config.get_ycloud_api_url()

    response = requests.post(url, json=payload, headers=headers, timeout=10)
    if not response.ok:
        logger.error("send_template_message failed: %s %s → %s",
                     response.status_code, url, response.text)
    response.raise_for_status()
    return response.json()


def mark_as_read(channel: OutboundChannel, message_id: str) -> None:
    if test_context.is_test_mode():
        return

    provider = channel.provider

    bot_config = config.get_bot_config(channel.phone_number_id)
    if not bot_config:
        raise ValueError(f"Unknown phone_number_id: {channel.phone_number_id}")


    if provider == 'meta':
        headers = {
            "Authorization": f"Bearer {bot_config['access_token']}",
            "Content-Type": "application/json",
        }
        payload = {
            "messaging_product": "whatsapp",
            "status": "read",
            "message_id": message_id,
        }
        url = config.get_whatsapp_api_url(channel.phone_number_id)

    else:
        headers = {
            "accept": "application/json",
            "X-API-KEY": bot_config['ycloud_api_key']
        }

        url = config.get_ycloud_mark_as_read_url(message_id)

    try:
        requests.post(
            url,
            headers=headers,
            timeout=5,
        )

    except Exception:
        pass  # Non-critical — don't crash if read receipt fails
