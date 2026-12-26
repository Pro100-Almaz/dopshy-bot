# ruff: noqa: F811  (pytest fixtures imported from the edge module)
"""Independent tester, round 5: re-check of the b09ec3d fixes plus overflow / out-of-range inputs.
Strict xfail = open product defect (remove the marker once fixed).

Reuses the EDGT fixtures/helpers of test_academy_subscriptions_edge (rows tagged EDGT, wiped in teardown).
"""

import pytest

from integrations.repo import academy_subscription_repo as repo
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


@pytest.mark.xfail(strict=True, reason="DEFECT: add_months raises ValueError (year 10000) -> 500")
def test_start_date_near_year_9999_is_422_not_500(client, today):
    group_id = _group()
    r = client.post("/api/football/subscriptions/quote",
                    json={"type_id": _fs_month(), "start_date": "9999-12-15"}, headers=_HDR)
    assert r.status_code == 422, r.status_code
    r = _create(client, _student(group_id), group_id, start_date="9999-12-15")
    assert r.status_code == 422, r.status_code


@pytest.mark.xfail(strict=True, reason="DEFECT: _shift_end date + timedelta OverflowError -> 500")
def test_extend_past_year_9999_is_422_not_500(client, today):
    group_id = _group()
    sub = _active(client, _student(group_id), group_id, start_date="9999-11-01", end_date="9999-12-31")
    r = client.post(f"/api/football/subscriptions/{sub['id']}/extend", json={"days": 2, "reason": "x"}, headers=_HDR)
    assert r.status_code == 422, r.status_code


@pytest.mark.xfail(strict=True, reason="DEFECT: no upper bound, int4 NumericValueOutOfRange -> 500")
def test_admin_custom_discount_beyond_int4_is_422_not_500(client, today):
    group_id = _group()
    r = _create(client, _student(group_id), group_id, custom_discount_amount=2**31, custom_discount_reason="x",
                actor_is_admin=True)
    assert r.status_code == 422, r.status_code


@pytest.mark.xfail(strict=True, reason="DEFECT: catalog ints unbounded, int4 overflow -> 500")
def test_catalog_price_beyond_int4_is_422_not_500(client):
    r = client.post("/api/football/subscription-types",
                    json={"name": "EDGT huge", "duration_months": 1, "price": 2**31}, headers=_HDR)
    assert r.status_code == 422, r.status_code
