"""Academy subscriptions, catalogs and group trainers (DB-backed).

Every row this file creates is tagged with the `SUBT` prefix (group names,
trainer names, catalog names) and removed in teardown, because conftest's
TRUNCATE does not cover the academy tables.
"""

import uuid
from datetime import date

import pytest
from flask import Flask

import config
from blueprints.academy_api import academy_api
from blueprints.academy_subscription_api import academy_subscription_api
from integrations.repo import academy_subscription_repo as repo
from integrations.repo.postgres import _conn

_KEY = "test-key"
_HDR = {"X-API-Key": _KEY}
_ACTOR = {"email": "m@x.kz", "name": "manager"}
_ADMIN = {"email": "a@x.kz", "name": "admin"}


def _wipe():
    with _conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM academy_groups WHERE group_name LIKE 'SUBT%%'")
            groups = [r[0] for r in cur.fetchall()]
            cur.execute("DELETE FROM academy_trials WHERE group_id = ANY(%s)", (groups,))
            cur.execute("DELETE FROM academy_users WHERE assigned_group_id = ANY(%s) OR child_name LIKE 'SUBT%%'",
                        (groups,))
            cur.execute("DELETE FROM academy_groups WHERE id = ANY(%s)", (groups,))
            cur.execute("DELETE FROM academy_trainers WHERE full_name LIKE 'SUBT%%'")
            cur.execute("DELETE FROM academy_subscriptions WHERE type_name LIKE 'SUBT%%'")
            cur.execute("DELETE FROM academy_subscription_types WHERE name LIKE 'SUBT%%'")
            cur.execute("DELETE FROM academy_discount_types WHERE name LIKE 'SUBT%%'")


@pytest.fixture(autouse=True)
def _clean():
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


def _group(sport: str = "football", audience: str = "child") -> int:
    name = f"SUBT {uuid.uuid4().hex[:8]}"
    return _sql(
        "INSERT INTO academy_groups (group_name, group_type, audience) VALUES (%s, %s, %s) RETURNING id",
        (name, sport, audience),
    )[0]


def _student(group_id: int, phone: str = "+77010000001", name: str = "SUBT kid") -> int:
    return _sql(
        "INSERT INTO academy_users (child_name, parent_phone, assigned_group_id) VALUES (%s, %s, %s) RETURNING id",
        (name, phone, group_id),
    )[0]


def _trainer(sport: str | None = "football", active: bool = True, name: str | None = None) -> int:
    return _sql(
        "INSERT INTO academy_trainers (full_name, sport, is_active) VALUES (%s, %s, %s) RETURNING id",
        (name or f"SUBT Trainer {uuid.uuid4().hex[:6]}", sport, active),
    )[0]


def _schedule_body(**extra) -> dict:
    return {
        "group_name": f"SUBT {uuid.uuid4().hex[:8]}",
        "max_cap": 12,
        "training_days": [{"training_day_value": 0, "start_time": "10:00", "end_time": "11:00"}],
        **extra,
    }


# ---------------------------------------------------------------- B2 catalogs + group trainers


def test_create_and_list_trainer_scoped_by_sport(client):
    r = client.post("/api/football/trainers", json={"full_name": "SUBT Ivanov"}, headers=_HDR)
    assert r.status_code == 201
    created = r.get_json()["data"]
    assert created["full_name"] == "SUBT Ivanov" and created["is_active"] is True

    _trainer(sport="boxing", name="SUBT Boxer")
    _trainer(sport=None, name="SUBT Anysport")

    football = [t["full_name"] for t in client.get("/api/football/trainers", headers=_HDR).get_json()["data"]["trainers"]]
    boxing = [t["full_name"] for t in client.get("/api/boxing/trainers", headers=_HDR).get_json()["data"]["trainers"]]
    assert "SUBT Ivanov" in football and "SUBT Anysport" in football and "SUBT Boxer" not in football
    assert "SUBT Boxer" in boxing and "SUBT Ivanov" not in boxing

    # A foreign-sport trainer cannot be patched through the other sport.
    assert client.patch(f"/api/boxing/trainers/{created['id']}", json={"is_active": False},
                        headers=_HDR).status_code == 404
    assert client.post("/api/football/trainers", json={"full_name": " "}, headers=_HDR).status_code == 422


def test_trainer_name_must_be_unique_in_sport(client):
    first = client.post("/api/football/trainers", json={"full_name": "SUBT Dup"}, headers=_HDR).get_json()["data"]
    _trainer(sport=None, name="SUBT Anysport")
    for name in (" subt dup ", "SUBT ANYSPORT"):
        r = client.post("/api/football/trainers", json={"full_name": name}, headers=_HDR)
        assert r.status_code == 409 and r.get_json()["code"] == "TRAINER_EXISTS", name
        assert r.get_json()["field"] == "full_name"
    # Another sport may reuse a sport-bound name, but not a NULL-sport one.
    assert client.post("/api/boxing/trainers", json={"full_name": "SUBT Dup"}, headers=_HDR).status_code == 201
    assert client.post("/api/boxing/trainers", json={"full_name": "subt anysport"}, headers=_HDR).status_code == 409
    other = client.post("/api/football/trainers", json={"full_name": "SUBT Other"}, headers=_HDR).get_json()["data"]
    r = client.patch(f"/api/football/trainers/{other['id']}", json={"full_name": "Subt Dup"}, headers=_HDR)
    assert r.status_code == 409 and r.get_json()["code"] == "TRAINER_EXISTS"
    # Renaming to its own name (case change) is fine.
    r = client.patch(f"/api/football/trainers/{first['id']}", json={"full_name": "SUBT DUP"}, headers=_HDR)
    assert r.status_code == 200 and r.get_json()["data"]["full_name"] == "SUBT DUP"


