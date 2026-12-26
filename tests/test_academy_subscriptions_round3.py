# ruff: noqa: F811  (pytest fixtures imported from the edge module)
"""Independent tester, round 3: more trust-boundary and date edge cases.

Reuses the EDGT fixtures/helpers of test_academy_subscriptions_edge (rows tagged EDGT, wiped in teardown).
"""

import base64

from integrations.repo import academy_subscription_repo as repo
from tests.test_academy_subscriptions_edge import (  # noqa: F401  (fixtures)
    _ACTOR,
    _HDR,
    _JPEG,
    _active,
    _clean,
    _create,
    _fs_month,
    _group,
    _sql,
    _student,
    client,
    today,
)


def _subscribed(student_id: int) -> bool:
    return _sql("SELECT subscribed FROM academy_users WHERE id = %s", (student_id,))[0]


# ---------------------------------------------------------------- dates


def test_create_month_end_via_api_and_three_months_into_leap_feb(client, today):
    group_id = _group()
    r = _create(client, _student(group_id), group_id, start_date="2027-01-31")
    assert r.status_code == 201 and r.get_json()["data"]["subscription"]["end_date"] == "2027-02-28"
    three = _sql("SELECT id FROM academy_subscription_types WHERE sport='football' AND name='3 месяца'")[0]
    r = client.post("/api/football/subscriptions/quote",
                    json={"type_id": three, "start_date": "2027-11-30", "actor_is_admin": True}, headers=_HDR)
    assert r.get_json()["data"] == {"base_price": 75000, "discount_amount": 0, "final_price": 75000,
                                    "start_date": "2027-11-30", "end_date": "2028-02-29", "is_renewal": False}
    assert repo.add_months(repo.date(2027, 12, 31), 2) == repo.date(2028, 2, 29)
    assert repo.add_months(repo.date(2027, 3, 31), 1) == repo.date(2027, 4, 30)


def test_bad_dates_rejected(client, today):
    group_id = _group()
    student_id = _student(group_id)
    for bad in ("2027-02-30", "10.01.2027", 20270110):
        r = _create(client, student_id, group_id, start_date=bad)
        assert r.status_code == 422 and r.get_json()["field"] == "start_date", bad
    # The admin override needs a reason.
    r = _create(client, student_id, group_id, start_date="2027-01-01", start_date_reason="  ")
    assert r.status_code == 422 and r.get_json()["field"] == "start_date_reason"


def test_extend_rejects_out_of_range_and_string_days(client, today):
    group_id = _group()
    sub = _active(client, _student(group_id), group_id)
    url = f"/api/football/subscriptions/{sub['id']}/extend"
    for bad in (0, 91, "2", None):
        r = client.post(url, json={"days": bad, "reason": "ok"}, headers=_HDR)
        assert r.status_code == 422 and r.get_json()["field"] == "days", bad
    r = client.post(url, json={"days": 2, "reason": "   "}, headers=_HDR)
    assert r.status_code == 422 and r.get_json()["field"] == "reason"
    r = client.post(url, json={"days": 2, "reason": "x" * 501}, headers=_HDR)
    assert r.status_code == 422
    assert _sql("SELECT end_date FROM academy_subscriptions WHERE id = %s", (sub["id"],))[0] == repo.date(2027, 2, 10)


def test_state_machine_rejects_wrong_transitions(client, today):
    group_id = _group()
    r = _create(client, _student(group_id), group_id)
    pending = r.get_json()["data"]["subscription"]["id"]
    base = f"/api/football/subscriptions/{pending}"
    for action in ("extend", "freeze"):
        r = client.post(f"{base}/{action}", json={"days": 2, "reason": "x", "from_date": "2027-01-12",
                                                  "to_date": "2027-01-13"}, headers=_HDR)
        assert r.status_code == 409 and r.get_json()["code"] == "INVALID_STATE", action
    assert client.post(f"{base}/confirm-payment", json={}, headers=_HDR).status_code == 200
    r = client.post(f"{base}/confirm-payment", json={}, headers=_HDR)
    assert r.status_code == 409 and r.get_json()["code"] == "ALREADY_CONFIRMED"
    assert "message" in r.get_json()
    assert client.post(f"{base}/unfreeze", json={"reason": "x"}, headers=_HDR).status_code == 404
    assert client.post(f"{base}/bogus", json={"reason": "x"}, headers=_HDR).status_code == 404
    # wrong sport path for the same id
    assert client.post(f"/api/boxing/subscriptions/{pending}/cancel", json={"reason": "x"},
                       headers=_HDR).status_code == 404


