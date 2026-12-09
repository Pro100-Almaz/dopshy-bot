import config
from integrations import sweeper


def test_sweeper_clears_history_after_cancel(monkeypatch):
    calls, cleared = [], []
    monkeypatch.setattr(sweeper.postgres, "cancel_booking_trial", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(sweeper, "clear_history", cleared.append)
    sweeper.cancel_expired_row({"id": 5, "phone": "77001112233", "state": "draft"})
    assert calls and calls[0][1] == 5
    assert cleared == [f"{config.WHATSAPP_PHONE_NUMBER_ID_BOT_1}:77001112233"]


def test_sweeper_clear_failure_is_swallowed(monkeypatch):
    monkeypatch.setattr(sweeper.postgres, "cancel_booking_trial", lambda *a, **k: None)
    def boom(_): raise RuntimeError("x")
    monkeypatch.setattr(sweeper, "clear_history", boom)
    sweeper.cancel_expired_row({"id": 5, "phone": "77001112233"})
