"""Independent tester: edge cases at the academy-subscriptions trust boundaries.

Rows are tagged `EDGT` and removed in teardown (conftest TRUNCATE skips academy tables).
"""

import base64
import os
import re
import uuid
from datetime import date
from pathlib import Path

import pytest
from flask import Flask

import config
from blueprints.academy_api import academy_api
from blueprints.academy_subscription_api import academy_subscription_api
from integrations.repo import academy_subscription_repo as repo
from integrations.repo.postgres import _conn

_KEY = "test-key"
_HDR = {"X-API-Key": _KEY}
_ACTOR = {"email": "m@edgt.kz", "name": "manager"}
_JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64


def _sql(query: str, params=()):
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(query, params)
            return cur.fetchone() if cur.description else None


def _wipe():
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM academy_groups WHERE group_name LIKE 'EDGT%%'")
            groups = [r[0] for r in cur.fetchall()]
            cur.execute("DELETE FROM academy_trials WHERE group_id = ANY(%s)", (groups,))
            cur.execute("DELETE FROM academy_users WHERE assigned_group_id = ANY(%s) OR child_name LIKE 'EDGT%%'",
                        (groups,))
            cur.execute("DELETE FROM academy_groups WHERE id = ANY(%s)", (groups,))
            cur.execute("DELETE FROM customers WHERE name LIKE 'EDGT%%'")
            cur.execute("DELETE FROM academy_client_changes WHERE actor_email = 'm@edgt.kz'")


@pytest.fixture(autouse=True)
def _clean(tmp_path, monkeypatch):
    monkeypatch.setenv("ACADEMY_ATTACHMENTS_DIR", str(tmp_path / "att"))
    _wipe()
    yield
    _wipe()


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(config, "X_SERVICE_TOKEN", _KEY)
    monkeypatch.setattr("blueprints.academy_api.refresh_all_groups", lambda: None)
    monkeypatch.setattr("blueprints.academy_api.refresh_all_trials", lambda: None)
    app = Flask(__name__)
    app.register_blueprint(academy_api)
    app.register_blueprint(academy_subscription_api)
    return app.test_client()


@pytest.fixture()
def today(monkeypatch):
    state = {"d": date(2027, 1, 10)}
    monkeypatch.setattr(repo, "today", lambda: state["d"])
    return lambda d: state.update(d=d)


def _group(sport: str = "football") -> int:
    return _sql("INSERT INTO academy_groups (group_name, group_type) VALUES (%s, %s) RETURNING id",
                (f"EDGT {uuid.uuid4().hex[:8]}", sport))[0]


def _student(group_id: int, phone: str = "77010000701", name: str = "EDGT kid") -> int:
    return _sql("INSERT INTO academy_users (child_name, parent_phone, assigned_group_id) VALUES (%s, %s, %s) "
                "RETURNING id", (name, phone, group_id))[0]


def _fs_month() -> int:
    return _sql("SELECT id FROM academy_subscription_types WHERE sport='football' AND name='1 месяц'")[0]


def _create(client, student_id, group_id, **extra):
    body = {"student_id": student_id, "group_id": group_id, "type_id": _fs_month(), "start_date": "2027-01-10",
            "payment_method": "cash", "actor": _ACTOR, **extra}
    return client.post("/api/football/subscriptions", json=body, headers=_HDR)


def _active(client, student_id, group_id, **extra) -> dict:
    r = _create(client, student_id, group_id, **extra)
    assert r.status_code == 201, r.get_json()
    sub_id = r.get_json()["data"]["subscription"]["id"]
    r = client.post(f"/api/football/subscriptions/{sub_id}/confirm-payment", json={}, headers=_HDR)
    assert r.status_code == 200, r.get_json()
    return r.get_json()["data"]["subscription"]


# ---------------------------------------------------------------- B1 seeds / constraints (spec §4.1, §8.2)


def test_seed_catalog_rows_exact():
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT sport, audience, name, duration_months, price, perks FROM academy_subscription_types "
                        "WHERE name IN ('1 месяц','2 раза в неделю','3 месяца','Топтық','Шағын топ','Жеке') "
                        "ORDER BY sport, audience, price")
            types = cur.fetchall()
            cur.execute("SELECT sport, name, amount FROM academy_discount_types "
                        "WHERE name IN ('Второй ребёнок','Многодетная семья') ORDER BY amount")
            discounts = cur.fetchall()
    assert types == [
        ("boxing", "adult", "Топтық", 1, 40000, None),
        ("boxing", "adult", "Шағын топ", 1, 50000, None),
        ("boxing", "adult", "Жеке", 1, 60000, None),
        ("boxing", "child", "Топтық", 1, 30000, None),
        ("boxing", "child", "Шағын топ", 1, 40000, None),
        ("boxing", "child", "Жеке", 1, 50000, None),
        ("football", "child", "2 раза в неделю", 1, 23000, None),
        ("football", "child", "1 месяц", 1, 28000, None),
        ("football", "child", "3 месяца", 3, 75000, "форма в подарок"),
    ]
    assert discounts == [("football", "Многодетная семья", 3000), ("football", "Второй ребёнок", 5000)]


