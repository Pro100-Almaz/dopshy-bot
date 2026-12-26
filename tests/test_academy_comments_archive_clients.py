"""Academy student comments + attachments, archive/delete, client edits (DB-backed).

Rows are tagged with the `CACT` prefix and removed in teardown, because
conftest's TRUNCATE does not cover the academy tables.
"""

import base64
import os
import uuid

import pytest
from flask import Flask

import config
from blueprints.academy_api import academy_api
from blueprints.academy_subscription_api import academy_subscription_api
from integrations.repo.postgres import _conn

_KEY = "test-key"
_HDR = {"X-API-Key": _KEY}
_ACTOR = {"email": "m@cact.kz", "name": "manager"}
_JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
_PDF = b"%PDF-1.4\n" + b"x" * 32


def _wipe():
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM academy_groups WHERE group_name LIKE 'CACT%%'")
            groups = [r[0] for r in cur.fetchall()]
            cur.execute("DELETE FROM academy_trials WHERE group_id = ANY(%s) OR child_name LIKE 'CACT%%'", (groups,))
            cur.execute("DELETE FROM academy_users WHERE assigned_group_id = ANY(%s) OR child_name LIKE 'CACT%%'",
                        (groups,))
            cur.execute("DELETE FROM academy_groups WHERE id = ANY(%s)", (groups,))
            cur.execute("DELETE FROM academy_payments WHERE child_name LIKE 'CACT%%'")
            cur.execute("DELETE FROM academy_client_changes WHERE actor_email LIKE '%%@cact.kz'")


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


def _sql(query: str, params=()):
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute(query, params)
            return cur.fetchone() if cur.description else None


def _group(sport: str = "football") -> int:
    return _sql("INSERT INTO academy_groups (group_name, group_type) VALUES (%s, %s) RETURNING id",
                (f"CACT {uuid.uuid4().hex[:8]}", sport))[0]


def _student(group_id: int, phone: str = "77010000001", name: str = "CACT kid") -> int:
    return _sql(
        "INSERT INTO academy_users (child_name, parent_phone, assigned_group_id) VALUES (%s, %s, %s) RETURNING id",
        (name, phone, group_id),
    )[0]


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def _comment(client, student_id, sport="football", **body):
    return client.post(f"/api/{sport}/students/{student_id}/comments", json={"actor": _ACTOR, **body}, headers=_HDR)


# ---------------------------------------------------------------- B5 comments


def test_comment_has_author_and_time(client):
    student_id = _student(_group())
    r = _comment(client, student_id, text="  болел неделю  ")
    assert r.status_code == 201, r.get_json()
    created = r.get_json()["data"]
    assert created["text"] == "болел неделю" and created["author_name"] == "manager"
    assert created["author_email"] == "m@cact.kz" and created["created_at"] and created["attachment"] is None

    _comment(client, student_id, text="second")
    listed = client.get(f"/api/football/students/{student_id}/comments", headers=_HDR).get_json()["data"]["comments"]
    assert [c["text"] for c in listed] == ["second", "болел неделю"]  # newest first

    assert _comment(client, student_id, text="   ").status_code == 422
    assert _comment(client, student_id, text="x" * 2001).status_code == 422
    assert _comment(client, student_id, sport="boxing", text="other sport").status_code == 404
    assert client.get(f"/api/boxing/students/{student_id}/comments", headers=_HDR).status_code == 404


