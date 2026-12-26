"""Voice notes are transcribed and then handled exactly like typed text."""
from types import SimpleNamespace

import pytest

from chat import llm
from handlers import message_handler, whatsapp_client
from integrations.providers.meta import parse_meta
from integrations.providers.payload import (
    IncomingWhatsAppMessage,
    OutboundChannel,
    WhatsAppBusiness,
    WhatsAppCustomer,
    WhatsAppMedia,
)
from integrations.providers.ycloud import parser_ycloud

TRANSCRIPT = "завтра в 20:00 на 2 часа"
SENDER = "+77001112233"


# --- provider parsers -------------------------------------------------------

def test_meta_audio_parsed():
    raw = {"entry": [{"id": "waba-1", "changes": [{"value": {
        "metadata": {"display_phone_number": "77000000001", "phone_number_id": "1"},
        "contacts": [{"profile": {"name": "Client"}, "wa_id": "77001112233"}],
        "messages": [{
            "from": "77001112233", "id": "wamid.A", "timestamp": "1765280000",
            "type": "audio",
            "audio": {"id": "media-9", "mime_type": "audio/ogg; codecs=opus",
                      "sha256": "abc", "voice": True},
        }],
    }}]}]}
    p = parse_meta(raw)
    assert p.message_type == "audio"
    assert p.text is None
    assert p.media.id == "media-9"
    assert p.media.mime_type == "audio/ogg; codecs=opus"


def test_ycloud_audio_parsed():
    raw = {"type": "whatsapp.inbound_message.received", "whatsappInboundMessage": {
        "id": "wamid.B", "from": "+77001112233", "fromUserId": "u1", "to": "+77000000001",
        "type": "audio",
        "audio": {"link": "https://api.ycloud.com/v2/whatsapp/media/download/x",
                  "mime_type": "audio/ogg; codecs=opus"},
    }}
    p = parser_ycloud(raw)
    assert p.message_type == "audio"
    assert p.media.id is None
    assert p.media.link == "https://api.ycloud.com/v2/whatsapp/media/download/x"
    assert p.media.mime_type == "audio/ogg; codecs=opus"


def _meta_raw(msg_type, body):
    return {"entry": [{"id": "waba-1", "changes": [{"value": {
        "metadata": {"display_phone_number": "77000000001", "phone_number_id": "1"},
        "contacts": [{"profile": {"name": "Client"}, "wa_id": "77001112233"}],
        "messages": [{"from": "77001112233", "id": "wamid.C", "type": msg_type, msg_type: body}],
    }}]}]}


def _ycloud_raw(msg_type, body):
    return {"whatsappInboundMessage": {
        "id": "wamid.D", "from": "+77001112233", "fromUserId": "u1", "to": "+77000000001",
        "type": msg_type, msg_type: body}}


@pytest.mark.no_db
@pytest.mark.parametrize("parse, raw", [(parse_meta, _meta_raw), (parser_ycloud, _ycloud_raw)])
@pytest.mark.parametrize("msg_type", ["image", "document"])
def test_media_caption_parsed_as_text(parse, raw, msg_type):
    """A file's caption is the client's text; a file without one has none.
    (A Meta document without a filename must not break parsing.)"""
    body = {"id": "media-1", "mime_type": "application/pdf"}
    p = parse(raw(msg_type, {**body, "caption": "Ертең бос уақыт бар ма?"}))
    assert p.message_type == msg_type
    assert p.text == "Ертең бос уақыт бар ма?"
    assert parse(raw(msg_type, body)).text is None


# --- download_media ---------------------------------------------------------

@pytest.fixture
def _download_env(monkeypatch):
    monkeypatch.setattr(whatsapp_client.test_context, "is_test_mode", lambda: False)
    monkeypatch.setattr(whatsapp_client.config, "get_bot_config",
                        lambda pid: {"access_token": "t", "ycloud_api_key": "k"})
    gets = []

    def fake_get(url, headers=None, timeout=None):
        gets.append(url)
        return SimpleNamespace(raise_for_status=lambda: None, content=b"bytes",
                               json=lambda: {"url": "https://cdn/x"})

    monkeypatch.setattr(whatsapp_client.requests, "get", fake_get)
    return gets


def test_download_media_ycloud_uses_link_without_id(_download_env):
    media = WhatsAppMedia(link="https://ycloud/x", mime_type="audio/ogg")
    assert whatsapp_client.download_media(OutboundChannel("ycloud", "1"), media) == b"bytes"
    assert _download_env == ["https://ycloud/x"]