def test_catalog_crud_subscription_and_discount_types(client):
    r = client.post("/api/boxing/subscription-types",
                    json={"name": "SUBT Pro", "audience": "adult", "duration_months": 2, "price": 99000},
                    headers=_HDR)
    assert r.status_code == 201
    type_id = r.get_json()["data"]["id"]
    assert client.patch(f"/api/boxing/subscription-types/{type_id}", json={"is_active": False},
                        headers=_HDR).get_json()["data"]["is_active"] is False
    names = [t["name"] for t in client.get("/api/boxing/subscription-types", headers=_HDR).get_json()["data"]["subscription_types"]]
    assert "SUBT Pro" not in names
    names = [t["name"] for t in
             client.get("/api/boxing/subscription-types?include_inactive=true", headers=_HDR).get_json()["data"]["subscription_types"]]
    assert "SUBT Pro" in names and "Топтық" in names
    assert client.post("/api/boxing/subscription-types", json={"name": "SUBT X", "duration_months": 0, "price": 1},
                       headers=_HDR).status_code == 422

    r = client.post("/api/football/discount-types", json={"name": "SUBT Promo", "amount": 1000}, headers=_HDR)
    assert r.status_code == 201
    assert client.post("/api/football/discount-types", json={"name": "SUBT Bad", "amount": 0},
                       headers=_HDR).status_code == 422


def test_group_trainer_id_copies_full_name_into_trainer_text(client):
    trainer_id = _trainer(name="SUBT Tulyupov A.")
    assistant_id = _trainer(sport=None, name="SUBT Helper")
    r = client.post("/api/football/groups",
                    json=_schedule_body(trainer_id=trainer_id, assistant_trainer_id=assistant_id), headers=_HDR)
    assert r.status_code == 201, r.get_json()
    group_id = r.get_json()["data"]["group_id"]
    assert _sql("SELECT trainer, trainer_id FROM academy_groups WHERE id = %s", (group_id,)) == (
        "SUBT Tulyupov A.", trainer_id)

    groups = client.get("/api/football/groups", headers=_HDR).get_json()["data"]["groups"]
    mine = next(g for g in groups if g["group_id"] == group_id)
    assert mine["trainer"] == {"id": trainer_id, "full_name": "SUBT Tulyupov A."}
    assert mine["assistant_trainer"] == {"id": assistant_id, "full_name": "SUBT Helper"}
    assert mine["trainer_name"] == "SUBT Tulyupov A."

    r = client.patch(f"/api/football/trainers/{trainer_id}", json={"full_name": "SUBT Tulyupov Askar"}, headers=_HDR)
    assert r.status_code == 200
    assert _sql("SELECT trainer FROM academy_groups WHERE id = %s", (group_id,))[0] == "SUBT Tulyupov Askar"

    # PATCH group with a new trainer only.
    other = _trainer(name="SUBT Other")
    assert client.patch(f"/api/football/groups/{group_id}", json={"trainer_id": other},
                        headers=_HDR).status_code == 200
    assert _sql("SELECT trainer, trainer_id FROM academy_groups WHERE id = %s", (group_id,)) == ("SUBT Other", other)


def test_group_rejects_inactive_or_foreign_trainer(client):
    inactive = _trainer(active=False)
    foreign = _trainer(sport="boxing")
    for trainer_id in (inactive, foreign, 999999):
        r = client.post("/api/football/groups", json=_schedule_body(trainer_id=trainer_id), headers=_HDR)
        assert r.status_code == 422, r.get_json()
    group_id = _group()
    assert client.patch(f"/api/football/groups/{group_id}", json={"trainer_id": foreign},
                        headers=_HDR).status_code == 422


def test_groups_filter_by_trainer_id(client):
    trainer_id = _trainer()
    with_trainer = _group()
    without = _group()
    repo.set_group_trainers(with_trainer, trainer_id=trainer_id)
    groups = client.get(f"/api/football/groups?trainer_id={trainer_id}", headers=_HDR).get_json()["data"]["groups"]
    ids = {g["group_id"] for g in groups}
    assert with_trainer in ids and without not in ids


# ---------------------------------------------------------------- B3 subscriptions core


@pytest.fixture()
def today(monkeypatch):
    """Pin repo.today(); call the returned setter to move the clock."""
    state = {"d": date(2027, 1, 10)}
    monkeypatch.setattr(repo, "today", lambda: state["d"])

    def set_today(d: date) -> None:
        state["d"] = d

    return set_today


def _type_id(sport: str, name: str, audience: str = "child") -> int:
    return _sql("SELECT id FROM academy_subscription_types WHERE sport = %s AND name = %s AND audience = %s",
                (sport, name, audience))[0]


def _discount_id(name: str) -> int:
    return _sql("SELECT id FROM academy_discount_types WHERE sport = 'football' AND name = %s", (name,))[0]


def _fs_month() -> int:
    return _type_id("football", "1 месяц")


def _onboarding(extra: dict) -> dict:
    """An explicit start_date is the admin onboarding override (spec §5.2): add the flag and a reason."""
    if "start_date" in extra and "actor_is_admin" not in extra:
        extra = {"actor_is_admin": True, "start_date_reason": "onboarding", **extra}
    return extra