def test_db_rejects_bad_status_and_payment_method():
    import psycopg2

    student_id = _student(_group())
    for status, method in (("paid", "cash"), ("active", "card")):
        with pytest.raises(psycopg2.errors.CheckViolation):
            _sql("INSERT INTO academy_subscriptions (sport, user_id, type_name, duration_months, start_date, "
                 "end_date, base_price, final_price, payment_method, status) VALUES ('football', %s, 'EDGT', 1, "
                 "'2027-01-10', '2027-02-10', 1, 1, %s, %s)", (student_id, method, status))


def test_daily_recompute_job_scheduled_at_0010_almaty():
    src = Path(__file__).resolve().parent.parent.joinpath("app.py").read_text()
    assert re.search(r"add_job\(\s*_recompute_academy_subscribed,\s*trigger=\"cron\",\s*hour=0,\s*minute=10", src)
    assert "BackgroundScheduler(timezone=config.BOOKING_TIMEZONE)" in src


# ---------------------------------------------------------------- B3 boundaries / trust


def test_extend_days_and_reason_boundaries_accepted(client, today):
    group_id = _group()
    sub = _active(client, _student(group_id), group_id)  # ends 2027-02-10
    url = f"/api/football/subscriptions/{sub['id']}/extend"
    r = client.post(url, json={"days": 1, "reason": "x" * 500}, headers=_HDR)
    assert r.status_code == 200 and r.get_json()["data"]["subscription"]["end_date"] == "2027-02-11"
    r = client.post(url, json={"days": 90, "reason": "y"}, headers=_HDR)
    assert r.status_code == 200 and r.get_json()["data"]["subscription"]["end_date"] == "2027-05-12"
    for bad in ({"days": True, "reason": "ok"}, {"days": 2.0, "reason": "ok"}, {"days": -1, "reason": "ok"},
                {"days": 2, "reason": 123}):
        assert client.post(url, json=bad, headers=_HDR).status_code == 422, bad


def test_actor_is_admin_must_be_literal_true(client, today):
    group_id = _group()
    student_id = _student(group_id)
    for flag in ("true", 1, "1"):
        r = _create(client, student_id, group_id, custom_discount_amount=1000, custom_discount_reason="x",
                    actor_is_admin=flag)
        assert r.status_code == 403, flag
        r = client.post("/api/football/subscriptions/quote",
                        json={"type_id": _fs_month(), "start_date": "2027-01-10", "custom_discount_amount": 1000,
                              "actor_is_admin": flag}, headers=_HDR)
        assert r.status_code == 403, flag
    sub = _active(client, student_id, group_id)
    assert sub["payment_confirmed_at"]
    r = client.delete(f"/api/football/students/{student_id}", json={"actor_is_admin": "true"}, headers=_HDR)
    assert r.status_code == 409 and r.get_json()["code"] == "STUDENT_HAS_PAYMENTS"


def test_custom_discount_up_to_price_only(client, today):
    group_id = _group()
    student_id = _student(group_id)
    r = _create(client, student_id, group_id, custom_discount_amount=99999, custom_discount_reason="free",
                actor_is_admin=True)
    assert r.status_code == 422 and r.get_json()["field"] == "custom_discount_amount", r.get_json()
    r = _create(client, student_id, group_id, custom_discount_amount=28000, custom_discount_reason="free",
                actor_is_admin=True)
    assert r.status_code == 201, r.get_json()
    assert r.get_json()["data"]["subscription"]["final_price"] == 0


def test_quote_rejects_negative_custom_discount(client):
    """A negative manual discount must never raise the price above the catalog."""
    r = client.post("/api/football/subscriptions/quote",
                    json={"type_id": _fs_month(), "start_date": "2027-01-10", "custom_discount_amount": -5000,
                          "actor_is_admin": True}, headers=_HDR)
    assert r.status_code == 422, r.get_json()