def test_download_media_requires_link_for_ycloud_and_id_for_meta(_download_env):
    assert whatsapp_client.download_media(OutboundChannel("ycloud", "1"), WhatsAppMedia(id="m")) is None
    assert whatsapp_client.download_media(OutboundChannel("meta", "1"), WhatsAppMedia(link="l")) is None
    assert _download_env == []
    assert whatsapp_client.download_media(OutboundChannel("meta", "1"), WhatsAppMedia(id="m")) == b"bytes"


# --- transcribe_audio -------------------------------------------------------

@pytest.mark.parametrize("mime, name, sent_mime", [
    ("audio/mpeg", "voice.mp3", "audio/mpeg"),
    ("audio/ogg; codecs=opus", "voice.ogg", "audio/ogg"),
    (None, "voice.ogg", "audio/ogg"),
])
def test_transcribe_audio_mime(monkeypatch, mime, name, sent_mime):
    seen = {}

    def create(model, file):
        seen.update(model=model, file=file)
        return SimpleNamespace(text="  привет  ")

    monkeypatch.setattr(llm._client, "audio",
                        SimpleNamespace(transcriptions=SimpleNamespace(create=create)),
                        raising=False)
    assert llm.transcribe_audio(b"x", mime) == "привет"
    assert seen["model"] == llm.config.TRANSCRIBE_MODEL
    assert seen["file"] == (name, b"x", sent_mime)


# --- handler ----------------------------------------------------------------

def _setup(monkeypatch, bot_name, audio=b"ogg", transcript=TRANSCRIPT):
    calls = []
    monkeypatch.setattr(message_handler.config, "BOT_CONFIGS", {
        "pid": {"name": bot_name, "phone_number_id": "pid"},
    })
    monkeypatch.setattr(message_handler, "is_bot_paused", lambda phone: False)
    monkeypatch.setattr(message_handler, "is_existing_academy_client", lambda phone: False)
    monkeypatch.setattr(message_handler, "mark_as_read",
                        lambda channel, mid: calls.append(("read", mid)))
    monkeypatch.setattr(message_handler, "send_text_message",
                        lambda channel, to, text: calls.append(("send", text)))
    monkeypatch.setattr(message_handler, "download_media",
                        lambda channel, media: audio)

    def fake_transcribe(data, mime):
        if isinstance(transcript, Exception):
            raise transcript
        calls.append(("transcribe", data, mime))
        return transcript

    monkeypatch.setattr(message_handler, "transcribe_audio", fake_transcribe)
    monkeypatch.setattr(message_handler, "retrieve_context", lambda *a, **k: "")
    monkeypatch.setattr(message_handler.consent_flow, "handle_message", lambda *a: None)
    monkeypatch.setattr(message_handler._pg, "get_active_session", lambda *a: None)
    monkeypatch.setattr(message_handler, "get_existing_draft", lambda *a: None)
    monkeypatch.setattr(message_handler.booking, "get_free_windows", lambda: [])
    monkeypatch.setattr(message_handler, "_abandon_stale_trial_draft", lambda *a: False)
    monkeypatch.setattr(message_handler, "_active_trial_draft", lambda *a: None)

    def fake_route(history, text, **kw):
        calls.append(("route", text))
        return ("question_location", "ru")

    def fake_trial_route(history, text, **kw):
        calls.append(("route", text))
        return ("greeting", "ru")

    monkeypatch.setattr(message_handler, "route_incoming_message", fake_route)
    monkeypatch.setattr(message_handler, "route_trial_message", fake_trial_route)
    monkeypatch.setattr(message_handler, "get_ai_response",
                        lambda **kw: (calls.append(("llm",)) or ("Ответ", None)))
    monkeypatch.setattr(message_handler.booking_repo, "mark_receipt_seen",
                        lambda phone: calls.append(("receipt_seen", phone)))
    return calls


def _payload(msg_type="audio"):
    return IncomingWhatsAppMessage(
        provider="meta", provider_message_id=None, whatsapp_message_id="wa-1",
        message_type=msg_type, text=None,
        customer=WhatsAppCustomer(phone=SENDER),
        business=WhatsAppBusiness(phone_number_id="pid"),
        media=WhatsAppMedia(id="m1", mime_type="audio/ogg; codecs=opus"),
    )


def _sends(calls):
    return [c[1] for c in calls if c[0] == "send"]


def test_bot1_voice_reaches_booking_pipeline(monkeypatch):
    calls = _setup(monkeypatch, "dopsy_bot")
    message_handler.handle_incoming_message(_payload())

    assert ("transcribe", b"ogg", "audio/ogg; codecs=opus") in calls
    assert ("route", TRANSCRIPT) in calls
    assert calls.count(("read", "wa-1")) == 1
    assert not any("только текст" in s or "текстовые и голосовые" in s for s in _sends(calls))