def _create(client, student_id, group_id, sport="football", **extra):
    body = {
        "student_id": student_id, "group_id": group_id, "type_id": _type_id(sport, "1 месяц")
        if sport == "football" else _type_id(sport, "Топтық"),
        "payment_method": "kaspi_terminal", "actor": _ACTOR, **_onboarding(extra),
    }
    return client.post(f"/api/{sport}/subscriptions", json=body, headers=_HDR)


def _active(client, student_id, group_id, **extra) -> dict:
    r = _create(client, student_id, group_id, **extra)
    assert r.status_code == 201, r.get_json()
    sub_id = r.get_json()["data"]["subscription"]["id"]
    r = client.post(f"/api/football/subscriptions/{sub_id}/confirm-payment", json={"actor": _ADMIN}, headers=_HDR)
    assert r.status_code == 200, r.get_json()
    return r.get_json()["data"]["subscription"]


def _quote(client, sport, body):
    r = client.post(f"/api/{sport}/subscriptions/quote", json=body, headers=_HDR)
    assert r.status_code == 200, r.get_json()
    return r.get_json()["data"]


def test_quote_fs_one_month_28000(client, today):
    # A client start_date from a non-admin is ignored: the term is the one paid today (2027-01-10).
    q = _quote(client, "football", {"type_id": _fs_month(), "start_date": "2027-03-01"})
    assert q == {"base_price": 28000, "discount_amount": 0, "final_price": 28000, "start_date": "2027-01-10",
                 "end_date": "2027-02-10", "is_renewal": False}


def test_quote_box_child_group_30000(client):
    q = _quote(client, "boxing", {"type_id": _type_id("boxing", "Топтық"), "start_date": "2027-01-10"})
    assert q["final_price"] == 30000
    q = _quote(client, "boxing", {"type_id": _type_id("boxing", "Топтық", "adult"), "start_date": "2027-01-10"})
    assert q["final_price"] == 40000
    # A football type is not quotable under boxing.
    r = client.post("/api/boxing/subscriptions/quote", json={"type_id": _fs_month(), "start_date": "2027-01-10"},
                    headers=_HDR)
    assert r.status_code == 422


def test_quote_with_discount_shows_base_discount_final(client):
    q = _quote(client, "football", {"type_id": _fs_month(), "discount_type_id": _discount_id("Второй ребёнок"),
                                    "start_date": "2027-01-10"})
    assert (q["base_price"], q["discount_amount"], q["final_price"]) == (28000, 5000, 23000)


def test_end_date_auto_one_month(client, today):
    assert repo.add_months(date(2027, 1, 10), 1) == date(2027, 2, 10)
    q = _quote(client, "football", {"type_id": _type_id("football", "3 месяца")})
    assert q["end_date"] == "2027-04-10" and q["final_price"] == 75000


def test_end_date_clamps_to_month_end():
    assert repo.add_months(date(2027, 1, 31), 1) == date(2027, 2, 28)
    assert repo.add_months(date(2028, 1, 31), 1) == date(2028, 2, 29)
    assert repo.add_months(date(2027, 11, 30), 3) == date(2028, 2, 29)
    assert repo.add_months(date(2027, 12, 15), 1) == date(2028, 1, 15)


def test_create_starts_pending_payment_and_logs_created(client, today):
    group_id = _group()
    student_id = _student(group_id)
    r = _create(client, student_id, group_id, comment="  first month  ")
    assert r.status_code == 201, r.get_json()
    sub = r.get_json()["data"]["subscription"]
    assert sub["status"] == "pending_payment" and sub["display_state"] == "pending_payment"
    assert (sub["start_date"], sub["end_date"], sub["final_price"]) == ("2027-01-10", "2027-02-10", 28000)
    assert sub["created_by_email"] == "m@x.kz" and sub["type_name"] == "1 месяц"
    assert [e["kind"] for e in sub["events"]] == ["created"]
    assert sub["events"][0]["actor_name"] == "manager"
    assert _sql("SELECT text, author_email FROM academy_student_comments WHERE user_id = %s",
                (student_id,)) == ("first month", "m@x.kz")

    # The end date is never read from the body (a manager cannot edit it).
    other = _student(group_id, phone="+77010000002", name="SUBT kid2")
    sub = _create(client, other, group_id, end_date="2027-02-15").get_json()["data"]["subscription"]
    assert sub["end_date"] == "2027-02-10" and [e["kind"] for e in sub["events"]] == ["created"]

    listed = client.get(f"/api/football/students/{student_id}/subscriptions", headers=_HDR).get_json()["data"]["subscriptions"]
    assert len(listed) == 1 and listed[0]["events"][0]["kind"] == "created"
    queue = client.get("/api/football/subscriptions?status=pending_payment", headers=_HDR).get_json()["data"]["subscriptions"]
    assert {s["user_id"] for s in queue} >= {student_id, other}
    assert next(s for s in queue if s["user_id"] == student_id)["student_name"] == "SUBT kid"


def test_create_validation_errors(client, today):
    group_id = _group()
    student_id = _student(group_id)
    assert _create(client, student_id, group_id, payment_method="bitcoin").status_code == 422
    assert _create(client, student_id, group_id, start_date="10.01.2027").status_code == 422
    assert _create(client, 999999, group_id).status_code == 404
    assert _create(client, student_id, _group("boxing")).status_code == 422
    # A boxing student cannot get a football subscription.
    boxer = _student(_group("boxing"), phone="+77010000009")
    assert _create(client, boxer, group_id).status_code == 404