def test_comment_with_jpeg_attachment_roundtrip(client):
    student_id = _student(_group())
    r = _comment(client, student_id, text="справка",
                 attachment={"name": "справка.jpg", "mime": "image/jpeg", "base64": _b64(_JPEG)})
    assert r.status_code == 201, r.get_json()
    comment = r.get_json()["data"]
    assert comment["attachment"] == {"name": "справка.jpg", "mime": "image/jpeg"}
    assert "attachment_path" not in comment

    stored = _sql("SELECT attachment_path FROM academy_student_comments WHERE id = %s", (comment["id"],))[0]
    assert os.path.exists(os.path.join(os.environ["ACADEMY_ATTACHMENTS_DIR"], stored))

    r = client.get(f"/api/football/comments/{comment['id']}/attachment", headers=_HDR)
    assert r.status_code == 200
    assert r.data == _JPEG and r.headers["Content-Type"] == "image/jpeg"
    assert "inline" in r.headers["Content-Disposition"]
    # Not reachable through the other sport, and a comment without a file has no attachment.
    assert client.get(f"/api/boxing/comments/{comment['id']}/attachment", headers=_HDR).status_code == 404
    plain = _comment(client, student_id, text="no file").get_json()["data"]
    assert client.get(f"/api/football/comments/{plain['id']}/attachment", headers=_HDR).status_code == 404

    # A PDF declared with a wrong mime is stored with the sniffed one.
    r = _comment(client, student_id, text="pdf", attachment={"name": "a.pdf", "mime": "image/png",
                                                              "base64": _b64(_PDF)})
    assert r.get_json()["data"]["attachment"]["mime"] == "application/pdf"


def test_attachment_rejects_bad_mime_and_over_5mb(client):
    student_id = _student(_group())
    gif = b"GIF89a" + b"\x00" * 16
    for attachment in (
        {"name": "a.gif", "mime": "image/gif", "base64": _b64(gif)},
        {"name": "a.jpg", "mime": "image/jpeg", "base64": _b64(gif)},  # declared jpeg, bytes are not
        {"name": "a.jpg", "mime": "image/jpeg", "base64": "not base64!!"},
        {"name": "big.jpg", "mime": "image/jpeg", "base64": _b64(_JPEG + b"\x00" * (5 * 1024 * 1024))},
        "just a string",
    ):
        r = _comment(client, student_id, text="bad", attachment=attachment)
        assert r.status_code == 422, attachment if isinstance(attachment, str) else attachment["name"]
    assert _sql("SELECT COUNT(*) FROM academy_student_comments WHERE user_id = %s", (student_id,)) == (0,)
    att_dir = os.environ["ACADEMY_ATTACHMENTS_DIR"]
    assert not os.path.isdir(att_dir) or not os.listdir(att_dir)


def test_no_comment_update_or_delete_routes(client):
    student_id = _student(_group())
    comment_id = _comment(client, student_id, text="permanent").get_json()["data"]["id"]
    base = f"/api/football/students/{student_id}/comments"
    for method in ("patch", "delete", "put"):
        assert getattr(client, method)(base, json={"text": "x"}, headers=_HDR).status_code in (404, 405)
        assert getattr(client, method)(f"{base}/{comment_id}", json={"text": "x"},
                                       headers=_HDR).status_code in (404, 405)
        assert getattr(client, method)(f"/api/football/comments/{comment_id}", json={"text": "x"},
                                       headers=_HDR).status_code in (404, 405)
    assert _sql("SELECT text FROM academy_student_comments WHERE id = %s", (comment_id,)) == ("permanent",)


# ---------------------------------------------------------------- B6 archive / restore / delete


def _subscription(student_id: int, confirmed: bool) -> int:
    return _sql(
        """
        INSERT INTO academy_subscriptions (sport, user_id, type_name, duration_months, start_date, end_date,
                                           base_price, final_price, payment_method, status, payment_confirmed_at)
        VALUES ('football', %s, 'CACT type', 1, '2027-01-10', '2027-02-10', 1000, 1000, 'cash', %s,
                CASE WHEN %s THEN NOW() END)
        RETURNING id
        """,
        (student_id, "active" if confirmed else "pending_payment", confirmed),
    )[0]


def _listed(client, archived: bool = False) -> set[int]:
    url = "/api/football/students" + ("?archived=true" if archived else "")
    return {s["id"] for s in client.get(url, headers=_HDR).get_json()["data"]["students"]}


