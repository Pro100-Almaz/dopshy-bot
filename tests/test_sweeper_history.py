import config
from integrations import sweeper


def test_sweeper_clears_history_after_cancel(monkeypatch):
    calls, kwargs, cleared = [], [], []
    monkeypatch.setattr(sweeper.postgres, "cancel_booking_trial",
                        lambda *a, **k: (calls.append(a), kwargs.append(k)))
    monkeypatch.setattr(sweeper, "clear_history", cleared.append)
    sweeper.cancel_expired_row({"id": 5, "phone": "77001112233", "state": "draft"})
    assert calls and calls[0][1] == 5
    assert kwargs[-1]["target_state"] == "cancelled"
    pid = config.WHATSAPP_PHONE_NUMBER_ID_BOT_1
    assert f"{pid}:77001112233" in cleared and f"{pid}:+77001112233" in cleared


def test_sweeper_unpaid_target_for_awaiting_payment(monkeypatch):
    kwargs = []
    monkeypatch.setattr(sweeper.postgres, "cancel_booking_trial", lambda *a, **k: kwargs.append(k))
    monkeypatch.setattr(sweeper, "clear_history", lambda _k: None)
    sweeper.cancel_expired_row({"id": 6, "phone": "77001112233", "state": "awaiting_payment"})
    assert kwargs[-1]["target_state"] == "unpaid"


def test_sweeper_clear_failure_is_swallowed(monkeypatch):
    monkeypatch.setattr(sweeper.postgres, "cancel_booking_trial", lambda *a, **k: None)
    def boom(_): raise RuntimeError("x")
    monkeypatch.setattr(sweeper, "clear_history", boom)
    sweeper.cancel_expired_row({"id": 5, "phone": "77001112233"})