@pytest.mark.parametrize("bot_name", ["dopsy_fs_school", "dopsy_boxing"])
def test_academy_voice_reaches_text_pipeline(monkeypatch, bot_name):
    calls = _setup(monkeypatch, bot_name)
    message_handler.handle_incoming_message(_payload())

    assert ("route", TRANSCRIPT) in calls
    assert calls.count(("read", "wa-1")) == 1
    assert not any("прослушать" in s for s in _sends(calls))


@pytest.mark.parametrize("bot_name", ["dopsy_bot", "dopsy_fs_school"])
@pytest.mark.parametrize("audio, transcript", [
    (None, TRANSCRIPT),
    (b"ogg", RuntimeError("openai down")),
    (b"ogg", "   "),
])
def test_voice_failure_sends_fallback(monkeypatch, bot_name, audio, transcript):
    calls = _setup(monkeypatch, bot_name, audio=audio, transcript=transcript)
    message_handler.handle_incoming_message(_payload())

    assert _sends(calls) == [message_handler._VOICE_FAILED_REPLY]
    assert not any(c[0] == "route" for c in calls)


def test_oversized_voice_is_not_transcribed(monkeypatch):
    calls = _setup(monkeypatch, "dopsy_bot", audio=b"x" * 11)
    monkeypatch.setattr(message_handler.config, "VOICE_MAX_BYTES", 10)
    message_handler.handle_incoming_message(_payload())

    assert _sends(calls) == [message_handler._VOICE_FAILED_REPLY]
    assert not any(c[0] in ("transcribe", "route") for c in calls)


def test_academy_video_still_gets_reply(monkeypatch):
    calls = _setup(monkeypatch, "dopsy_fs_school")
    message_handler.handle_incoming_message(_payload("video"))

    assert _sends(calls) == [message_handler._ACADEMY_VIDEO_REPLY]
    assert "видеосообщения" in message_handler._ACADEMY_VIDEO_REPLY
    assert not any(c[0] in ("transcribe", "route") for c in calls)


def test_arena_video_still_gets_non_text_reply(monkeypatch):
    calls = _setup(monkeypatch, "dopsy_bot")
    message_handler.handle_incoming_message(_payload("video"))

    assert _sends(calls) == [message_handler._NON_TEXT_REPLY]
    assert "текстовые и голосовые" in message_handler._NON_TEXT_REPLY
    assert not any(c[0] == "receipt_seen" for c in calls)


# --- files (receipts) — ТЗ item 5 -------------------------------------------

def _file(msg_type, caption=None):
    p = _payload(msg_type)
    p.text = caption
    p.media = WhatsAppMedia(id="m2", mime_type="application/pdf" if msg_type == "document"
                            else "image/jpeg")
    return p


@pytest.mark.parametrize("msg_type", ["document", "image"])
def test_arena_receipt_without_caption_is_silent(monkeypatch, msg_type):
    calls = _setup(monkeypatch, "dopsy_bot")
    message_handler.handle_incoming_message(_file(msg_type))

    assert _sends(calls) == [], "no reply to a file"
    assert not any(c[0] == "read" for c in calls), "left unread for the admin"
    assert ("receipt_seen", SENDER) in calls
    assert not any(c[0] in ("route", "llm") for c in calls)


@pytest.mark.parametrize("msg_type", ["document", "image"])
def test_arena_receipt_caption_is_answered_as_text(monkeypatch, msg_type):
    calls = _setup(monkeypatch, "dopsy_bot")
    message_handler.handle_incoming_message(_file(msg_type, "Ертең бос уақыт бар ма?"))

    assert ("route", "Ертең бос уақыт бар ма?") in calls
    assert len(_sends(calls)) == 1
    assert ("receipt_seen", SENDER) in calls


def test_arena_receipt_seen_failure_still_silent(monkeypatch):
    calls = _setup(monkeypatch, "dopsy_bot")

    def boom(phone):
        raise RuntimeError("db down")

    monkeypatch.setattr(message_handler.booking_repo, "mark_receipt_seen", boom)
    message_handler.handle_incoming_message(_file("document"))
    assert _sends(calls) == []


@pytest.mark.parametrize("bot_name", ["dopsy_fs_school", "dopsy_boxing"])
@pytest.mark.parametrize("msg_type", ["document", "image"])
@pytest.mark.parametrize("caption", [None, "Сколько стоит?"])
def test_academy_image_and_document_unchanged(monkeypatch, bot_name, msg_type, caption):
    calls = _setup(monkeypatch, bot_name)
    message_handler.handle_incoming_message(_file(msg_type, caption))

    assert calls == [], "academy: silent, unread, no receipt tracking"
