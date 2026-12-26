# ruff: noqa: F811  (pytest fixtures imported from the edge module)
"""Independent tester, round 5: re-check of the b09ec3d fixes plus overflow / out-of-range inputs.

Reuses the EDGT fixtures/helpers of test_academy_subscriptions_edge (rows tagged EDGT, wiped in teardown).
"""

import threading

from integrations.repo import academy_subscription_repo as repo
from integrations.repo.postgres import _conn
from tests.test_academy_subscriptions_edge import (  # noqa: F401  (fixtures)
    _HDR,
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


# ---------------------------------------------------------------- b09ec3d re-checks


def test_single_day_subscription_allows_next_day_renewal_only(client, today):
    group_id = _group()
    student_id = _student(group_id)
    r = _create(client, student_id, group_id, start_date="2027-01-10", end_date="2027-01-10")
    assert r.status_code == 201, r.get_json()
    # Next day is back-to-back, not an overlap.
    r = _create(client, student_id, group_id, start_date="2027-01-11")
    assert r.status_code == 201, r.get_json()
    # A long one ending exactly on the single day's start is back-to-back too.
    other = _student(group_id, phone="77010000702", name="EDGT other")
    assert _create(client, other, group_id, start_date="2027-02-10", end_date="2027-02-10").status_code == 201
    r = _create(client, other, group_id, start_date="2027-01-10", end_date="2027-02-10")
    assert r.status_code == 201, r.get_json()
    # But a single day inside an existing range overlaps.
    r = _create(client, other, group_id, start_date="2027-01-20", end_date="2027-01-20")
    assert r.status_code == 409 and r.get_json()["code"] == "SUBSCRIPTION_OVERLAP"


def test_cancelled_confirmed_with_pending_renewal_is_not_subscribed(client, today):
    group_id = _group()
    student_id = _student(group_id)
    _sql("UPDATE academy_users SET subscribed = TRUE WHERE id = %s", (student_id,))
    first = _active(client, student_id, group_id)
    assert _subscribed(student_id) is True
    r = client.post(f"/api/football/subscriptions/{first['id']}/cancel", json={"reason": "ошибка"}, headers=_HDR)
    assert r.status_code == 200
    assert _create(client, student_id, group_id, start_date="2027-01-12").status_code == 201
    # Managed now (a payment was confirmed once): a pending renewal alone does not subscribe.
    assert _subscribed(student_id) is False


def test_daily_recompute_expires_managed_but_not_legacy(client, today):
    group_id = _group()
    managed = _student(group_id)
    legacy = _student(group_id, phone="77010000703", name="EDGT legacy")
    _sql("UPDATE academy_users SET subscribed = TRUE WHERE id = ANY(%s)", ([managed, legacy],))
    _active(client, managed, group_id)  # 2027-01-10 .. 2027-02-10
    today(repo.date(2027, 2, 10))
    repo.recompute_subscribed()
    assert _subscribed(managed) is True  # end_date >= today
    today(repo.date(2027, 2, 11))
    repo.recompute_subscribed()
    assert _subscribed(managed) is False and _subscribed(legacy) is True


# ---------------------------------------------------------------- out-of-range inputs must be 422, not 500


def test_start_date_near_year_9999_is_422_not_500(client, today):
    group_id = _group()
    r = client.post("/api/football/subscriptions/quote",
                    json={"type_id": _fs_month(), "start_date": "9999-12-15"}, headers=_HDR)
    assert r.status_code == 422, r.status_code
    r = _create(client, _student(group_id), group_id, start_date="9999-12-15")
    assert r.status_code == 422, r.status_code


def test_extend_past_year_2100_is_422_not_500(client, today):
    group_id = _group()
    sub = _active(client, _student(group_id), group_id, start_date="2100-11-01", end_date="2100-12-31")
    r = client.post(f"/api/football/subscriptions/{sub['id']}/extend", json={"days": 2, "reason": "x"}, headers=_HDR)
    assert r.status_code == 422 and r.get_json()["field"] == "days", r.get_json()


def test_admin_custom_discount_beyond_int4_is_422_not_500(client, today):
    group_id = _group()
    r = _create(client, _student(group_id), group_id, custom_discount_amount=2**31, custom_discount_reason="x",
                actor_is_admin=True)
    assert r.status_code == 422 and r.get_json()["field"] == "custom_discount_amount", r.get_json()


def test_catalog_price_beyond_int4_is_422_not_500(client):
    r = client.post("/api/football/subscription-types",
                    json={"name": "EDGT huge", "duration_months": 1, "price": 2**31}, headers=_HDR)
    assert r.status_code == 422, r.status_code


# ---------------------------------------------------------------- review nits


def test_out_of_range_bounds_are_422_with_field(client, today):
    group_id = _group()
    r = client.post("/api/football/subscriptions/quote",
                    json={"type_id": _fs_month(), "start_date": "1899-12-31"}, headers=_HDR)
    assert r.status_code == 422 and r.get_json()["field"] == "start_date"
    # A custom discount may not exceed the base price (1 месяц football = 28000 in the seed).
    r = _create(client, _student(group_id), group_id, custom_discount_amount=10**6, custom_discount_reason="x",
                actor_is_admin=True)
    assert r.status_code == 422 and r.get_json()["field"] == "custom_discount_amount"
    for body, field in (
        ({"name": "EDGT d", "duration_months": 37, "price": 1}, "duration_months"),
        ({"name": "EDGT p", "duration_months": 1, "price": 10_000_001}, "price"),
        ({"name": "EDGT s", "duration_months": 1, "price": 1, "sort_order": 2**31}, "sort_order"),
    ):
        r = client.post("/api/football/subscription-types", json=body, headers=_HDR)
        assert r.status_code == 422 and r.get_json()["field"] == field, (field, r.get_json())
    r = client.post("/api/football/discount-types", json={"name": "EDGT a", "amount": 10_000_001}, headers=_HDR)
    assert r.status_code == 422 and r.get_json()["field"] == "amount"


def test_extend_waits_for_the_student_lock(client, today):
    """extend/unfreeze take the same student row lock as create_subscription before the overlap check."""
    group_id = _group()
    student_id = _student(group_id)
    sub = _active(client, student_id, group_id)
    done = threading.Event()
    worker = threading.Thread(target=lambda: (repo.extend(sub["id"], 2, "x", None), done.set()))
    with _conn() as holder, holder.cursor() as cur:  # commit on exit releases the lock
        cur.execute("SELECT 1 FROM academy_users WHERE id = %s FOR UPDATE", (student_id,))
        worker.start()
        assert not done.wait(0.7), "extend did not wait for the student lock"
    worker.join(10)
    assert done.is_set()
    assert str(repo.get_subscription(sub["id"])["end_date"]) == "2027-02-12"


def test_ungrouped_student_joins_sport_only_through_its_group(client, today):
    football, boxing = _group(), _group("boxing")
    ungrouped = _student(None, name="EDGT ungrouped")
    # A boxing group does not make an ungrouped student subscribable from football.
    r = _create(client, ungrouped, boxing)
    assert r.status_code == 422 and r.get_json()["field"] == "student_id", r.get_json()
    assert _sql("SELECT assigned_group_id FROM academy_users WHERE id = %s", (ungrouped,))[0] is None
    # A football group reassigns them (spec §5.1 p.7).
    r = _create(client, ungrouped, football)
    assert r.status_code == 201, r.get_json()
    assert _sql("SELECT assigned_group_id FROM academy_users WHERE id = %s", (ungrouped,))[0] == football


def test_student_of_other_sport_is_not_found(client, today):
    boxer = _student(_group("boxing"), name="EDGT boxer")
    r = _create(client, boxer, _group())
    assert r.status_code == 404
