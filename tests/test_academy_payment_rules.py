# ruff: noqa: F811  (pytest fixtures imported from the edge module)
"""Owner rules 2026-12-27 (spec §5.2, §6): the term counts from the payment date, renewals continue
from the old end within a 5-business-day grace, the manager enters cash/terminal payments, and the
admin reads a per-day payments log. Reuses the EDGT fixtures of test_academy_subscriptions_edge.
"""

from datetime import date
from pathlib import Path

from integrations.repo import academy_subscription_repo as repo
from tests.test_academy_subscriptions_edge import (  # noqa: F401  (fixtures)
    _HDR,
    _clean,
    _create,
    _fs_month,
    _group,
    _sql,
    _student,
    client,
    today,
)

_MANAGER = {"email": "m@edgt.kz", "name": "manager"}


def _confirm(client, sub_id: int, **body):
    return client.post(f"/api/football/subscriptions/{sub_id}/confirm-payment",
                       json={"actor": _MANAGER, **body}, headers=_HDR)


def _pay(client, student_id: int, group_id: int, **extra) -> dict:
    r = _create(client, student_id, group_id, **extra)
    assert r.status_code == 201, r.get_json()
    r = _confirm(client, r.get_json()["data"]["subscription"]["id"])
    assert r.status_code == 200, r.get_json()
    return r.get_json()["data"]["subscription"]


def _dates(sub: dict) -> tuple[str, str]:
    return sub["start_date"], sub["end_date"]


def test_add_business_days_skips_weekends():
    assert repo.add_business_days(date(2027, 1, 15), 5) == date(2027, 1, 22)  # Fri -> next Fri
    assert repo.add_business_days(date(2027, 1, 10), 5) == date(2027, 1, 15)  # Sun -> Fri
    assert repo.add_business_days(date(2027, 1, 11), 0) == date(2027, 1, 11)


def test_first_subscription_counts_from_payment_date(client, today):
    group_id = _group()
    r = _create(client, _student(group_id), group_id)  # created on 2027-01-10
    sub_id = r.get_json()["data"]["subscription"]["id"]
    assert _dates(r.get_json()["data"]["subscription"]) == ("2027-01-10", "2027-02-10")  # provisional
    today(date(2027, 1, 14))
    sub = _confirm(client, sub_id).get_json()["data"]["subscription"]
    assert (sub["status"], *_dates(sub)) == ("active", "2027-01-14", "2027-02-14")


def _renewal(client, today, pay_day: date) -> dict:
    """Old term 2026-12-10..2027-01-10 (paid), renewal created and paid on `pay_day`."""
    group_id = _group()
    student_id = _student(group_id)
    today(date(2026, 12, 10))
    assert _dates(_pay(client, student_id, group_id)) == ("2026-12-10", "2027-01-10")
    today(pay_day)
    r = _create(client, student_id, group_id)
    assert r.status_code == 201, r.get_json()
    return _confirm(client, r.get_json()["data"]["subscription"]["id"]).get_json()["data"]["subscription"]


def test_late_renewal_within_grace_starts_on_old_end(client, today):
    assert _dates(_renewal(client, today, date(2027, 1, 14))) == ("2027-01-10", "2027-02-10")


def test_early_renewal_starts_on_old_end(client, today):
    assert _dates(_renewal(client, today, date(2027, 1, 8))) == ("2027-01-10", "2027-02-10")


def test_renewal_after_grace_starts_on_payment_date(client, today):
    assert _dates(_renewal(client, today, date(2027, 1, 20))) == ("2027-01-20", "2027-02-20")


def test_grace_boundary_is_fifth_business_day(client, today):
    assert _renewal(client, today, date(2027, 1, 15))["start_date"] == "2027-01-10"  # 5th business day
    _clean_rows()
    assert _renewal(client, today, date(2027, 1, 18))["start_date"] == "2027-01-18"


def _clean_rows():
    _sql("DELETE FROM academy_users WHERE child_name LIKE 'EDGT%%'")


def test_renewal_created_early_paid_late_is_recomputed_on_confirm(client, today):
    group_id = _group()
    student_id = _student(group_id)
    today(date(2026, 12, 10))
    _pay(client, student_id, group_id)  # ..2027-01-10
    today(date(2027, 1, 5))
    r = _create(client, student_id, group_id)
    sub = r.get_json()["data"]["subscription"]
    assert _dates(sub) == ("2027-01-10", "2027-02-10")
    today(date(2027, 1, 25))  # past the grace when the money finally comes
    assert _dates(_confirm(client, sub["id"]).get_json()["data"]["subscription"]) == ("2027-01-25", "2027-02-25")