def test_overlap_counts_pending_but_not_cancelled(client, today):
    group_id = _group()
    student_id = _student(group_id)
    first = _create(client, student_id, group_id).get_json()["data"]["subscription"]["id"]  # pending
    r = _create(client, student_id, group_id, start_date="2027-02-01")
    assert r.status_code == 409 and r.get_json()["code"] == "SUBSCRIPTION_OVERLAP"
    client.post(f"/api/football/subscriptions/{first}/cancel", json={"reason": "ошибка"}, headers=_HDR)
    assert _create(client, student_id, group_id, start_date="2027-02-01").status_code == 201


def test_zero_length_subscription_still_blocks_same_dates(client, today):
    group_id = _group()
    student_id = _student(group_id)
    first = _active(client, student_id, group_id)
    _sql("UPDATE academy_subscriptions SET end_date = start_date WHERE id = %s", (first["id"],))  # legacy data
    # A second subscription over the same day (or covering it) must be a 409.
    assert _create(client, student_id, group_id).status_code == 409


# ---------------------------------------------------------------- recompute / subscribed


def test_cancel_after_confirm_clears_subscribed(client, today):
    group_id = _group()
    student_id = _student(group_id)
    _sql("UPDATE academy_users SET subscribed = FALSE WHERE id = %s", (student_id,))
    sub = _active(client, student_id, group_id)
    assert _subscribed(student_id) is True
    client.post(f"/api/football/subscriptions/{sub['id']}/cancel", json={"reason": "возврат"}, headers=_HDR)
    repo.recompute_subscribed()
    assert _subscribed(student_id) is False


def test_frozen_subscription_keeps_subscribed_until_end(client, today):
    group_id = _group()
    student_id = _student(group_id)
    sub = _active(client, student_id, group_id)
    client.post(f"/api/football/subscriptions/{sub['id']}/freeze", json={"reason": "болеет"}, headers=_HDR)
    today(repo.date(2027, 2, 10))
    repo.recompute_subscribed()
    assert _subscribed(student_id) is True
    today(repo.date(2027, 2, 11))
    repo.recompute_subscribed()
    assert _subscribed(student_id) is False  # frozen with end_date < today: not covered (spec §4.4)


def test_expiring_boundary_three_days(client, today):
    group_id = _group()
    student_id = _student(group_id)
    _active(client, student_id, group_id)  # ends 2027-02-10
    states = {}
    for day in (6, 7, 10, 11):
        today(repo.date(2027, 2, day))
        states[day] = repo.current_subscription(student_id)["display_state"]
    assert states == {6: "active", 7: "expiring", 10: "expiring", 11: "expired"}


# ---------------------------------------------------------------- prices from the client


def test_catalog_scoping_on_create(client, today):
    group_id = _group()
    student_id = _student(group_id)
    box_type = _sql("SELECT id FROM academy_subscription_types WHERE sport='boxing' LIMIT 1")[0]
    r = _create(client, student_id, group_id, type_id=box_type)
    assert r.status_code == 422 and r.get_json()["field"] == "type_id"
    box_discount = client.post("/api/boxing/discount-types", json={"name": "EDGT box", "amount": 100},
                               headers=_HDR).get_json()["data"]["id"]
    try:
        r = _create(client, student_id, group_id, discount_type_id=box_discount)
        assert r.status_code == 422 and r.get_json()["field"] == "discount_type_id"
    finally:
        _sql("DELETE FROM academy_discount_types WHERE id = %s", (box_discount,))
    box_group = _group("boxing")
    r = _create(client, student_id, box_group)
    assert r.status_code == 422 and r.get_json()["field"] == "group_id"
    assert _sql("SELECT count(*) FROM academy_subscriptions WHERE user_id = %s", (student_id,))[0] == 0