def _delete(client, student_id, admin: bool = False):
    body = {"actor": _ACTOR, **({"actor_is_admin": True} if admin else {})}
    return client.delete(f"/api/football/students/{student_id}", json=body, headers=_HDR)


def test_archive_hides_from_list_and_restore_keeps_history(client):
    student_id = _student(_group())
    _comment(client, student_id, text="history")
    _subscription(student_id, confirmed=True)

    r = client.post(f"/api/football/students/{student_id}/archive", json={"actor": _ACTOR}, headers=_HDR)
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["data"]["archived_at"]
    assert _sql("SELECT archived_by_email FROM academy_users WHERE id = %s", (student_id,)) == ("m@cact.kz",)
    assert student_id not in _listed(client) and student_id in _listed(client, archived=True)

    r = client.post(f"/api/football/students/{student_id}/restore", json={"actor": _ACTOR}, headers=_HDR)
    assert r.status_code == 200 and r.get_json()["data"]["archived_at"] is None
    assert student_id in _listed(client) and student_id not in _listed(client, archived=True)
    assert _sql("SELECT COUNT(*) FROM academy_student_comments WHERE user_id = %s", (student_id,)) == (1,)
    assert _sql("SELECT COUNT(*) FROM academy_subscriptions WHERE user_id = %s", (student_id,)) == (1,)

    assert client.post(f"/api/boxing/students/{student_id}/archive", json={}, headers=_HDR).status_code == 404


def test_archived_list_only_archived(client):
    group_id = _group()
    kept = _student(group_id)
    gone = _student(group_id, phone="77010000002", name="CACT gone")
    client.post(f"/api/football/students/{gone}/archive", json={"actor": _ACTOR}, headers=_HDR)
    assert {kept, gone} & _listed(client, archived=True) == {gone}
    assert {kept, gone} & _listed(client) == {kept}


def test_manager_delete_blocked_by_confirmed_payment_subscription(client):
    group_id = _group()
    paid = _student(group_id)
    _subscription(paid, confirmed=True)
    r = _delete(client, paid)
    assert r.status_code == 409 and r.get_json()["code"] == "STUDENT_HAS_PAYMENTS"
    assert _sql("SELECT COUNT(*) FROM academy_users WHERE id = %s", (paid,)) == (1,)

    # An unpaid (pending) subscription does not block a manager.
    unpaid = _student(group_id, phone="77010000003", name="CACT unpaid")
    _subscription(unpaid, confirmed=False)
    assert _delete(client, unpaid).status_code == 204
    assert _sql("SELECT COUNT(*) FROM academy_users WHERE id = %s", (unpaid,)) == (0,)

    # The admin may always delete.
    assert _delete(client, paid, admin=True).status_code == 204


def test_manager_delete_blocked_by_confirmed_academy_payment_match(client):
    student_id = _student(_group(), phone="77010000004", name="CACT Payer")

    def payment(phone, name, group_type, confirmed):
        _sql("INSERT INTO academy_payments (group_type, child_name, parent_phone, confirmed) VALUES (%s, %s, %s, %s)",
             (group_type, name, phone, confirmed))

    # None of these match: unconfirmed, other sport, other child, other phone.
    payment("+77010000004", "CACT Payer", "football", False)
    payment("+77010000004", "CACT Payer", "boxing", True)
    payment("+77010000004", "CACT Someone", "football", True)
    payment("+77019999999", "CACT Payer", "football", True)
    blocked_by = "87010000004"  # same number in the local 8-format, name in another case
    payment(blocked_by, "cact payer", "football", True)

    r = _delete(client, student_id)
    assert r.status_code == 409 and r.get_json()["code"] == "STUDENT_HAS_PAYMENTS"
    _sql("DELETE FROM academy_payments WHERE parent_phone = %s", (blocked_by,))
    assert _delete(client, student_id).status_code == 204


