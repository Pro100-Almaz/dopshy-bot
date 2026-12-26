"""Academy subscriptions, catalogs and group trainers (DB-backed).

Every row this file creates is tagged with the `SUBT` prefix (group names,
trainer names, catalog names) and removed in teardown, because conftest's
TRUNCATE does not cover the academy tables.
"""

import uuid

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

    football = [t["full_name"] for t in client.get("/api/football/trainers", headers=_HDR).get_json()["data"]]
    boxing = [t["full_name"] for t in client.get("/api/boxing/trainers", headers=_HDR).get_json()["data"]]
    assert "SUBT Ivanov" in football and "SUBT Anysport" in football and "SUBT Boxer" not in football
    assert "SUBT Boxer" in boxing and "SUBT Ivanov" not in boxing

    # A foreign-sport trainer cannot be patched through the other sport.
    assert client.patch(f"/api/boxing/trainers/{created['id']}", json={"is_active": False},
                        headers=_HDR).status_code == 404
    assert client.post("/api/football/trainers", json={"full_name": " "}, headers=_HDR).status_code == 422


def test_catalog_crud_subscription_and_discount_types(client):
    r = client.post("/api/boxing/subscription-types",
                    json={"name": "SUBT Pro", "audience": "adult", "duration_months": 2, "price": 99000},
                    headers=_HDR)
    assert r.status_code == 201
    type_id = r.get_json()["data"]["id"]
    assert client.patch(f"/api/boxing/subscription-types/{type_id}", json={"is_active": False},
                        headers=_HDR).get_json()["data"]["is_active"] is False
    names = [t["name"] for t in client.get("/api/boxing/subscription-types", headers=_HDR).get_json()["data"]]
    assert "SUBT Pro" not in names
    names = [t["name"] for t in
             client.get("/api/boxing/subscription-types?include_inactive=true", headers=_HDR).get_json()["data"]]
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