def test_unfreeze_same_day_adds_zero(client, today):
    group_id = _group()
    sub = _active(client, _student(group_id), group_id)
    client.post(f"/api/football/subscriptions/{sub['id']}/freeze", json={"reason": "a"}, headers=_HDR)
    data = client.post(f"/api/football/subscriptions/{sub['id']}/unfreeze", json={"reason": "b"},
                       headers=_HDR).get_json()["data"]["subscription"]
    assert data["end_date"] == "2027-02-10" and data["events"][-1]["days"] == 0


def test_frozen_cannot_be_cancelled_or_confirmed(client, today):
    group_id = _group()
    sub = _active(client, _student(group_id), group_id)
    client.post(f"/api/football/subscriptions/{sub['id']}/freeze", json={"reason": "a"}, headers=_HDR)
    for action, body in (("cancel", {"reason": "x"}), ("confirm-payment", {}), ("freeze", {"reason": "x"})):
        r = client.post(f"/api/football/subscriptions/{sub['id']}/{action}", json=body, headers=_HDR)
        code = "ALREADY_CONFIRMED" if action == "confirm-payment" else "INVALID_STATE"
        assert r.status_code == 409 and r.get_json()["code"] == code, action


def test_extend_must_not_overlap_next_subscription(client, today):
    """Spec §4.2: no two non-cancelled subscriptions of a student may overlap."""
    group_id = _group()
    student_id = _student(group_id)
    first = _active(client, student_id, group_id)  # 2027-01-10 .. 2027-02-10
    assert _create(client, student_id, group_id, start_date="2027-02-10").status_code == 201
    r = client.post(f"/api/football/subscriptions/{first['id']}/extend", json={"days": 5, "reason": "x"},
                    headers=_HDR)
    assert r.status_code == 409, r.get_json()
    assert r.get_json()["code"] == "SUBSCRIPTION_OVERLAP"


def test_unfreeze_must_not_overlap_next_subscription(client, today):
    """Owner decision: unfreeze gets the same 409 as extend; cancel the renewal (or wait) first."""
    group_id = _group()
    student_id = _student(group_id)
    first = _active(client, student_id, group_id)  # 2027-01-10 .. 2027-02-10
    client.post(f"/api/football/subscriptions/{first['id']}/freeze", json={"reason": "a"}, headers=_HDR)
    assert _create(client, student_id, group_id, start_date="2027-02-10").status_code == 201
    today(date(2027, 1, 15))
    r = client.post(f"/api/football/subscriptions/{first['id']}/unfreeze", json={"reason": "b"}, headers=_HDR)
    assert r.status_code == 409 and r.get_json()["code"] == "SUBSCRIPTION_OVERLAP", r.get_json()
    assert _sql("SELECT status FROM academy_subscriptions WHERE id = %s", (first["id"],))[0] == "frozen"


def test_legacy_subscriber_with_pending_renewal_keeps_subscribed(client, today):
    """Review focus #1: a current (legacy) subscriber must not flip to false just because a
    renewal was entered and is waiting for an admin to confirm payment."""
    group_id = _group()
    legacy = _student(group_id, name="EDGT legacy")
    _sql("UPDATE academy_users SET subscribed = TRUE WHERE id = %s", (legacy,))
    assert _create(client, legacy, group_id).status_code == 201
    assert _sql("SELECT subscribed FROM academy_users WHERE id = %s", (legacy,))[0] is True


def test_student_subscriptions_other_sport_is_404(client, today):
    group_id = _group()
    student_id = _student(group_id)
    _create(client, student_id, group_id)
    assert client.get(f"/api/boxing/students/{student_id}/subscriptions", headers=_HDR).status_code == 404


def test_subscription_queue_scoped_by_sport(client, today):
    group_id = _group()
    _create(client, _student(group_id), group_id)
    boxing = client.get("/api/boxing/subscriptions?status=pending_payment", headers=_HDR).get_json()["data"]["subscriptions"]
    assert all(s["sport"] == "boxing" for s in boxing)
    assert client.get("/api/football/subscriptions?status=bogus", headers=_HDR).status_code == 400


# ---------------------------------------------------------------- B5 attachments


def _comment(client, student_id, **body):
    return client.post(f"/api/football/students/{student_id}/comments", json={"actor": _ACTOR, **body},
                       headers=_HDR)