def test_price_snapshot_survives_catalog_change(client, today):
    type_id = _sql("INSERT INTO academy_subscription_types (sport, name, duration_months, price) "
                   "VALUES ('football', 'SUBT month', 1, 10000) RETURNING id")[0]
    group_id = _group()
    sub = _create(client, _student(group_id), group_id, type_id=type_id).get_json()["data"]["subscription"]
    assert sub["final_price"] == 10000
    client.patch(f"/api/football/subscription-types/{type_id}", json={"price": 15000, "name": "SUBT renamed"},
                 headers=_HDR)
    again = repo.get_subscription(sub["id"])
    assert (again["base_price"], again["final_price"], again["type_name"]) == (10000, 10000, "SUBT month")


def test_client_price_fields_ignored(client, today):
    group_id = _group()
    r = _create(client, _student(group_id), group_id, base_price=1, final_price=1, discount_amount=27999,
                discount_name="fake")
    sub = r.get_json()["data"]["subscription"]
    assert (sub["base_price"], sub["discount_amount"], sub["final_price"], sub["discount_name"]) == (
        28000, 0, 28000, None)


def test_custom_discount_admin_only_with_reason(client, today):
    group_id = _group()
    student_id = _student(group_id)
    r = _create(client, student_id, group_id, custom_discount_amount=8000, custom_discount_reason="friend")
    assert r.status_code == 403 and r.get_json()["code"] == "FORBIDDEN"
    r = _create(client, student_id, group_id, custom_discount_amount=8000, actor_is_admin=True)
    assert r.status_code == 422
    r = _create(client, student_id, group_id, custom_discount_amount=8000, custom_discount_reason="friend",
                actor_is_admin=True)
    sub = r.get_json()["data"]["subscription"]
    assert (sub["discount_amount"], sub["final_price"], sub["custom_discount_reason"]) == (8000, 20000, "friend")


def test_overlap_rejected_409(client, today):
    group_id = _group()
    student_id = _student(group_id)
    first = _active(client, student_id, group_id)
    r = _create(client, student_id, group_id, start_date="2027-02-01")
    assert r.status_code == 409 and r.get_json()["code"] == "SUBSCRIPTION_OVERLAP"
    # Back-to-back renewal (start on the previous end date) is allowed.
    r = _create(client, student_id, group_id, start_date="2027-02-10")
    assert r.status_code == 201
    renewal = r.get_json()["data"]["subscription"]["id"]
    # A cancelled subscription no longer blocks its dates.
    for sub_id in (first["id"], renewal):
        client.post(f"/api/football/subscriptions/{sub_id}/cancel", json={"reason": "mistake"}, headers=_HDR)
    assert _create(client, student_id, group_id, start_date="2027-01-12").status_code == 201


def test_second_pending_subscription_is_409_without_field(client, today):
    group_id = _group()
    student_id = _student(group_id)
    assert _create(client, student_id, group_id).status_code == 201
    # Even dates far away: one subscription waits for payment at a time.
    r = _create(client, student_id, group_id, start_date="2027-06-01")
    body = r.get_json()
    assert r.status_code == 409 and body["code"] == "SUBSCRIPTION_OVERLAP" and "field" not in body


def test_create_reassigns_group(client, today):
    old_group, new_group = _group(), _group()
    student_id = _student(old_group)
    sub = _create(client, student_id, new_group).get_json()["data"]["subscription"]
    assert sub["group_id"] == new_group
    assert _sql("SELECT assigned_group_id FROM academy_users WHERE id = %s", (student_id,))[0] == new_group
    # A student without a group gets one.
    orphan = _sql("INSERT INTO academy_users (child_name, parent_phone) VALUES ('SUBT orphan', '+77010000003') "
                  "RETURNING id")[0]
    assert _create(client, orphan, new_group).status_code == 201
    assert _sql("SELECT assigned_group_id FROM academy_users WHERE id = %s", (orphan,))[0] == new_group


def test_confirm_payment_activates_and_sets_subscribed(client, today):
    group_id = _group()
    student_id = _student(group_id)
    sub = _active(client, student_id, group_id)
    assert sub["status"] == "active" and sub["payment_confirmed_by_email"] == "a@x.kz"
    assert [e["kind"] for e in sub["events"]] == ["created", "payment_confirmed"]
    assert _sql("SELECT subscribed FROM academy_users WHERE id = %s", (student_id,))[0] is True
    # Confirming twice is rejected.
    r = client.post(f"/api/football/subscriptions/{sub['id']}/confirm-payment", json={}, headers=_HDR)
    assert r.status_code == 409 and r.get_json()["code"] == "ALREADY_CONFIRMED"
    # Wrong sport path is a 404.
    assert client.post(f"/api/boxing/subscriptions/{sub['id']}/freeze", json={"reason": "x"},
                       headers=_HDR).status_code == 404


def test_extend_two_days(client, today):
    group_id = _group()
    sub = _active(client, _student(group_id), group_id)
    r = client.post(f"/api/football/subscriptions/{sub['id']}/extend",
                    json={"days": 2, "reason": "болел", "actor": _ADMIN}, headers=_HDR)
    assert r.status_code == 200, r.get_json()
    data = r.get_json()["data"]["subscription"]
    assert data["end_date"] == "2027-02-12"
    event = data["events"][-1]
    assert (event["kind"], event["days"], event["reason"], event["old_end_date"], event["new_end_date"]) == (
        "extended", 2, "болел", "2027-02-10", "2027-02-12")