def test_admin_delete_cascades_and_removes_attachment_files(client):
    student_id = _student(_group())
    comment = _comment(client, student_id, text="file", attachment={"name": "a.jpg", "mime": "image/jpeg",
                                                                     "base64": _b64(_JPEG)}).get_json()["data"]
    path = _sql("SELECT attachment_path FROM academy_student_comments WHERE id = %s", (comment["id"],))[0]
    file_path = os.path.join(os.environ["ACADEMY_ATTACHMENTS_DIR"], path)
    sub_id = _subscription(student_id, confirmed=True)
    _sql("INSERT INTO academy_subscription_events (subscription_id, kind) VALUES (%s, 'created')", (sub_id,))
    assert os.path.exists(file_path)

    assert _delete(client, student_id, admin=True).status_code == 204
    assert _sql("SELECT COUNT(*) FROM academy_users WHERE id = %s", (student_id,)) == (0,)
    assert _sql("SELECT COUNT(*) FROM academy_subscriptions WHERE user_id = %s", (student_id,)) == (0,)
    assert _sql("SELECT COUNT(*) FROM academy_subscription_events WHERE subscription_id = %s", (sub_id,)) == (0,)
    assert _sql("SELECT COUNT(*) FROM academy_student_comments WHERE user_id = %s", (student_id,)) == (0,)
    assert not os.path.exists(file_path)
    assert _delete(client, student_id, admin=True).status_code == 404


def test_delete_nulls_trial_user_id(client):
    group_id = _group()
    student_id = _student(group_id)
    trial_id = _sql("INSERT INTO academy_trials (group_id, phone, child_name, user_id) VALUES (%s, %s, %s, %s) "
                    "RETURNING id", (group_id, "77010000001", "CACT kid", student_id))[0]
    assert _delete(client, student_id).status_code == 204
    assert _sql("SELECT user_id FROM academy_trials WHERE id = %s", (trial_id,)) == (None,)


# ---------------------------------------------------------------- B7 academy clients


def _patch_client(client, phone, sport="football", **body):
    return client.patch(f"/api/{sport}/clients/{phone}", json={"actor": _ACTOR, **body}, headers=_HDR)


def test_phone_change_cascades_users_trials_payments_customers(client):
    football, boxing = _group(), _group("boxing")
    kid = _student(football, phone="+77010000021", name="CACT one")
    boxer = _student(boxing, phone="77010000021", name="CACT boxer")
    sub_id = _subscription(kid, confirmed=True)
    trial = _sql("INSERT INTO academy_trials (group_id, phone, child_name) VALUES (%s, '+77010000021', 'CACT one') "
                 "RETURNING id", (football,))[0]
    _sql("INSERT INTO academy_payments (group_type, child_name, parent_phone) VALUES ('football', 'CACT one', "
         "'87010000021')")
    _sql("INSERT INTO customers (name, phone) VALUES ('Parent', '77010000021')")

    r = _patch_client(client, "77010000021", new_phone="8 701 000 00 99")
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["data"]["phone"] == "77010000099"
    for student in (kid, boxer):
        assert _sql("SELECT parent_phone FROM academy_users WHERE id = %s", (student,)) == ("77010000099",)
    assert _sql("SELECT phone FROM academy_trials WHERE id = %s", (trial,)) == ("77010000099",)
    assert _sql("SELECT parent_phone FROM academy_payments WHERE child_name = 'CACT one'") == ("77010000099",)
    assert _sql("SELECT phone FROM customers WHERE name = 'Parent'") == ("77010000099",)
    assert _sql("SELECT user_id FROM academy_subscriptions WHERE id = %s", (sub_id,)) == (kid,)

    assert _patch_client(client, "77010000555", new_phone="77010000556").status_code == 404