def test_attachment_boundaries_and_types(client):
    student_id = _student(_group())
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    webp = b"RIFF\x00\x00\x00\x00WEBPVP8 " + b"\x00" * 16
    exact = _JPEG + b"\x00" * (5 * 1024 * 1024 - len(_JPEG))
    for data, mime in ((png, "image/png"), (webp, "image/webp"), (exact, "image/jpeg")):
        r = _comment(client, student_id, text="ok", attachment={"name": "f", "mime": mime,
                                                                 "base64": base64.b64encode(data).decode()})
        assert r.status_code == 201, (mime, r.get_json())
        assert r.get_json()["data"]["attachment"]["mime"] == mime
    assert _comment(client, student_id, text="x" * 2000).status_code == 201
    svg = b"<svg xmlns='http://www.w3.org/2000/svg'/>"
    r = _comment(client, student_id, text="svg", attachment={"name": "a.svg", "mime": None,
                                                              "base64": base64.b64encode(svg).decode()})
    assert r.status_code == 422
    # Path traversal in the name is stripped to the last component.
    r = _comment(client, student_id, text="trav", attachment={"name": "../../etc/passwd.jpg", "mime": "image/jpeg",
                                                               "base64": base64.b64encode(_JPEG).decode()})
    assert r.get_json()["data"]["attachment"]["name"] == "passwd.jpg"


def test_attachment_name_with_newline_still_downloads(client):
    """A client-chosen file name must never make the download route fail (header injection)."""
    student_id = _student(_group())
    r = _comment(client, student_id, text="nl", attachment={"name": "a\r\nX-Evil: 1.jpg", "mime": "image/jpeg",
                                                             "base64": base64.b64encode(_JPEG).decode()})
    assert r.status_code in (201, 422)
    if r.status_code == 201:
        got = client.get(f"/api/football/comments/{r.get_json()['data']['id']}/attachment", headers=_HDR)
        assert got.status_code == 200 and got.data == _JPEG
        assert "X-Evil" not in got.headers


def test_attachment_file_missing_on_disk_is_404(client):
    student_id = _student(_group())
    comment = _comment(client, student_id, text="f", attachment={"name": "a.jpg", "mime": "image/jpeg",
                                                                  "base64": base64.b64encode(_JPEG).decode()})
    cid = comment.get_json()["data"]["id"]
    path = _sql("SELECT attachment_path FROM academy_student_comments WHERE id = %s", (cid,))[0]
    os.remove(os.path.join(os.environ["ACADEMY_ATTACHMENTS_DIR"], path))
    assert client.get(f"/api/football/comments/{cid}/attachment", headers=_HDR).status_code == 404


# ---------------------------------------------------------------- B6 archive


def test_archive_does_not_lose_subscriptions_or_current_subscription(client, today):
    group_id = _group()
    student_id = _student(group_id)
    sub = _active(client, student_id, group_id)
    client.post(f"/api/football/students/{student_id}/archive", json={"actor": _ACTOR}, headers=_HDR)
    archived = client.get("/api/football/students?archived=true", headers=_HDR).get_json()["data"]["students"]
    row = next(s for s in archived if s["id"] == student_id)
    assert row["current_subscription"]["id"] == sub["id"]
    # Archive twice keeps the first timestamp.
    first = _sql("SELECT archived_at FROM academy_users WHERE id = %s", (student_id,))[0]
    client.post(f"/api/football/students/{student_id}/archive", json={"actor": {"email": "x"}}, headers=_HDR)
    assert _sql("SELECT archived_at, archived_by_email FROM academy_users WHERE id = %s", (student_id,)) == (
        first, "m@edgt.kz")


# ---------------------------------------------------------------- B7 phones


def test_phone_path_accepts_plus_and_8_formats(client):
    _student(_group(), phone="77010000711", name="EDGT p")
    for path in ("%2B77010000711", "87010000711", "7010000711"):
        r = client.patch(f"/api/football/clients/{path}", json={"parent_name": "P", "actor": _ACTOR}, headers=_HDR)
        assert r.status_code == 200, (path, r.get_json())


def test_phone_change_to_same_number_other_spelling_is_noop(client):
    sid = _student(_group(), phone="77010000721", name="EDGT same")
    r = client.patch("/api/football/clients/77010000721", json={"new_phone": "8 701 000 07 21", "actor": _ACTOR},
                     headers=_HDR)
    assert r.status_code == 200 and r.get_json()["data"]["phone"] == "77010000721"
    assert _sql("SELECT parent_phone FROM academy_users WHERE id = %s", (sid,)) == ("77010000721",)


def test_phone_change_with_duplicate_customer_spellings_does_not_500(client):
    """customers.phone is UNIQUE; two legacy spellings of the old number must not crash the move."""
    _student(_group(), phone="77010000731", name="EDGT dup")
    _sql("INSERT INTO customers (name, phone) VALUES ('EDGT a', '77010000731'), ('EDGT b', '87010000731')")
    r = client.patch("/api/football/clients/77010000731", json={"new_phone": "77010000732", "actor": _ACTOR},
                     headers=_HDR)
    assert r.status_code in (200, 409), r.status_code