def test_price_fields_and_status_in_body_ignored(client, today):
    group_id = _group()
    r = _create(client, _student(group_id), group_id, final_price=1, base_price=1, discount_amount=27999,
                status="active", payment_confirmed_at="2027-01-01T00:00:00Z", created_by_email="spoof@x",
                duration_months=12)
    sub = r.get_json()["data"]["subscription"]
    assert (sub["base_price"], sub["discount_amount"], sub["final_price"]) == (28000, 0, 28000)
    assert sub["status"] == "pending_payment" and sub["payment_confirmed_at"] is None
    assert sub["created_by_email"] == _ACTOR["email"] and sub["end_date"] == "2027-02-10"


def test_custom_discount_without_reason_points_at_reason_field(client, today):
    group_id = _group()
    r = _create(client, _student(group_id), group_id, custom_discount_amount=1000, actor_is_admin=True)
    assert r.status_code == 422
    assert r.get_json()["field"] == "custom_discount_reason"


# ---------------------------------------------------------------- comments / attachments


def test_attachment_cyrillic_name_downloads(client):
    student_id = _student(_group())
    r = client.post(f"/api/football/students/{student_id}/comments", headers=_HDR,
                    json={"text": "справка", "actor": _ACTOR,
                          "attachment": {"name": "справка \"врач\".jpg", "mime": "image/png",
                                         "base64": base64.b64encode(_JPEG).decode()}})
    assert r.status_code == 201
    assert r.get_json()["data"]["attachment"]["mime"] == "image/jpeg"  # sniffed, not the declared png
    got = client.get(f"/api/football/comments/{r.get_json()['data']['id']}/attachment", headers=_HDR)
    assert got.status_code == 200 and got.mimetype == "image/jpeg" and got.data == _JPEG
    # The other sport cannot read it.
    assert client.get(f"/api/boxing/comments/{r.get_json()['data']['id']}/attachment",
                      headers=_HDR).status_code == 404


def test_comment_text_bounds_and_attachment_spoofs(client):
    student_id = _student(_group())
    url = f"/api/football/students/{student_id}/comments"
    assert client.post(url, json={"text": "x" * 2000, "actor": _ACTOR}, headers=_HDR).status_code == 201
    for bad in ({"text": "x" * 2001}, {"text": ""}, {"text": None}, {"text": 5}):
        r = client.post(url, json={**bad, "actor": _ACTOR}, headers=_HDR)
        assert r.status_code == 422 and r.get_json()["field"] == "text", bad
    html = base64.b64encode(b"<html><script>alert(1)</script>").decode()
    exe = base64.b64encode(b"MZ\x90\x00" + b"\x00" * 64).decode()
    for att in ({"name": "a.jpg", "mime": "image/jpeg", "base64": html},
                {"name": "a.pdf", "mime": "application/pdf", "base64": exe},
                {"name": "a.svg", "mime": "image/svg+xml", "base64": html},
                {"name": "a.jpg", "mime": "image/jpeg", "base64": "not base64!!"},
                "string-not-object"):
        r = client.post(url, json={"text": "t", "actor": _ACTOR, "attachment": att}, headers=_HDR)
        assert r.status_code == 422 and r.get_json()["field"] == "attachment", att
    assert client.get("/api/football/comments/999999999/attachment", headers=_HDR).status_code == 404


# ---------------------------------------------------------------- archive / delete / clients