def test_extend_requires_reason(client, today):
    group_id = _group()
    sub = _active(client, _student(group_id), group_id)
    url = f"/api/football/subscriptions/{sub['id']}/extend"
    for body in ({"days": 2}, {"days": 2, "reason": "   "}, {"days": 2, "reason": "x" * 501},
                 {"days": 0, "reason": "ok"}, {"days": 91, "reason": "ok"}, {"days": "2", "reason": "ok"}):
        r = client.post(url, json=body, headers=_HDR)
        assert r.status_code == 422, body
    assert repo.get_subscription(sub["id"])["end_date"] == date(2027, 2, 10)


def _freeze(client, sub_id, from_date, to_date, reason="болезнь, справка"):
    return client.post(f"/api/football/subscriptions/{sub_id}/freeze",
                       json={"from_date": from_date, "to_date": to_date, "reason": reason, "actor": _ACTOR},
                       headers=_HDR)


def test_freeze_range_moves_end_date(client, today):
    group_id = _group()
    today(date(2027, 1, 1))
    student_id = _student(group_id)
    sub = _active(client, student_id, group_id, start_date="2026-12-31")
    assert sub["end_date"] == "2027-01-31"
    r = _freeze(client, sub["id"], "2027-01-05", "2027-01-08")
    assert r.status_code == 200, r.get_json()
    data = r.get_json()["data"]["subscription"]
    assert (data["status"], data["end_date"], data["display_state"]) == ("active", "2027-02-04", "active")
    event = data["events"][-1]
    assert (event["kind"], event["days"], event["from_date"], event["to_date"]) == (
        "frozen", 4, "2027-01-05", "2027-01-08")
    assert (event["old_end_date"], event["new_end_date"], event["actor_email"]) == (
        "2027-01-31", "2027-02-04", "m@x.kz")
    assert data["freezes"] == [{"from_date": "2027-01-05", "to_date": "2027-01-08", "days": 4,
                                "reason": "болезнь, справка"}]
    assert _sql("SELECT subscribed FROM academy_users WHERE id = %s", (student_id,))[0] is True
    # Inside the range the subscription reads as frozen (and stays subscribed); after it, active again.
    for day, state in ((date(2027, 1, 5), "frozen"), (date(2027, 1, 8), "frozen"), (date(2027, 1, 9), "active")):
        today(day)
        assert repo.get_subscription(sub["id"])["display_state"] == state, day
        current = repo.current_subscription(student_id)
        assert current["display_state"] == state and current["freezes"][0]["days"] == 4
        repo.recompute_subscribed(student_id)
        assert _sql("SELECT subscribed FROM academy_users WHERE id = %s", (student_id,))[0] is True


def test_freeze_validation(client, today):
    group_id = _group()
    sub = _active(client, _student(group_id), group_id)  # 2027-01-10 .. 2027-02-10
    for body, field in (
        ({"from_date": "2027-01-12", "to_date": "2027-01-14"}, "reason"),
        ({"from_date": "2027-01-12", "to_date": "2027-01-14", "reason": "  "}, "reason"),
        ({"from_date": "2027-01-15", "to_date": "2027-01-14", "reason": "x"}, "to_date"),
        ({"from_date": "2027-01-09", "to_date": "2027-01-14", "reason": "x"}, "from_date"),
        ({"from_date": "2027-02-11", "to_date": "2027-02-14", "reason": "x"}, "from_date"),
        ({"to_date": "2027-01-14", "reason": "x"}, "from_date"),
        ({"from_date": "12.01.2027", "to_date": "2027-01-14", "reason": "x"}, "from_date"),
    ):
        r = client.post(f"/api/football/subscriptions/{sub['id']}/freeze", json=body, headers=_HDR)
        assert r.status_code == 422 and r.get_json()["field"] == field, (body, r.get_json())
    assert repo.get_subscription(sub["id"])["end_date"] == date(2027, 2, 10)
    # Travel on the parent's request: no certificate needed; the range may run past end_date.
    r = _freeze(client, sub["id"], "2027-02-10", "2027-02-20", reason="поездка, заявление родителя")
    assert r.status_code == 200 and r.get_json()["data"]["subscription"]["end_date"] == "2027-02-21"


def test_freeze_overlapping_earlier_freeze_is_409(client, today):
    group_id = _group()
    sub = _active(client, _student(group_id), group_id)  # 2027-01-10 .. 2027-02-10
    assert _freeze(client, sub["id"], "2027-01-12", "2027-01-14").status_code == 200  # end -> 2027-02-13
    for from_date, to_date in (("2027-01-14", "2027-01-16"), ("2027-01-10", "2027-01-12"), ("2027-01-13", "2027-01-13")):
        r = _freeze(client, sub["id"], from_date, to_date)
        assert r.status_code == 409 and r.get_json()["code"] == "INVALID_STATE", r.get_json()
        assert r.get_json()["field"] == "from_date"
    r = _freeze(client, sub["id"], "2027-01-15", "2027-01-16")  # adjacent is fine
    assert r.status_code == 200 and r.get_json()["data"]["subscription"]["end_date"] == "2027-02-15"
    assert [f["days"] for f in r.get_json()["data"]["subscription"]["freezes"]] == [3, 2]