def test_manager_start_and_end_dates_are_ignored(client, today):
    group_id = _group()
    r = _create(client, _student(group_id), group_id, actor_is_admin=False, start_date="2027-03-01",
                end_date="2027-09-01", start_date_reason="x")
    sub = r.get_json()["data"]["subscription"]
    assert r.status_code == 201 and _dates(sub) == ("2027-01-10", "2027-02-10")
    assert [e["kind"] for e in sub["events"]] == ["created"]


def test_admin_start_override_needs_reason_and_survives_confirm(client, today):
    group_id = _group()
    student_id = _student(group_id)
    r = _create(client, student_id, group_id, actor_is_admin=True, start_date="2026-12-01")
    assert r.status_code == 422 and r.get_json()["field"] == "start_date_reason"
    # A past start is allowed: the student already paid outside the system.
    r = _create(client, student_id, group_id, actor_is_admin=True, start_date="2026-12-01",
                start_date_reason="paid in cash in December, before the system")
    assert r.status_code == 201, r.get_json()
    sub = r.get_json()["data"]["subscription"]
    edited = sub["events"][-1]
    assert (edited["kind"], edited["reason"]) == ("dates_edited", "paid in cash in December, before the system")
    today(date(2027, 1, 14))
    sub = _confirm(client, sub["id"]).get_json()["data"]["subscription"]
    assert _dates(sub) == ("2026-12-01", "2027-01-01")


def test_manager_confirms_with_method_override_and_event_records_payment(client, today):
    group_id = _group()
    r = _create(client, _student(group_id), group_id, payment_method="kaspi_remote")
    sub_id = r.get_json()["data"]["subscription"]["id"]
    assert _confirm(client, sub_id, payment_method="bitcoin").status_code == 422
    sub = _confirm(client, sub_id, payment_method="cash").get_json()["data"]["subscription"]
    assert (sub["status"], sub["payment_method"], sub["payment_confirmed_by_email"]) == ("active", "cash", "m@edgt.kz")
    event = sub["events"][-1]
    assert (event["kind"], event["amount"], event["payment_method"], event["actor_email"], event["actor_name"]) == (
        "payment_confirmed", 28000, "cash", "m@edgt.kz", "manager")
    assert event["created_at"]
    r = _confirm(client, sub_id)
    assert r.status_code == 409 and r.get_json()["code"] == "ALREADY_CONFIRMED"


def test_payments_log_rows_and_totals_by_method(client, today):
    group_id = _group()
    ids = {}
    for phone, method in (("77010000711", "cash"), ("77010000712", "cash"), ("77010000713", "kaspi_terminal"),
                          ("77010000714", "kaspi_remote")):
        student_id = _student(group_id, phone=phone, name=f"EDGT {phone}")
        r = _create(client, student_id, group_id, payment_method=method)
        ids[phone] = r.get_json()["data"]["subscription"]["id"]
        assert _confirm(client, ids[phone]).status_code == 200
    stamps = {"77010000711": "2027-01-14 09:00+05", "77010000712": "2027-01-14 18:00+05",
              "77010000713": "2027-01-14 00:10+05", "77010000714": "2027-01-13 23:50+05"}  # last one: day before
    for phone, stamp in stamps.items():
        _sql("UPDATE academy_subscriptions SET payment_confirmed_at = %s WHERE id = %s", (stamp, ids[phone]))
        _sql("UPDATE academy_payment_ledger SET confirmed_at = %s WHERE subscription_id = %s", (stamp, ids[phone]))
    # Paid, then cancelled later by an admin: the money was received, so it stays in the log and totals.
    client.post(f"/api/football/subscriptions/{ids['77010000712']}/cancel", json={"reason": "moved away"},
                headers=_HDR)

    r = client.get("/api/football/payments-log?date=2027-01-14", headers=_HDR)
    assert r.status_code == 200, r.get_json()
    data = r.get_json()["data"]
    assert [p["subscription_id"] for p in data["payments"]] == [ids["77010000712"], ids["77010000711"],
                                                                ids["77010000713"]]
    assert data["totals"] == {"cash": 56000, "kaspi_terminal": 28000, "kaspi_remote": 0, "total": 84000}
    row = data["payments"][0]
    assert set(row) == {"subscription_id", "student_id", "student_name", "parent_phone", "group_name", "type_name",
                        "amount", "payment_method", "confirmed_by_name", "confirmed_by_email", "confirmed_at",
                        "status"}
    assert (row["status"], row["amount"], row["payment_method"], row["confirmed_by_name"],
            row["student_name"]) == ("cancelled", 28000, "cash", "manager", "EDGT 77010000712")
    assert data["payments"][1]["status"] == "active"

    assert client.get("/api/football/payments-log?date=2027-01-13",
                      headers=_HDR).get_json()["data"]["totals"]["kaspi_remote"] == 28000
    assert client.get("/api/boxing/payments-log?date=2027-01-14", headers=_HDR).get_json()["data"]["payments"] == []
    r = client.get("/api/football/payments-log?date=14.01.2027", headers=_HDR)
    assert r.status_code == 422 and r.get_json()["field"] == "date"