def test_comments_and_archive_of_other_sport_student_404(client):
    student_id = _student(_group("boxing"))
    for method, path in (("get", "comments"), ("post", "comments"), ("post", "archive"), ("post", "restore"),
                         ("get", "subscriptions")):
        r = getattr(client, method)(f"/api/football/students/{student_id}/{path}", json={"text": "x"},
                                    headers=_HDR)
        assert r.status_code == 404, path
    r = client.delete(f"/api/football/students/{student_id}", json={"actor_is_admin": True}, headers=_HDR)
    assert r.status_code == 404
    assert _sql("SELECT count(*) FROM academy_users WHERE id = %s", (student_id,))[0] == 1


def test_manager_delete_blocked_after_cancelled_confirmed_subscription(client, today):
    """A confirmed payment counts even if the subscription was later cancelled."""
    group_id = _group()
    student_id = _student(group_id)
    sub = _active(client, student_id, group_id)
    client.post(f"/api/football/subscriptions/{sub['id']}/cancel", json={"reason": "возврат"}, headers=_HDR)
    r = client.delete(f"/api/football/students/{student_id}", json={}, headers=_HDR)
    assert r.status_code == 409 and r.get_json()["code"] == "STUDENT_HAS_PAYMENTS"
    r = client.delete(f"/api/football/students/{student_id}", json={"actor_is_admin": "true"}, headers=_HDR)
    assert r.status_code == 409  # only literal true is admin
    assert client.delete(f"/api/football/students/{student_id}", json={"actor_is_admin": True},
                         headers=_HDR).status_code == 204


def test_archived_students_hidden_and_listed_with_archived_flag(client, today):
    group_id = _group()
    keep, gone = _student(group_id, name="EDGT keep"), _student(group_id, phone="77010000702", name="EDGT gone")
    client.post(f"/api/football/students/{gone}/archive", json={"actor": _ACTOR}, headers=_HDR)
    client.post(f"/api/football/students/{gone}/archive", json={"actor": {"email": "other@x"}}, headers=_HDR)
    assert _sql("SELECT archived_by_email FROM academy_users WHERE id = %s", (gone,))[0] == _ACTOR["email"]
    ids = lambda q: {s["id"] for s in client.get(f"/api/football/students{q}", headers=_HDR)  # noqa: E731
                     .get_json()["data"]["students"]}
    assert keep in ids("") and gone not in ids("")
    assert ids("?archived=true") & {keep, gone} == {gone}
    assert keep in ids("?archived=garbage")


def test_phone_change_rejects_garbage_and_unknown_client(client):
    group_id = _group()
    _student(group_id, phone="77010000703")
    url = "/api/football/clients/77010000703"
    for bad in ("123", "", 77010000704, "abc"):
        r = client.patch(url, json={"new_phone": bad, "actor": _ACTOR}, headers=_HDR)
        assert r.status_code == 422 and r.get_json()["field"] == "new_phone", bad
    assert client.patch("/api/football/clients/77010000799", json={"parent_name": "x", "actor": _ACTOR},
                        headers=_HDR).status_code == 404
    # A football client cannot be edited through the boxing path.
    assert client.patch("/api/boxing/clients/77010000703", json={"parent_name": "x", "actor": _ACTOR},
                        headers=_HDR).status_code == 404
    assert client.patch(url, json={"actor": _ACTOR}, headers=_HDR).status_code == 422


def test_confirm_payment_on_cancelled_is_invalid_state_not_already_confirmed(client, today):
    """A cancelled subscription was never paid: a stale "confirm" must not read as "already confirmed"."""
    group_id = _group()
    r = _create(client, _student(group_id), group_id)
    sub_id = r.get_json()["data"]["subscription"]["id"]
    assert client.post(f"/api/football/subscriptions/{sub_id}/cancel", json={"reason": "x"}, headers=_HDR).status_code == 200
    r = client.post(f"/api/football/subscriptions/{sub_id}/confirm-payment", json={}, headers=_HDR)
    assert r.status_code == 409 and r.get_json()["code"] == "INVALID_STATE"