def test_freeze_only_active_and_unfreeze_gone(client, today):
    group_id = _group()
    r = _create(client, _student(group_id), group_id)
    pending = r.get_json()["data"]["subscription"]["id"]
    r = _freeze(client, pending, "2027-01-12", "2027-01-14")
    assert r.status_code == 409 and r.get_json()["code"] == "INVALID_STATE"
    r = client.post(f"/api/football/subscriptions/{pending}/unfreeze", json={"reason": "x"}, headers=_HDR)
    assert r.status_code in (404, 405)
    assert not hasattr(repo, "unfreeze")
    # A wrong-status 409 names no field (only the overlapping-freeze 409 does).
    r = _freeze(client, pending, "2027-01-12", "2027-01-14")
    assert r.status_code == 409 and r.get_json()["code"] == "INVALID_STATE" and r.get_json().get("field") is None


def test_retroactive_freeze_on_expired_active(client, today):
    group_id = _group()
    student_id = _student(group_id)
    sub = _active(client, student_id, group_id)  # 2027-01-10 .. 2027-02-10
    today(date(2027, 2, 15))
    assert repo.get_subscription(sub["id"])["display_state"] == "expired"
    r = _freeze(client, sub["id"], "2027-01-20", "2027-01-29")
    assert r.status_code == 200, r.get_json()
    data = r.get_json()["data"]["subscription"]
    assert (data["end_date"], data["display_state"]) == ("2027-02-20", "active")
    assert _sql("SELECT subscribed FROM academy_users WHERE id = %s", (student_id,))[0] is True


def test_cancel_requires_reason(client, today):
    group_id = _group()
    student_id = _student(group_id)
    sub = _active(client, student_id, group_id)
    url = f"/api/football/subscriptions/{sub['id']}/cancel"
    assert client.post(url, json={}, headers=_HDR).status_code == 422
    r = client.post(url, json={"reason": "refund", "actor": _ADMIN}, headers=_HDR)
    assert r.status_code == 200 and r.get_json()["data"]["subscription"]["status"] == "cancelled"
    assert r.get_json()["data"]["subscription"]["events"][-1]["reason"] == "refund"
    # Payment was confirmed once → student stays managed; cancelling the only subscription clears the flag.
    assert _sql("SELECT subscribed FROM academy_users WHERE id = %s", (student_id,))[0] is False


def test_recompute_leaves_students_without_subscriptions_untouched(client, today):
    group_id = _group()
    legacy = _student(group_id, phone="+77010000004", name="SUBT legacy")
    _sql("UPDATE academy_users SET subscribed = TRUE WHERE id = %s", (legacy,))
    trial = _sql("INSERT INTO academy_trials (group_id, phone, child_name, trial_day, start_time, end_time, "
                 "subscribed) VALUES (%s, '+77010000004', 'SUBT legacy', '2026-12-01', '10:00', '11:00', TRUE) "
                 "RETURNING id", (group_id,))[0]
    managed = _student(group_id)
    _active(client, managed, group_id)

    repo.recompute_subscribed()  # what the daily 00:10 job (app._recompute_academy_subscribed) runs
    repo.recompute_subscribed(managed)
    students = client.get("/api/football/students", headers=_HDR).get_json()["data"]["students"]

    assert _sql("SELECT subscribed FROM academy_users WHERE id = %s", (legacy,))[0] is True
    assert _sql("SELECT subscribed FROM academy_trials WHERE id = %s", (trial,))[0] is True
    row = next(s for s in students if s["id"] == legacy)
    assert row["subscribed"] is True and row["current_subscription"] is None


def test_recompute_expired_sets_false_on_user_and_trials(client, today):
    group_id = _group()
    student_id = _student(group_id, phone="+77010000005", name="SUBT expired")
    trial = _sql("INSERT INTO academy_trials (group_id, phone, child_name, trial_day, start_time, end_time) "
                 "VALUES (%s, '77010000005', 'SUBT expired', '2026-12-01', '10:00', '11:00') RETURNING id",
                 (group_id,))[0]
    _active(client, student_id, group_id)
    assert _sql("SELECT subscribed FROM academy_trials WHERE id = %s", (trial,))[0] is True
    today(date(2027, 2, 10))
    repo.recompute_subscribed()
    assert _sql("SELECT subscribed FROM academy_users WHERE id = %s", (student_id,))[0] is True  # last day
    today(date(2027, 2, 11))
    repo.recompute_subscribed()
    assert _sql("SELECT subscribed FROM academy_users WHERE id = %s", (student_id,))[0] is False
    assert _sql("SELECT subscribed FROM academy_trials WHERE id = %s", (trial,))[0] is False


def test_display_state_expiring_and_expired(client, today):
    group_id = _group()
    student_id = _student(group_id)
    _active(client, student_id, group_id)  # 2027-01-10 .. 2027-02-10

    def state():
        students = client.get("/api/football/students", headers=_HDR).get_json()["data"]["students"]
        return next(s for s in students if s["id"] == student_id)["current_subscription"]["display_state"]

    today(date(2027, 2, 6))
    assert state() == "active"
    today(date(2027, 2, 7))
    assert state() == "expiring"
    today(date(2027, 2, 10))
    assert state() == "expiring"
    today(date(2027, 2, 11))
    assert state() == "expired"
    assert repo.display_state("frozen", date(2000, 1, 1)) == "frozen"


