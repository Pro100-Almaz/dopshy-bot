"""Tests can never reach a real HTTP API (WhatsApp/YCloud/ApiPay/OpenAI)."""

import httpx
import pytest
import requests


@pytest.mark.no_db
def test_network_is_blocked_in_tests():
    for call in (requests.post, requests.get):
        with pytest.raises(requests.ConnectionError):
            call("https://api.ycloud.com/v2/whatsapp/messages", timeout=1)
    with pytest.raises(requests.ConnectionError):
        requests.request("POST", "https://bx.apipay.kz/api/v1/invoices", timeout=1)


@pytest.mark.no_db
def test_sessions_and_httpx_are_blocked_too():
    """gspread/google-auth use a requests.Session; the OpenAI SDK uses httpx."""
    with pytest.raises(requests.ConnectionError):
        requests.Session().get("https://oauth2.googleapis.com/token", timeout=1)
    with pytest.raises(httpx.ConnectError):
        httpx.Client().get("https://api.openai.com/v1/models")