def test_quote_returns_term_and_renewal_flag(client, today):
    group_id = _group()
    student_id = _student(group_id)
    q = client.post("/api/football/subscriptions/quote",
                    json={"type_id": _fs_month(), "student_id": student_id}, headers=_HDR).get_json()["data"]
    assert (q["start_date"], q["end_date"], q["is_renewal"]) == ("2027-01-10", "2027-02-10", False)
    today(date(2026, 12, 10))
    _pay(client, student_id, group_id)  # ..2027-01-10
    today(date(2027, 1, 14))
    body = {"type_id": _fs_month(), "student_id": student_id, "start_date": "2027-05-01"}  # ignored: manager
    q = client.post("/api/football/subscriptions/quote", json=body, headers=_HDR).get_json()["data"]
    assert (q["start_date"], q["end_date"], q["is_renewal"]) == ("2027-01-10", "2027-02-10", True)
    q = client.post("/api/football/subscriptions/quote", json={**body, "actor_is_admin": True},
                    headers=_HDR).get_json()["data"]
    assert (q["start_date"], q["end_date"], q["is_renewal"]) == ("2027-05-01", "2027-06-01", False)


def test_students_list_shows_pending_renewal_next_to_running_subscription(client, today):
    group_id = _group()
    student_id = _student(group_id)
    today(date(2026, 12, 20))
    first = _pay(client, student_id, group_id)  # 2026-12-20..2027-01-20, running on 2027-01-10
    today(date(2027, 1, 10))
    renewal = _create(client, student_id, group_id, payment_method="cash").get_json()["data"]["subscription"]

    def listed() -> dict:
        students = client.get("/api/football/students", headers=_HDR).get_json()["data"]["students"]
        return next(s for s in students if s["id"] == student_id)

    student = listed()
    assert student["current_subscription"]["id"] == first["id"]
    assert student["current_subscription"]["payment_method"] == "cash"
    assert student["pending_renewal"] == {"id": renewal["id"], "final_price": 28000, "payment_method": "cash",
                                          "start_date": "2027-01-20", "end_date": "2027-02-20"}
    # Once the paid term is over, the pending one is the current subscription.
    today(date(2027, 1, 21))
    student = listed()
    assert student["current_subscription"]["id"] == renewal["id"] and student["pending_renewal"] is None


# ---------------------------------------------------------------- pending renewals vs extend/freeze (spec §5.3)


def _term(client, sub_id: int, action: str, **body):
    return client.post(f"/api/football/subscriptions/{sub_id}/{action}", json={"reason": "x", **body}, headers=_HDR)


def _current_with_pending(client, today) -> tuple[dict, int, int, int]:
    """Paid 2026-12-31..2027-01-31, renewal created (pending) on 2027-01-15."""
    group_id = _group()
    student_id = _student(group_id)
    today(date(2026, 12, 31))
    current = _pay(client, student_id, group_id)
    assert _dates(current) == ("2026-12-31", "2027-01-31")
    today(date(2027, 1, 15))
    r = _create(client, student_id, group_id)
    assert r.status_code == 201, r.get_json()
    pending = r.get_json()["data"]["subscription"]
    assert _dates(pending) == ("2027-01-31", "2027-02-28")
    return current, pending["id"], student_id, group_id


def test_extend_with_pending_renewal_then_renewal_starts_at_new_end(client, today):
    current, pending_id, _, _ = _current_with_pending(client, today)
    r = _term(client, current["id"], "extend", days=3)
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["data"]["subscription"]["end_date"] == "2027-02-03"
    # The provisional dates of the pending renewal follow the new end in the same transaction.
    assert _dates(repo.get_subscription(pending_id)) == (date(2027, 2, 3), date(2027, 3, 3))
    today(date(2027, 1, 20))
    assert _dates(_confirm(client, pending_id).get_json()["data"]["subscription"]) == ("2027-02-03", "2027-03-03")


def test_freeze_with_pending_renewal(client, today):
    current, pending_id, _, _ = _current_with_pending(client, today)
    r = _term(client, current["id"], "freeze", from_date="2027-01-16", to_date="2027-01-18")
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["data"]["subscription"]["end_date"] == "2027-02-03"
    assert _dates(repo.get_subscription(pending_id)) == (date(2027, 2, 3), date(2027, 3, 3))


