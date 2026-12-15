import json


class BaseButton:
    @staticmethod
    def get_buttons(text: str, buttons_list: list[str]) -> str:
        """Build a WhatsApp interactive button message JSON string."""
        payload = {
            "type": "button",
            "body": {"text": text},
            "action": {
                "buttons": [
                    {
                        "type": "reply",
                        "reply": {"id": f"id_{i}", "title": btn},
                    }
                    for i, btn in enumerate(buttons_list, start=1)
                ],
            },
        }
        return json.dumps(payload)

    @staticmethod
    def get_cta_url(text: str, display_text: str, url: str) -> str:
        """Build a WhatsApp interactive call-to-action URL message JSON string."""
        return json.dumps({
            "type": "cta_url",
            "body": {"text": text},
            "action": {
                "name": "cta_url",
                "parameters": {"display_text": display_text, "url": url},
            },
        })
