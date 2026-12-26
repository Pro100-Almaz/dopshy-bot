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
    listed = client.get(f"/api/football/students/{student_id}/comments", headers=_HDR).get_json()["data"]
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
