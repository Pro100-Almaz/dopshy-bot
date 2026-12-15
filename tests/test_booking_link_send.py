"""The website link goes out as its own cta_url message before the flow reply."""

from types import SimpleNamespace

import pytest
import requests

from handlers import message_handler as mh

pytestmark = pytest.mark.no_db

CTA = '{"type":"cta_url"}'


def _patch(monkeypatch, fake):
    monkeypatch.setattr(mh, "_send_text_message", fake)  # raw sender, under the swallowing wrapper
    monkeypatch.setattr(mh, "append_message", lambda *a: None)


def test_link_sent_before_reply(monkeypatch):
    sent = []
    _patch(monkeypatch, lambda c, to, t: sent.append(t))
    mh._send_flow_reply(object(), "7", "c", SimpleNamespace(pending_link=(CTA, "NOTE https://x")), "REPLY")
    assert sent == [CTA, "REPLY"]


def test_link_send_failure_falls_back_to_text_note(monkeypatch):
    sent = []

    def fake(c, to, t):
        if "cta_url" in t:
            raise requests.HTTPError("400")
        sent.append(t)
    _patch(monkeypatch, fake)
    mh._send_flow_reply(object(), "7", "c", SimpleNamespace(pending_link=(CTA, "NOTE")), "REPLY")
    assert sent == ["NOTE\n\nREPLY"]


def test_no_link_sends_only_reply(monkeypatch):
    sent = []
    _patch(monkeypatch, lambda c, to, t: sent.append(t))
    mh._send_flow_reply(object(), "7", "c", SimpleNamespace(pending_link=None), "REPLY")
    assert sent == ["REPLY"]


def test_failed_link_not_recorded_in_history(monkeypatch):
    hist = []

    def fake(c, to, t):
        if "cta_url" in t:
            raise requests.HTTPError("400")
    monkeypatch.setattr(mh, "_send_text_message", fake)
    monkeypatch.setattr(mh, "append_message", lambda c, role, t: hist.append(t))
    mh._send_flow_reply(object(), "7", "c", SimpleNamespace(pending_link=(CTA, "NOTE")), "REPLY")
    assert hist == ["NOTE\n\nREPLY"]