def test_extend_and_freeze_still_409_against_paid_next_subscription(client, today):
    current, pending_id, _, _ = _current_with_pending(client, today)
    assert _confirm(client, pending_id).status_code == 200  # paid early: 2027-01-31..2027-02-28, active
    r = _term(client, current["id"], "extend", days=3)
    assert (r.status_code, r.get_json()["code"], r.get_json()["field"]) == (409, "SUBSCRIPTION_OVERLAP", "days")
    r = _term(client, current["id"], "freeze", from_date="2027-01-16", to_date="2027-01-18")
    assert (r.status_code, r.get_json()["code"], r.get_json()["field"]) == (409, "SUBSCRIPTION_OVERLAP", "to_date")


def test_created_d1_paid_d2_counts_from_d2(client, today):
    group_id = _group()
    r = _create(client, _student(group_id), group_id)  # D1 = 2027-01-10
    today(date(2027, 1, 12))  # D2
    sub = _confirm(client, r.get_json()["data"]["subscription"]["id"]).get_json()["data"]["subscription"]
    assert _dates(sub) == ("2027-01-12", "2027-02-12")


def test_renewal_created_in_grace_paid_after_grace_starts_on_payment_date(client, today):
    group_id = _group()
    student_id = _student(group_id)
    today(date(2026, 12, 10))
    _pay(client, student_id, group_id)  # ..2027-01-10 (Sun); grace ends Fri 2027-01-15
    today(date(2027, 1, 13))  # inside the grace: provisional renewal from the old end
    sub = _create(client, student_id, group_id).get_json()["data"]["subscription"]
    assert _dates(sub) == ("2027-01-10", "2027-02-10")
    today(date(2027, 1, 19))  # grace expired: not a renewal any more
    assert _dates(_confirm(client, sub["id"]).get_json()["data"]["subscription"]) == ("2027-01-19", "2027-02-19")


# ---------------------------------------------------------------- immutable payment ledger (spec §5.2, §5.4)


def _log(client, day: str = "2027-01-14") -> dict:
    return client.get(f"/api/football/payments-log?date={day}", headers=_HDR).get_json()["data"]


def _stamp_ledger(day: str = "2027-01-14 10:00+05"):
    _sql("UPDATE academy_payment_ledger SET confirmed_at = %s", (day,))


def test_payments_log_survives_student_deletion(client, today):
    group_id = _group()
    keep = _pay(client, _student(group_id, phone="77010000721", name="EDGT keep"), group_id)
    gone_id = _student(group_id, phone="77010000722", name="EDGT gone")
    gone = _pay(client, gone_id, group_id, payment_method="kaspi_terminal")
    _stamp_ledger()
    before = _log(client)
    assert before["totals"]["total"] == 56000

    r = client.delete(f"/api/football/students/{gone_id}", json={"actor_is_admin": True}, headers=_HDR)
    assert r.status_code == 204
    after = _log(client)
    assert after["totals"] == before["totals"]
    rows = {p["subscription_id"]: p for p in after["payments"]}
    assert rows[gone["id"]]["status"] == "deleted" and rows[keep["id"]]["status"] == "active"
    assert {k: v for k, v in rows[gone["id"]].items() if k != "status"} == {
        k: v for k, v in next(p for p in before["payments"] if p["subscription_id"] == gone["id"]).items()
        if k != "status"}
    assert (rows[gone["id"]]["student_name"], rows[gone["id"]]["amount"], rows[gone["id"]]["payment_method"],
            rows[gone["id"]]["confirmed_by_name"]) == ("EDGT gone", 28000, "kaspi_terminal", "manager")


def test_payments_log_cancelled_keeps_status_cancelled(client, today):
    group_id = _group()
    sub = _pay(client, _student(group_id), group_id)
    client.post(f"/api/football/subscriptions/{sub['id']}/cancel", json={"reason": "moved"}, headers=_HDR)
    _stamp_ledger()
    [row] = _log(client)["payments"]
    assert (row["status"], row["amount"]) == ("cancelled", 28000)


def test_ledger_backfill_is_idempotent(client, today):
    group_id = _group()
    sub = _pay(client, _student(group_id), group_id)
    _sql("DELETE FROM academy_payment_ledger")  # as before migration 073
    sql = (Path(__file__).resolve().parent.parent / "migrations" / "073_academy_payment_ledger.sql").read_text()
    for _ in range(2):
        _sql(sql)
    assert _sql("SELECT count(*) FROM academy_payment_ledger WHERE subscription_id = %s", (sub["id"],)) == (1,)
    row = _sql("SELECT amount, payment_method, confirmed_by_name, student_name FROM academy_payment_ledger")
    assert row == (28000, "cash", "manager", "EDGT kid")
