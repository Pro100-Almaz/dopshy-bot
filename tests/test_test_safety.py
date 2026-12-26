"""Tests can never reach a real HTTP API (WhatsApp/YCloud/ApiPay/OpenAI)."""

import pytest
import requests


@pytest.mark.no_db
def test_network_is_blocked_in_tests():
    for call in (requests.post, requests.get):
        with pytest.raises(requests.ConnectionError):
            call("https://api.ycloud.com/v2/whatsapp/messages", timeout=1)
    with pytest.raises(requests.ConnectionError):
        requests.request("POST", "https://bx.apipay.kz/api/v1/invoices", timeout=1)