def test_students_list_new_fields_and_archived_filter(client, today):
    group_id = _group()
    active_id = _student(group_id)
    archived_id = _student(group_id, phone="+77010000006", name="SUBT archived")
    _sql("UPDATE academy_users SET archived_at = NOW(), parent_name = 'Мама', child_birth_date = '2018-05-01' "
         "WHERE id = %s", (archived_id,))
    sub = _create(client, active_id, group_id).get_json()["data"]["subscription"]

    listed = {s["id"]: s for s in client.get("/api/football/students", headers=_HDR).get_json()["data"]["students"]}
    assert active_id in listed and archived_id not in listed
    current = listed[active_id]["current_subscription"]
    assert current == {"id": sub["id"], "status": "pending_payment", "display_state": "pending_payment",
                       "start_date": "2027-01-10", "end_date": "2027-02-10", "final_price": 28000,
                       "payment_method": "kaspi_terminal", "freezes": []}
    assert listed[active_id]["pending_renewal"] is None
    assert {"parent_name", "child_birth_date", "archived_at"} <= set(listed[active_id])

    archived = {s["id"]: s for s in
                client.get("/api/football/students?archived=true", headers=_HDR).get_json()["data"]["students"]}
    assert set(archived) & {active_id, archived_id} == {archived_id}
    assert archived[archived_id]["parent_name"] == "Мама"
    assert archived[archived_id]["child_birth_date"] == "2018-05-01"
    assert archived[archived_id]["archived_at"]


# ---------------------------------------------------------------- B4 trial -> student


def _trial(group_id: int, phone: str, name: str) -> int:
    return _sql(
        "INSERT INTO academy_trials (group_id, phone, child_name, subscribed) VALUES (%s, %s, %s, FALSE) RETURNING id",
        (group_id, phone, name),
    )[0]


def test_trial_to_student_finds_or_creates_without_subscribing(client):
    group_id = _group()
    trial_id = _trial(group_id, "+77010000009", "SUBT trial kid")

    r = client.post(f"/api/football/trials/{trial_id}/student", json={"actor": _ACTOR}, headers=_HDR)
    assert r.status_code == 200, r.get_json()
    student_id = r.get_json()["data"]["student_id"]
    assert _sql("SELECT assigned_group_id, subscribed, child_name FROM academy_users WHERE id = %s",
                (student_id,)) == (group_id, False, "SUBT trial kid")
    assert _sql("SELECT subscribed FROM academy_trials WHERE id = %s", (trial_id,)) == (False,)

    # Calling again finds the same student instead of creating a second one.
    again = client.post(f"/api/football/trials/{trial_id}/student", json={}, headers=_HDR)
    assert again.get_json()["data"]["student_id"] == student_id

    # An existing subscribed student is found by phone and keeps its flag.
    existing = _student(group_id, phone="77010000010", name="SUBT existing")
    _sql("UPDATE academy_users SET subscribed = TRUE WHERE id = %s", (existing,))
    other_trial = _trial(group_id, "+77010000010", "SUBT other spelling")
    r = client.post(f"/api/football/trials/{other_trial}/student", json={}, headers=_HDR)
    assert r.get_json()["data"]["student_id"] == existing
    assert _sql("SELECT subscribed FROM academy_users WHERE id = %s", (existing,)) == (True,)

    assert client.post(f"/api/boxing/trials/{trial_id}/student", json={}, headers=_HDR).status_code == 404
    assert client.post("/api/football/trials/999999999/student", json={}, headers=_HDR).status_code == 404


def test_legacy_trial_subscribed_still_creates_and_flags_student():
    from integrations.repo import academy_repo

    group_id = _group()
    lonely = _trial(group_id, "+77010000011", "SUBT lonely")
    academy_repo.update_trial_subscribed(lonely, False)  # unsubscribe never creates a student
    assert _sql("SELECT COUNT(*) FROM academy_users WHERE child_name = 'SUBT lonely'") == (0,)

    academy_repo.update_trial_subscribed(lonely, True)
    assert _sql("SELECT subscribed, assigned_group_id, total_trials FROM academy_users "
                "WHERE child_name = 'SUBT lonely'") == (True, group_id, 1)
    assert _sql("SELECT subscribed FROM academy_trials WHERE id = %s", (lonely,)) == (True,)
    academy_repo.update_trial_subscribed(lonely, False)
    assert _sql("SELECT subscribed FROM academy_users WHERE child_name = 'SUBT lonely'") == (False,)


# ---------------------------------------------------------------- contract follow-ups (frontend round 2)


def _aware(value: str) -> bool:
    from datetime import datetime

    return datetime.fromisoformat(value).utcoffset() is not None


def test_subscription_rows_carry_display_fields_and_aware_timestamps(client, today):
    group_id = _group()
    student_id = _student(group_id, phone="+77010009101", name="SUBT shown")
    discount = _sql("SELECT id FROM academy_discount_types WHERE sport = 'football' AND is_active "
                    "ORDER BY id LIMIT 1")[0]
    sub = _active(client, student_id, group_id, discount_type_id=discount)
    queue = client.get("/api/football/subscriptions?status=active", headers=_HDR).get_json()["data"]["subscriptions"]
    history = client.get(f"/api/football/students/{student_id}/subscriptions",
                         headers=_HDR).get_json()["data"]["subscriptions"]
    group_name = _sql("SELECT group_name FROM academy_groups WHERE id = %s", (group_id,))[0]
    for row in (sub, next(s for s in queue if s["id"] == sub["id"]), history[0]):
        assert row["student_name"] == "SUBT shown" and row["parent_phone"] == "+77010009101"
        assert row["group_name"] == group_name and row["type_name"] == "1 месяц"
        assert row["discount_name"] and row["created_by_name"] == "manager"
        assert _aware(row["created_at"]) and _aware(row["payment_confirmed_at"])
        assert all(_aware(e["created_at"]) for e in row["events"])