def test_phone_change_detects_taken_in_other_format(client):
    group_id = _group("boxing")  # the other parent lives in another sport
    mine = _student(_group(), phone="77010000031", name="CACT mine")
    _student(group_id, phone="+77011234567", name="CACT theirs")

    r = _patch_client(client, "77010000031", new_phone="87011234567", parent_name="Новое имя")
    assert r.status_code == 409 and r.get_json()["code"] == "PHONE_TAKEN" and r.get_json()["field"] == "new_phone"
    assert _sql("SELECT parent_phone, parent_name FROM academy_users WHERE id = %s", (mine,)) == ("77010000031", None)
    assert _sql("SELECT COUNT(*) FROM academy_client_changes WHERE actor_email = 'm@cact.kz'") == (0,)


def test_phone_change_taken_in_customers_globally(client):
    mine = _student(_group(), phone="77010000041", name="CACT mine")
    _sql("INSERT INTO customers (name, phone) VALUES ('Field client', '77010000042')")
    r = _patch_client(client, "77010000041", new_phone="+7 701 000 00 42")
    assert r.status_code == 409 and r.get_json()["code"] == "PHONE_TAKEN"
    assert _sql("SELECT parent_phone FROM academy_users WHERE id = %s", (mine,)) == ("77010000041",)
    assert _patch_client(client, "77010000041", new_phone="123").status_code == 422


def test_parent_name_change_applies_to_all_children_with_phone(client):
    football = _group()
    first = _student(football, phone="77010000051", name="CACT first")
    second = _student(_group(), phone="+77010000051", name="CACT second")
    boxer = _student(_group("boxing"), phone="77010000051", name="CACT boxer")

    r = _patch_client(client, "87010000051", parent_name="  Айгерим Сериковна ")
    assert r.status_code == 200, r.get_json()
    for student in (first, second):
        assert _sql("SELECT parent_name FROM academy_users WHERE id = %s", (student,)) == ("Айгерим Сериковна",)
    assert _sql("SELECT parent_name FROM academy_users WHERE id = %s", (boxer,)) == (None,)
    assert _patch_client(client, "77010000051").status_code == 422  # nothing to change


def test_client_changes_audited_per_field(client):
    _student(_group(), phone="77010000061", name="CACT audited")
    r = _patch_client(client, "77010000061", parent_name="Мама", new_phone="77010000062")
    assert r.status_code == 200, r.get_json()
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT entity, entity_id, field, old_value, new_value, actor_name FROM academy_client_changes "
                        "WHERE actor_email = 'm@cact.kz' ORDER BY field")
            rows = cur.fetchall()
    assert rows == [
        ("customer", "77010000061", "parent_name", None, "Мама", "manager"),
        ("customer", "77010000061", "phone", "77010000061", "77010000062", "manager"),
    ]


def test_student_patch_birth_date_recomputes_birth_year(client):
    student_id = _student(_group(), name="CACT born")
    r = client.patch(f"/api/football/students/{student_id}",
                     json={"child_birth_date": "2016-05-03", "parent_name": "Папа", "actor": _ACTOR}, headers=_HDR)
    assert r.status_code == 200, r.get_json()
    student = r.get_json()["data"]["student"]
    assert (student["child_birth_date"], student["child_birth_year"], student["parent_name"]) == (
        "2016-05-03", 2016, "Папа")
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT field, old_value, new_value FROM academy_client_changes "
                        "WHERE entity = 'student' AND entity_id = %s ORDER BY field", (str(student_id),))
            assert cur.fetchall() == [("child_birth_date", None, "2016-05-03"), ("child_birth_year", None, "2016"),
                                      ("parent_name", None, "Папа")]

    # The existing fields still work, alone and together with the new ones.
    r = client.patch(f"/api/football/students/{student_id}", json={"name": "CACT renamed", "actor": _ACTOR},
                     headers=_HDR)
    assert r.status_code == 200 and r.get_json()["data"]["student"]["child_name"] == "CACT renamed"
    assert client.patch(f"/api/football/students/{student_id}", json={"child_birth_date": "03.05.2016"},
                        headers=_HDR).status_code == 422
    assert client.patch(f"/api/football/students/{student_id}", json={"actor": _ACTOR},
                        headers=_HDR).status_code == 400