def test_catalog_lists_are_keyed_objects(client):
    for path, key in (("trainers", "trainers"), ("subscription-types", "subscription_types"),
                      ("discount-types", "discount_types")):
        data = client.get(f"/api/football/{path}", headers=_HDR).get_json()["data"]
        assert isinstance(data[key], list), path


def test_errors_carry_field(client, today):
    group_id = _group()
    student_id = _student(group_id)
    sub = _active(client, student_id, group_id)
    r = _create(client, student_id, group_id, start_date="2027-01-20")
    assert r.status_code == 409 and r.get_json()["field"] == "start_date"
    r = client.post(f"/api/football/subscriptions/{sub['id']}/extend", json={"days": 0, "reason": "x"}, headers=_HDR)
    assert r.status_code == 422 and r.get_json()["field"] == "days"
    r = client.post(f"/api/football/subscriptions/{sub['id']}/cancel", json={}, headers=_HDR)
    assert r.get_json()["field"] == "reason"
    r = _create(client, student_id, group_id, payment_method="card")
    assert r.status_code == 422 and r.get_json()["field"] == "payment_method"
    r = client.post("/api/football/trainers", json={"full_name": " "}, headers=_HDR)
    assert r.status_code == 422 and r.get_json()["field"] == "full_name"
    r = client.post("/api/football/groups", json=_schedule_body(trainer_id=_trainer(active=False)), headers=_HDR)
    assert r.status_code == 422 and r.get_json()["field"] == "trainer_id"
    r = client.get("/api/football/subscriptions/999999/nope", headers=_HDR)
    assert "field" not in (r.get_json() or {})


def test_group_patch_keeps_unchanged_inactive_trainer(client):
    trainer_id, assistant_id = _trainer(), _trainer()
    group_id = _group()
    repo.set_group_trainers(group_id, trainer_id=trainer_id, assistant_trainer_id=assistant_id)
    _sql("UPDATE academy_trainers SET is_active = FALSE WHERE id = ANY(%s)", ([trainer_id, assistant_id],))
    r = client.patch(f"/api/football/groups/{group_id}",
                     json={"trainer_id": trainer_id, "assistant_trainer_id": assistant_id, "max_cap": 9}, headers=_HDR)
    assert r.status_code == 200, r.get_json()
    assert _sql("SELECT trainer_id, max_cap FROM academy_groups WHERE id = %s", (group_id,)) == (trainer_id, 9)
    # Newly setting an inactive trainer is still refused.
    other = _group()
    r = client.patch(f"/api/football/groups/{other}", json={"trainer_id": trainer_id}, headers=_HDR)
    assert r.status_code == 422 and r.get_json()["field"] == "trainer_id"


def test_patch_student_parent_phone_only_first_phone(client):
    group_id = _group()
    no_phone = _sql("INSERT INTO academy_users (child_name, assigned_group_id) VALUES ('SUBT nophone', %s) "
                    "RETURNING id", (group_id,))[0]
    _student(group_id, phone="+77010009201", name="SUBT taken")
    url = f"/api/football/students/{no_phone}"
    r = client.patch(url, json={"parent_phone": "87010009201", "actor": _ACTOR}, headers=_HDR)
    assert r.status_code == 409 and r.get_json()["code"] == "PHONE_TAKEN" and r.get_json()["field"] == "parent_phone"
    r = client.patch(url, json={"parent_phone": "x1"}, headers=_HDR)
    assert r.status_code == 422 and r.get_json()["field"] == "parent_phone"

    r = client.patch(url, json={"parent_phone": "8 701 000 92 02", "actor": _ACTOR}, headers=_HDR)
    assert r.status_code == 200, r.get_json()
    assert _sql("SELECT parent_phone FROM academy_users WHERE id = %s", (no_phone,)) == ("77010009202",)
    assert _sql("SELECT old_value, new_value, actor_email FROM academy_client_changes "
                "WHERE entity = 'student' AND entity_id = %s AND field = 'parent_phone'",
                (str(no_phone),)) == (None, "77010009202", "m@x.kz")

    # Now the phone is set: another spelling of it is a no-op, a different number is refused.
    r = client.patch(url, json={"parent_phone": "+77010009202", "name": "SUBT nophone2"}, headers=_HDR)
    assert r.status_code == 200, r.get_json()
    assert _sql("SELECT parent_phone, child_name FROM academy_users WHERE id = %s", (no_phone,)) == (
        "77010009202", "SUBT nophone2")
    r = client.patch(url, json={"parent_phone": "+77010009203"}, headers=_HDR)
    assert r.status_code == 422 and r.get_json()["field"] == "parent_phone"
    assert _sql("SELECT parent_phone FROM academy_users WHERE id = %s", (no_phone,)) == ("77010009202",)
    _sql("DELETE FROM academy_client_changes WHERE entity = 'student' AND entity_id = %s", (str(no_phone),))


def test_manager_academy_users_excludes_archived(client):
    from blueprints.manager_boxing_api import manager_boxing_api

    client.application.register_blueprint(manager_boxing_api)
    group_id = _group()
    kept = _student(group_id, phone="+77010009301", name="SUBT kept")
    gone = _student(group_id, phone="+77010009302", name="SUBT gone")
    _sql("UPDATE academy_users SET archived_at = NOW() WHERE id = %s", (gone,))
    users = client.get("/api/manager/academy_users?group_type=football", headers=_HDR).get_json()["data"]["users"]
    names = {u["name"] for u in users}
    assert "SUBT kept" in names and "SUBT gone" not in names, (kept, gone)
    assert all("archived_at" in u and u["archived_at"] is None for u in users), users
