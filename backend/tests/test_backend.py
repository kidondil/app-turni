"""Isolated API tests. No request is ever sent to the deployed application."""

import os
import sys
import asyncio
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from mongomock_motor import AsyncMongoMockClient


BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))
os.environ.setdefault("MONGO_URL", "mongodb://127.0.0.1:27017")
os.environ.setdefault("DB_NAME", "app_turni_test")
os.environ.setdefault("PIN_PEPPER", "test-only-pepper")
os.environ.setdefault("PIN_BOOTSTRAP_KEY", "test-bootstrap-key")

import server  # noqa: E402


@pytest.fixture()
def api(monkeypatch):
    server.db = AsyncMongoMockClient()["app_turni_test"]
    # mongomock does not support sessions. Exercise the exact exchange callback;
    # MongoDB supplies transaction commit/rollback in production.
    async def accept_with_mock(swap_id, confirmed):
        await server.apply_swap_in_transaction(swap_id, confirmed, None)

    monkeypatch.setattr(server, "accept_swap_atomically", accept_with_mock)
    with TestClient(server.app) as test_client:
        yield test_client


@pytest.fixture()
def users(api):
    members = []
    members.extend({"name": f"Autista {idx}", "role": "Autista", "pin": f"11{idx:02d}"} for idx in range(1, 6))
    members.extend({"name": f"Capoturno {idx}", "role": "Capoturno", "pin": f"22{idx:02d}"} for idx in range(1, 6))
    members.extend({"name": f"Soccorritore {idx}", "role": "Soccorritore", "pin": f"33{idx:02d}"} for idx in range(1, 7))
    response = api.post("/api/setup", json={"members": members, "admin_index": 0})
    assert response.status_code == 200
    api.headers.update({"Authorization": f"Bearer {response.json()['token']}"})
    return api.get("/api/users").json()


def by_role(users, role):
    return [user for user in users if user["role"] == role]


def create_shift(api, user, day, shift_type="Mattina"):
    return api.post(
        "/api/shifts",
        json={"date": day, "shift_type": shift_type, "user_id": user["id"]},
    )


def login_headers(api, user, pin):
    response = api.post(
        "/api/auth/login",
        json={"user_id": user["id"], "pin": pin},
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}


def test_authentication_and_permissions(api, users):
    autisti = by_role(users, "Autista")
    admin_headers = dict(api.headers)

    public_users = api.get("/api/auth/users", headers={"Authorization": ""})
    assert public_users.status_code == 200
    assert all("pin_hash" not in user for user in public_users.json())
    assert api.get("/api/shifts", headers={"Authorization": ""}).status_code == 401
    assert api.post(
        "/api/auth/login",
        json={"user_id": autisti[1]["id"], "pin": "9999"},
        headers={"Authorization": ""},
    ).status_code == 401

    member_headers = login_headers(api, autisti[1], "1102")
    assert api.get("/api/swaps", headers=member_headers).status_code == 200
    assert api.get(f"/api/stats/{autisti[1]['id']}", headers=member_headers).status_code == 200
    assert api.get(f"/api/stats/{autisti[2]['id']}", headers=member_headers).status_code == 403
    assert api.post(
        "/api/shifts",
        json={"date": "2039-01-01", "shift_type": "Mattina", "user_id": autisti[1]["id"]},
        headers=member_headers,
    ).status_code == 403

    colleague_leave = api.post(
        "/api/leaves",
        json={
            "user_id": autisti[2]["id"],
            "start_date": "2039-03-01",
            "end_date": "2039-03-02",
            "reason": "Motivo riservato",
        },
        headers=admin_headers,
    )
    assert colleague_leave.status_code == 200
    assert api.patch(
        f"/api/leaves/{colleague_leave.json()['id']}",
        params={"action": "approve"},
        headers=admin_headers,
    ).status_code == 200
    visible_team_leaves = api.get("/api/leaves", headers=member_headers).json()
    assert [leave["user_id"] for leave in visible_team_leaves] == [autisti[2]["id"]]
    assert visible_team_leaves[0]["reason"] is None
    assert api.post(
        "/api/leaves",
        json={"user_id": autisti[2]["id"], "start_date": "2039-02-01", "end_date": "2039-02-02"},
        headers=member_headers,
    ).status_code == 403

    reset = api.post(
        f"/api/auth/users/{autisti[1]['id']}/reset-pin",
        json={"new_pin": "7788"},
        headers=admin_headers,
    )
    assert reset.status_code == 200
    assert api.get("/api/auth/me", headers=member_headers).status_code == 401
    assert login_headers(api, autisti[1], "7788")


def test_change_pin_rotates_session(api, users):
    user = by_role(users, "Soccorritore")[0]
    old_headers = login_headers(api, user, "3301")
    wrong = api.post(
        "/api/auth/change-pin",
        json={"current_pin": "0000", "new_pin": "5544"},
        headers=old_headers,
    )
    assert wrong.status_code == 400

    changed = api.post(
        "/api/auth/change-pin",
        json={"current_pin": "3301", "new_pin": "5544"},
        headers=old_headers,
    )
    assert changed.status_code == 200
    assert api.get("/api/auth/me", headers=old_headers).status_code == 401
    new_headers = {"Authorization": f"Bearer {changed.json()['token']}"}
    assert api.get("/api/auth/me", headers=new_headers).status_code == 200


def test_one_time_pin_migration_preserves_existing_data(api):
    old_users = [
        {"id": "old-admin", "name": "Admin Esistente", "role": "Autista", "is_admin": True},
        {"id": "old-member", "name": "Membro Esistente", "role": "Soccorritore", "is_admin": False},
    ]
    old_shift = {
        "id": "old-shift",
        "date": "2038-01-01",
        "shift_type": "Mattina",
        "user_id": "old-admin",
        "user_name": "Admin Esistente",
        "role": "Autista",
        "created_at": "2037-12-01T00:00:00+00:00",
    }
    asyncio.run(server.db.users.insert_many(old_users))
    asyncio.run(server.db.shifts.insert_one(old_shift))

    status = api.get("/api/setup/status").json()
    assert status["pin_setup_required"] is True
    assert status["pin_setup_available"] is True
    migrated = api.post(
        "/api/auth/bootstrap",
        json={
            "bootstrap_key": "test-bootstrap-key",
            "members": [
                {"user_id": "old-admin", "pin": "1234"},
                {"user_id": "old-member", "pin": "5678"},
            ]
        },
    )
    assert migrated.status_code == 200, migrated.text
    headers = {"Authorization": f"Bearer {migrated.json()['token']}"}
    shifts = api.get("/api/shifts", headers=headers).json()
    assert [shift["id"] for shift in shifts] == ["old-shift"]
    assert api.post(
        "/api/auth/bootstrap",
        json={"bootstrap_key": "test-bootstrap-key", "members": [{"user_id": "old-admin", "pin": "9999"}]},
    ).status_code == 409


def test_setup_and_single_admin(api, users):
    status = api.get("/api/setup/status")
    assert status.status_code == 200
    assert status.json() == {
        "initialized": True,
        "user_count": 16,
        "pin_setup_required": False,
        "pin_setup_available": False,
    }
    assert len([user for user in users if user["is_admin"]]) == 1


def test_shift_create_edit_and_conflict_validation(api, users):
    autisti = by_role(users, "Autista")
    capoturno = by_role(users, "Capoturno")[0]
    day = "2030-01-10"

    created = create_shift(api, autisti[0], day)
    assert created.status_code == 200
    shift_id = created.json()["id"]

    afternoon = create_shift(api, autisti[0], day, "Pomeriggio")
    assert afternoon.status_code == 200
    night = create_shift(api, autisti[0], day, "Notte")
    assert night.status_code == 200
    assert create_shift(api, autisti[1], day).status_code == 409
    assert create_shift(api, capoturno, day).status_code == 200

    assert api.delete(f"/api/shifts/{afternoon.json()['id']}").status_code == 200
    assert api.delete(f"/api/shifts/{night.json()['id']}").status_code == 200

    updated = api.put(
        f"/api/shifts/{shift_id}",
        json={"date": day, "shift_type": "Pomeriggio", "user_id": autisti[1]["id"]},
    )
    assert updated.status_code == 200
    assert updated.json()["shift_type"] == "Pomeriggio"
    assert updated.json()["user_id"] == autisti[1]["id"]

    duplicate_name = api.post(
        "/api/users",
        json={"name": "autista 1", "role": "Autista", "pin": "9876"},
    )
    assert duplicate_name.status_code == 409
    role_change = api.patch(
        f"/api/users/{autisti[1]['id']}",
        json={"role": "Soccorritore"},
    )
    assert role_change.status_code == 409

    assert create_shift(api, autisti[2], "data-non-valida").status_code == 422
    assert api.get("/api/shifts", params={"month": "2030-["}).status_code == 400


def test_complete_team_can_be_created_updated_and_deleted(api, users):
    day = "2030-01-20"
    autisti = by_role(users, "Autista")
    capoturno = by_role(users, "Capoturno")[0]
    soccorritore = by_role(users, "Soccorritore")[0]

    created = api.put(
        "/api/shift-teams",
        json={
            "date": day,
            "shift_type": "Mattina",
            "user_ids": [autisti[0]["id"], capoturno["id"], soccorritore["id"]],
        },
    )
    assert created.status_code == 200, created.text
    assert len(created.json()) == 3
    assert {shift["role"] for shift in created.json()} == {
        "Autista",
        "Capoturno",
        "Soccorritore",
    }
    original_ids = {shift["role"]: shift["id"] for shift in created.json()}
    return_shift = create_shift(api, autisti[2], "2038-12-01").json()

    pending_swap = api.post(
        "/api/swaps",
        json={
            "from_user_id": autisti[0]["id"],
            "to_user_id": autisti[2]["id"],
            "shift_id": original_ids["Autista"],
            "return_shift_id": return_shift["id"],
        },
    )
    assert pending_swap.status_code == 200, pending_swap.text

    updated = api.put(
        "/api/shift-teams",
        json={
            "date": day,
            "shift_type": "Mattina",
            "user_ids": [autisti[1]["id"], capoturno["id"], soccorritore["id"]],
        },
    )
    assert updated.status_code == 200, updated.text
    updated_by_role = {shift["role"]: shift for shift in updated.json()}
    assert updated_by_role["Autista"]["user_id"] == autisti[1]["id"]
    assert updated_by_role["Autista"]["id"] == original_ids["Autista"]
    assert updated_by_role["Capoturno"]["id"] == original_ids["Capoturno"]
    assert api.get("/api/swaps", params={"status": "pending"}).json() == []

    incomplete = api.put(
        "/api/shift-teams",
        json={
            "date": day,
            "shift_type": "Pomeriggio",
            "user_ids": [autisti[2]["id"], capoturno["id"]],
        },
    )
    assert incomplete.status_code == 422

    same_people_at_night = api.put(
        "/api/shift-teams",
        json={
            "date": day,
            "shift_type": "Notte",
            "user_ids": [autisti[1]["id"], capoturno["id"], soccorritore["id"]],
        },
    )
    assert same_people_at_night.status_code == 200, same_people_at_night.text
    assert len(same_people_at_night.json()) == 3

    deleted = api.delete(
        "/api/shift-teams",
        params={"date_str": day, "shift_type": "Mattina"},
    )
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] == 3
    deleted_night = api.delete(
        "/api/shift-teams",
        params={"date_str": day, "shift_type": "Notte"},
    )
    assert deleted_night.status_code == 200
    assert deleted_night.json()["deleted"] == 3
    assert api.get("/api/shifts", params={"date_str": day}).json() == []


def test_manual_assignment_respects_night_recovery(api, users):
    autista = by_role(users, "Autista")[0]
    assert create_shift(api, autista, "2030-02-10", "Notte").status_code == 200
    assert create_shift(api, autista, "2030-02-10", "Mattina").status_code == 200
    assert create_shift(api, autista, "2030-02-11", "Mattina").status_code == 409
    assert create_shift(api, autista, "2030-02-12", "Pomeriggio").status_code == 200


def test_admin_can_confirm_afternoon_after_night_per_person(api, users):
    autisti = by_role(users, "Autista")
    capoturni = by_role(users, "Capoturno")
    soccorritori = by_role(users, "Soccorritore")
    autista, capoturno, soccorritore = autisti[0], capoturni[0], soccorritori[0]
    day = "2030-01-01"
    for member in (autista, capoturno):
        assert create_shift(api, member, "2029-12-31", "Notte").status_code == 200
    payload = {
        "date": day, "shift_type": "Pomeriggio",
        "user_ids": [autista["id"], capoturno["id"], soccorritore["id"]],
    }
    blocked = api.put("/api/shift-teams", json=payload)
    assert blocked.status_code == 409
    assert blocked.json()["detail"]["code"] == "night_recovery_confirmation_required"
    assert blocked.json()["detail"]["user_id"] == autista["id"]
    blocked = api.put("/api/shift-teams", json={
        **payload, "confirm_recovery_user_ids": [autista["id"]],
    })
    assert blocked.status_code == 409
    assert blocked.json()["detail"]["user_id"] == capoturno["id"]
    assert api.get("/api/shifts", params={"date_str": day}).json() == []
    confirmed = {**payload, "confirm_recovery_user_ids": [autista["id"], capoturno["id"]]}
    member_headers = login_headers(api, autisti[1], "1102")
    assert api.put("/api/shift-teams", json=confirmed, headers=member_headers).status_code == 403
    for shift_type in ("Mattina", "Trasporti", "Notte"):
        assert api.put("/api/shift-teams", json={**confirmed, "shift_type": shift_type}).status_code == 409
    absent = soccorritori[2]
    leave = api.post("/api/leaves", json={
        "user_id": absent["id"], "start_date": day, "end_date": day,
    })
    assert leave.status_code == 200
    assert api.patch(f"/api/leaves/{leave.json()['id']}", params={"action": "approve"}).status_code == 200
    blocked_leave = api.put("/api/shift-teams", json={
        **confirmed, "user_ids": [autista["id"], capoturno["id"], absent["id"]],
        "confirm_recovery_user_ids": [autista["id"], capoturno["id"], absent["id"]],
    })
    assert blocked_leave.status_code == 409
    assert "ferie" in blocked_leave.json()["detail"]
    assert api.get("/api/shifts", params={"date_str": day}).json() == []
    saved = api.put("/api/shift-teams", json=confirmed)
    assert saved.status_code == 200, saved.text
    assert len(saved.json()) == 3
    assert len(api.get("/api/shifts", params={"date_str": "2029-12-31"}).json()) == 2
    # Editing another member must not require confirming an unchanged assignment again.
    updated = api.put("/api/shift-teams", json={
        **payload, "user_ids": [autista["id"], capoturno["id"], soccorritori[1]["id"]],
    })
    assert updated.status_code == 200, updated.text
    original_ids = {shift["role"]: shift["id"] for shift in saved.json()}
    assert {shift["role"]: shift["id"] for shift in updated.json()} == original_ids


def test_transport_team_and_hours(api, users):
    team = [
        by_role(users, "Autista")[0],
        by_role(users, "Capoturno")[0],
        by_role(users, "Soccorritore")[0],
    ]
    created = api.put(
        "/api/shift-teams",
        json={
            "date": "2030-04-03",
            "shift_type": "Trasporti",
            "user_ids": [user["id"] for user in team],
        },
    )
    assert created.status_code == 200, created.text
    assert {shift["shift_type"] for shift in created.json()} == {"Trasporti"}

    stats = api.get(f"/api/stats/{team[0]['id']}?year=2030").json()
    assert stats["by_type"]["Trasporti"] == 1
    assert stats["total_hours"] == 8
    exported = api.get("/api/export/2030-04")
    assert "08:00-16:00" in exported.text


def test_volunteer_joins_manually_and_is_excluded_from_roster(api, users):
    volunteer = api.post(
        "/api/users",
        json={"name": "Volontario Prova", "role": "Volontario", "pin": "4455"},
    )
    assert volunteer.status_code == 200, volunteer.text
    volunteer = volunteer.json()
    volunteer_headers = login_headers(api, volunteer, "4455")
    regular_user = by_role(users, "Autista")[1]
    regular_headers = login_headers(api, regular_user, "1102")

    assert create_shift(api, volunteer, "2040-01-10", "Mattina").status_code == 400
    assert api.post(
        "/api/volunteer-attendances",
        json={"date": "2040-01-10", "shift_type": "Mattina"},
        headers=regular_headers,
    ).status_code == 400

    joined = api.post(
        "/api/volunteer-attendances",
        json={"date": "2040-01-10", "shift_type": "Mattina"},
        headers=volunteer_headers,
    )
    assert joined.status_code == 200, joined.text
    assert joined.json()["user_id"] == volunteer["id"]
    assert api.post(
        "/api/volunteer-attendances",
        json={"date": "2040-01-10", "shift_type": "Mattina"},
        headers=volunteer_headers,
    ).status_code == 409

    visible = api.get(
        "/api/volunteer-attendances",
        params={"date_str": "2040-01-10"},
        headers=regular_headers,
    )
    assert visible.status_code == 200
    assert [item["user_name"] for item in visible.json()] == ["Volontario Prova"]
    assert api.delete(
        f"/api/volunteer-attendances/{joined.json()['id']}",
        headers=regular_headers,
    ).status_code == 403
    assert api.delete(
        f"/api/volunteer-attendances/{joined.json()['id']}",
        headers=volunteer_headers,
    ).status_code == 200

    generated = api.post(
        "/api/shifts/generate",
        json={"year": 2040, "month": 2, "overwrite": False},
    )
    assert generated.status_code == 200, generated.text
    volunteer_shifts = api.get(
        "/api/shifts",
        params={"month": "2040-02", "user_id": volunteer["id"]},
    ).json()
    assert volunteer_shifts == []


def test_month_import_validates_before_writing(api, users):
    autisti = by_role(users, "Autista")
    capoturni = by_role(users, "Capoturno")
    soccorritori = by_role(users, "Soccorritore")

    first_team = [autisti[0]["id"], capoturni[0]["id"], soccorritori[0]["id"]]
    second_team = [autisti[1]["id"], capoturni[1]["id"], soccorritori[1]["id"]]
    imported = api.post(
        "/api/shifts/import",
        json={
            "replace_month": True,
            "teams": [
                {"date": "2032-08-01", "shift_type": "Mattina", "user_ids": first_team},
                {"date": "2032-08-01", "shift_type": "Pomeriggio", "user_ids": first_team},
                {"date": "2032-08-01", "shift_type": "Trasporti", "user_ids": second_team},
                {"date": "2032-08-01", "shift_type": "Notte", "user_ids": second_team},
            ],
        },
    )
    assert imported.status_code == 200, imported.text
    assert imported.json()["teams"] == 4
    assert imported.json()["assignments"] == 12

    invalid = api.post(
        "/api/shifts/import",
        json={
            "replace_month": False,
            "teams": [
                {"date": "2032-08-02", "shift_type": "Mattina", "user_ids": second_team},
            ],
        },
    )
    assert invalid.status_code == 409
    assert api.get("/api/shifts", params={"date_str": "2032-08-02"}).json() == []


def test_csv_import_allows_afternoon_after_night_only(api, users):
    first = [by_role(users, role)[0]["id"] for role in ("Autista", "Capoturno", "Soccorritore")]
    second = [by_role(users, role)[1]["id"] for role in ("Autista", "Capoturno", "Soccorritore")]
    previous = {"date": "2032-12-31", "shift_type": "Notte", "user_ids": first}
    afternoon = {"date": "2033-01-01", "shift_type": "Pomeriggio", "user_ids": first}
    assert api.post("/api/shifts/import", json={"teams": [previous]}).status_code == 200
    for other in ("Mattina", "Trasporti", "Notte"):
        blocked = api.post("/api/shifts/import", json={"teams": [{**afternoon, "shift_type": other}]})
        assert blocked.status_code == 409, blocked.text
    result = api.post("/api/shifts/import", json={"teams": [afternoon]})
    assert result.status_code == 200, result.text
    assert len(api.get("/api/shifts", params={"date_str": afternoon["date"]}).json()) == 3
    # A second import containing both night and recovery afternoon is valid,
    # regardless of ordering; a duty overlapping the afternoon is not.
    night = {"date": "2033-01-03", "shift_type": "Notte", "user_ids": second}
    recovery = {"date": "2033-01-04", "shift_type": "Pomeriggio", "user_ids": second}
    for teams in ([recovery, night], [night, recovery]):
        result = api.post("/api/shifts/import", json={"teams": teams})
        assert result.status_code == 200, result.text
    overlap = {**recovery, "shift_type": "Trasporti"}
    result = api.post("/api/shifts/import", json={"teams": [overlap]})
    assert result.status_code == 409, result.text
    assert len(api.get("/api/shifts", params={"date_str": recovery["date"]}).json()) == 3
    # Validate in the opposite direction when the next-day duty is retained.
    next_morning = {"date": "2033-01-06", "shift_type": "Mattina", "user_ids": second}
    assert api.post("/api/shifts/import", json={"teams": [next_morning]}).status_code == 200
    result = api.post("/api/shifts/import", json={"teams": [{**night, "date": "2033-01-05"}]})
    assert result.status_code == 409, result.text


def test_csv_import_extends_sickness_without_duplicates(api, users):
    uid = by_role(users, "Capoturno")[0]["id"]
    existing = {"user_id": uid, "start_date": "2033-01-01", "end_date": "2033-01-02", "absence_type": "Malattia"}
    manual = api.post("/api/leaves", json=existing)
    assert manual.status_code == 200, manual.text
    extended = {**existing, "end_date": "2033-01-04"}
    for _ in range(2):
        result = api.post("/api/shifts/import", json={"absences": [extended]})
        assert result.status_code == 200, result.text
    leaves = api.get("/api/leaves", params={"user_id": uid}).json()
    assert sorted((r["start_date"], r["end_date"]) for r in leaves) == [
        ("2033-01-01", "2033-01-02"), ("2033-01-03", "2033-01-04"),
    ]
    assert any(r["id"] == manual.json()["id"] for r in leaves)
    # A different absence type cannot silently overwrite a sickness.
    result = api.post("/api/shifts/import", json={"absences": [{**extended, "absence_type": "Ferie"}]})
    assert result.status_code == 409, result.text
    assert len(api.get("/api/leaves", params={"user_id": uid}).json()) == 2


def test_month_import_allows_authorized_secondary_roles(api, users):
    andrea = api.post(
        "/api/users",
        json={"name": "Caddeo Andrea", "role": "Autista", "pin": "4411", "secondary_roles": ["Soccorritore"]},
    )
    lucia = api.post(
        "/api/users",
        json={"name": "Murtas Lucia", "role": "Soccorritore", "pin": "4422", "secondary_roles": ["Capoturno"]},
    )
    assert andrea.status_code == 200, andrea.text
    assert lucia.status_code == 200, lucia.text

    autisti = by_role(users, "Autista")
    capoturni = by_role(users, "Capoturno")
    soccorritori = by_role(users, "Soccorritore")
    imported = api.post(
        "/api/shifts/import",
        json={
            "replace_month": False,
            "confirm_secondary_roles": True,
            "teams": [
                {
                    "date": "2033-09-01",
                    "shift_type": "Mattina",
                    "user_ids": [autisti[0]["id"], capoturni[0]["id"], andrea.json()["id"]],
                },
                {
                    "date": "2033-09-01",
                    "shift_type": "Pomeriggio",
                    "user_ids": [autisti[1]["id"], lucia.json()["id"], soccorritori[0]["id"]],
                },
            ],
        },
    )
    assert imported.status_code == 200, imported.text

    shifts = api.get("/api/shifts", params={"date_str": "2033-09-01"}).json()
    andrea_shift = next(shift for shift in shifts if shift["user_id"] == andrea.json()["id"])
    lucia_shift = next(shift for shift in shifts if shift["user_id"] == lucia.json()["id"])
    assert andrea_shift["role"] == "Soccorritore"
    assert lucia_shift["role"] == "Capoturno"

    unauthorized = api.post(
        "/api/shifts/import",
        json={
            "replace_month": False,
            "teams": [{
                "date": "2033-09-02",
                "shift_type": "Mattina",
                "user_ids": [autisti[2]["id"], capoturni[1]["id"], autisti[3]["id"]],
            }],
        },
    )
    assert unauthorized.status_code == 400
    assert "non è abilitato come Soccorritore" in unauthorized.json()["detail"]


def test_admin_can_configure_and_confirm_secondary_role(api, users):
    driver, backup = by_role(users, "Autista")[:2]
    leader = by_role(users, "Capoturno")[0]
    medic = by_role(users, "Soccorritore")[0]
    day = "2062-06-02"
    original = {
        "date": day, "shift_type": "Mattina", "user_ids": [driver["id"], leader["id"], medic["id"]],
    }
    initial = api.put("/api/shift-teams", json=original)
    assert initial.status_code == 200, initial.text
    cross = {**original, "user_ids": [driver["id"], leader["id"], backup["id"]],
             "roles": ["Autista", "Capoturno", "Soccorritore"]}
    assert api.put("/api/shift-teams", json={**cross, "confirm_secondary_roles": True}).status_code == 400
    member_headers = login_headers(api, backup, "1102")
    endpoint = f"/api/users/{backup['id']}"
    assert api.patch(endpoint, json={"secondary_roles": ["Soccorritore"]}, headers=member_headers).status_code == 403
    assert api.patch(endpoint, json={"secondary_roles": ["Autista"]}).status_code == 400
    assert api.patch(endpoint, json={"secondary_roles": ["Soccorritore", "Capoturno"]}).status_code == 200
    login_list = api.get("/api/auth/users", headers={"Authorization": ""}).json()
    assert all("secondary_roles" not in user for user in login_list)
    assert api.put("/api/shift-teams", json={**cross, "user_ids": [
        backup["id"], leader["id"], backup["id"],
    ], "confirm_secondary_roles": True}).status_code == 422
    assert api.put("/api/shift-teams", json=cross).status_code == 409
    assert api.post("/api/shifts/import", json={"teams": [cross]}).status_code == 409
    assert api.get("/api/shifts", params={"date_str": day}).json() == initial.json()
    updated = api.put("/api/shift-teams", json={**cross, "confirm_secondary_roles": True})
    assert updated.status_code == 200, updated.text
    slot = next(shift for shift in updated.json() if shift["role"] == "Soccorritore")
    assert slot["user_id"] == backup["id"]
    assert slot["id"] == next(shift["id"] for shift in initial.json() if shift["role"] == "Soccorritore")
    assert api.get(endpoint).json()["role"] == "Autista"
    assert api.put("/api/shift-teams", json=cross).status_code == 200
    assert api.patch(endpoint, json={"secondary_roles": ["Capoturno"]}).status_code == 409


def test_legacy_roles_remain_editable_for_existing_users(api, users):
    driver = by_role(users, "Autista")[0]
    assert api.patch(f"/api/users/{driver['id']}", json={"name": "Caddeo Andrea"}).status_code == 200
    # Simulate the pre-feature document without a stored list.
    asyncio.run(server.db.users.update_one({"id": driver["id"]}, {"$unset": {"secondary_roles": ""}}))
    endpoint = f"/api/users/{driver['id']}"
    assert api.get(endpoint).json()["secondary_roles"] == ["Soccorritore"]
    assert api.patch(endpoint, json={"secondary_roles": []}).json()["secondary_roles"] == []
    assert api.get(endpoint).json()["secondary_roles"] == []


def test_swap_into_secondary_role_requires_recipient_confirmation(api, users):
    medic = by_role(users, "Soccorritore")[0]
    backup = by_role(users, "Autista")[1]
    assert api.patch(f"/api/users/{backup['id']}", json={"secondary_roles": ["Soccorritore"]}).status_code == 200
    assert api.patch(f"/api/users/{medic['id']}", json={"secondary_roles": ["Autista"]}).status_code == 200
    shift = create_shift(api, medic, "2062-06-03").json()
    return_shift = create_shift(api, backup, "2062-06-06").json()
    payload = {
        "from_user_id": medic["id"], "to_user_id": backup["id"], "shift_id": shift["id"],
        "return_shift_id": return_shift["id"],
    }
    assert api.post("/api/swaps", json=payload).status_code == 409
    request = api.post("/api/swaps/exchanges", json={**payload, "confirm_secondary_roles": True})
    assert request.status_code == 200, request.text
    assert request.json()["shift_role"] == "Soccorritore"
    endpoint = f"/api/swaps/{request.json()['id']}/exchange?action=accept&confirm_return_shift_id={return_shift['id']}"
    member_headers = login_headers(api, backup, "1102")
    assert api.patch(endpoint, headers=member_headers).status_code == 409
    assert api.patch(f"{endpoint}&confirm_secondary_roles=true", headers=member_headers).status_code == 200
    stored = api.get("/api/shifts", params={"date_str": shift["date"]}).json()[0]
    assert (stored["user_id"], stored["role"]) == (backup["id"], "Soccorritore")


def test_sickness_is_immediately_active_for_user_and_admin(api, users):
    patient = by_role(users, "Autista")[1]
    member_headers = login_headers(api, patient, "1102")
    created = api.post(
        "/api/leaves",
        json={
            "user_id": patient["id"],
            "start_date": "2035-01-10",
            "end_date": "2035-01-12",
            "absence_type": "Malattia",
        },
        headers=member_headers,
    )
    assert created.status_code == 200, created.text
    assert created.json()["status"] == "approved"

    calendar = api.get(
        "/api/calendar-absences",
        params={"date_str": "2035-01-11"},
    )
    assert calendar.status_code == 200, calendar.text
    assert [absence["user_id"] for absence in calendar.json()] == [patient["id"]]
    assert create_shift(api, patient, "2035-01-11").status_code == 409

    cancelled = api.patch(
        f"/api/leaves/{created.json()['id']}/cancel",
        headers=member_headers,
    )
    assert cancelled.status_code == 200, cancelled.text
    assert create_shift(api, patient, "2035-01-11").status_code == 200

    second_patient = by_role(users, "Soccorritore")[0]
    admin_created = api.post(
        "/api/leaves",
        json={
            "user_id": second_patient["id"],
            "start_date": "2035-02-01",
            "end_date": "2035-02-03",
            "absence_type": "Malattia",
        },
    )
    assert admin_created.status_code == 200, admin_created.text
    assert admin_created.json()["status"] == "approved"


def test_month_import_adds_sickness_and_is_idempotent(api, users):
    cagnin = api.post(
        "/api/users",
        json={"name": "Cagnin Giorgia", "role": "Soccorritore", "pin": "4433"},
    )
    assert cagnin.status_code == 200, cagnin.text
    autista = by_role(users, "Autista")[0]
    capoturno = by_role(users, "Capoturno")[0]
    soccorritore = by_role(users, "Soccorritore")[0]
    payload = {
        "replace_month": False,
        "teams": [{
            "date": "2034-10-01",
            "shift_type": "Mattina",
            "user_ids": [autista["id"], capoturno["id"], soccorritore["id"]],
        }],
        "absences": [{
            "user_id": cagnin.json()["id"],
            "start_date": "2034-10-01",
            "end_date": "2034-10-31",
            "absence_type": "Malattia",
        }],
    }
    imported = api.post("/api/shifts/import", json=payload)
    assert imported.status_code == 200, imported.text
    assert imported.json()["absences"] == 1

    repeated = api.post("/api/shifts/import", json=payload)
    assert repeated.status_code == 200, repeated.text
    calendar = api.get(
        "/api/calendar-absences",
        params={"month": "2034-10"},
    )
    assert calendar.status_code == 200, calendar.text
    assert [absence["user_name"] for absence in calendar.json()] == ["Cagnin Giorgia"]

    conflict = api.post(
        "/api/shifts/import",
        json={
            "replace_month": False,
            "teams": [{
                "date": "2034-10-02",
                "shift_type": "Mattina",
                "user_ids": [autista["id"], capoturno["id"], cagnin.json()["id"]],
            }],
            "absences": [],
        },
    )
    assert conflict.status_code == 409
    assert api.get("/api/shifts", params={"date_str": "2034-10-02"}).json() == []


def test_imported_vacations_count_once_and_appear_in_admin_month(api, users, monkeypatch):
    monkeypatch.setattr(server, "today_italy", lambda: date(2034, 9, 1))
    user = by_role(users, "Autista")[1]
    uid = user["id"]
    assert api.put(f"/api/leave-balances/{uid}", json={
        "initial_balance": 20, "balance_date": "2034-09-01",
    }).status_code == 200
    manual = api.post("/api/leaves", json={
        "user_id": uid, "start_date": "2034-09-29", "end_date": "2034-10-03", "reason": "Riservato",
    })
    assert manual.status_code == 200, manual.text
    assert api.patch(f"/api/leaves/{manual.json()['id']}?action=approve").status_code == 200
    assert api.post("/api/leaves", json={
        "user_id": uid, "start_date": "2034-10-10", "end_date": "2034-10-11",
    }).status_code == 200  # Pending: not shown or charged.
    absence = {"user_id": uid, "start_date": "2034-10-02", "end_date": "2034-10-05", "absence_type": "Ferie"}
    for _ in range(2):
        response = api.post("/api/shifts/import", json={"absences": [absence]})
        assert response.status_code == 200, response.text
    leaves = api.get("/api/leaves", params={"user_id": uid}).json()
    assert len(leaves) == 3
    monkeypatch.setattr(server, "today_italy", lambda: date(2034, 10, 2))
    balance = api.get(f"/api/stats/{uid}").json()["leave_balance"]
    assert (balance["used"], balance["scheduled"], balance["remaining"]) == (4, 3, 18.5)
    endpoint = "/api/leave-overview?month=2034-10"
    assert api.get(endpoint).json() == [{
        "id": uid, "name": user["name"], "role": "Autista",
        "periods": [{"start_date": "2034-10-01", "end_date": "2034-10-05"}],
    }]
    assert api.get(endpoint, headers=login_headers(api, user, "1102")).status_code == 403
    assert api.get("/api/leave-overview?month=2034-13").status_code == 400


def test_month_replacement_preserves_vacations_unless_explicit(api, users):
    driver, vacationer = by_role(users, "Autista")[:2]
    uid = vacationer["id"]
    manual = api.post("/api/leaves", json={"user_id": uid, "start_date": "2070-10-03", "end_date": "2070-10-03"})
    assert manual.status_code == 200, manual.text
    assert api.patch(f"/api/leaves/{manual.json()['id']}?action=approve").status_code == 200
    absences = [{
        "user_id": uid, "start_date": "2070-10-02", "end_date": "2070-10-02", "absence_type": "Ferie",
    }]
    assert api.post("/api/shifts/import", json={"absences": absences, "replace_month": True}).status_code == 422
    assert api.post("/api/shifts/import", json={"absences": absences}).status_code == 200
    team = {"date": "2070-10-02", "shift_type": "Mattina", "user_ids": [
        driver["id"], by_role(users, "Capoturno")[0]["id"], by_role(users, "Soccorritore")[0]["id"],
    ]}
    payload = {"teams": [team], "replace_month": True}
    assert api.post("/api/shifts/import", json=payload).status_code == 200
    assert len(api.get("/api/leaves", params={"user_id": uid}).json()) == 2
    team["user_ids"][0] = uid
    assert api.post("/api/shifts/import", json=payload).status_code == 409
    assert api.post("/api/shifts/import", json={**payload, "replace_imported_vacations": True}).status_code == 200
    assert [row["id"] for row in api.get("/api/leaves", params={"user_id": uid}).json()] == [manual.json()["id"]]


def test_month_generation_has_three_people_and_rest(api, users):
    response = api.post(
        "/api/shifts/generate",
        json={"year": 2031, "month": 3, "overwrite": False},
    )
    assert response.status_code == 200, response.text
    assert response.json()["created"] == 31 * 9
    assert response.json()["people_per_shift"] == 3
    for user in users:
        notifications = api.get(
            "/api/notifications",
            params={"user_id": user["id"]},
        ).json()
        assert any(
            notification["title"] == "Nuovi turni pubblicati"
            and "marzo 2031" in notification["body"]
            for notification in notifications
        )

    shifts = api.get("/api/shifts", params={"month": "2031-03"}).json()
    by_day_and_type = defaultdict(list)
    worked = defaultdict(set)
    nights = defaultdict(set)
    for shift in shifts:
        by_day_and_type[(shift["date"], shift["shift_type"])].append(shift)
        worked[shift["user_id"]].add(shift["date"])
        if shift["shift_type"] == "Notte":
            nights[shift["user_id"]].add(shift["date"])

    for day in range(1, 32):
        day_string = f"2031-03-{day:02d}"
        for shift_type in ("Mattina", "Pomeriggio", "Notte"):
            team = by_day_and_type[(day_string, shift_type)]
            assert len(team) == 3
            assert {member["role"] for member in team} == {
                "Autista",
                "Capoturno",
                "Soccorritore",
            }

    for user_id, night_days in nights.items():
        for night_day in night_days:
            night_date = date.fromisoformat(night_day)
            for offset in (1,):
                recovery_day = (night_date + timedelta(days=offset)).isoformat()
                if recovery_day.startswith("2031-03"):
                    assert recovery_day not in worked[user_id]

    invalid_month = api.post(
        "/api/shifts/generate",
        json={"year": 2031, "month": 13, "overwrite": False},
    )
    assert invalid_month.status_code == 422

    march_last_night = {
        shift["user_id"]
        for shift in shifts
        if shift["date"] == "2031-03-31" and shift["shift_type"] == "Notte"
    }
    april = api.post(
        "/api/shifts/generate",
        json={"year": 2031, "month": 4, "overwrite": False},
    )
    assert april.status_code == 200
    april_start = api.get("/api/shifts", params={"month": "2031-04"}).json()
    for shift in april_start:
        if shift["date"] == "2031-04-01":
            assert shift["user_id"] not in march_last_night


def test_leave_notification_reaches_same_group_and_admin_without_reason(api, users):
    admin = next(user for user in users if user["is_admin"])
    requester = by_role(users, "Soccorritore")[0]
    same_group = by_role(users, "Soccorritore")[1:]
    outside_group = by_role(users, "Capoturno")[0]

    requester_headers = login_headers(api, requester, "3301")
    created = api.post(
        "/api/leaves",
        json={
            "user_id": requester["id"],
            "start_date": "2039-08-10",
            "end_date": "2039-08-14",
            "reason": "Motivazione strettamente privata",
        },
        headers=requester_headers,
    )
    assert created.status_code == 200, created.text

    for recipient in [admin, *same_group]:
        notifications = api.get(
            "/api/notifications",
            params={"user_id": recipient["id"]},
        ).json()
        leave_notifications = [item for item in notifications if item["type"] == "leave"]
        assert leave_notifications
        assert all("Motivazione" not in item["body"] for item in leave_notifications)
        assert all("10/08/2039" in item["body"] for item in leave_notifications)

    outside_notifications = api.get(
        "/api/notifications",
        params={"user_id": outside_group["id"]},
    ).json()
    assert not any(item["type"] == "leave" for item in outside_notifications)


def test_failed_overwrite_keeps_existing_month(api, users):
    autisti = by_role(users, "Autista")
    for index, user in enumerate(autisti[:3]):
        leave = api.post(
            "/api/leaves",
            json={
                "user_id": user["id"],
                "start_date": "2036-01-01",
                "end_date": "2036-01-31",
                "reason": f"Test {index}",
            },
        )
        assert leave.status_code == 200
        approved = api.patch(f"/api/leaves/{leave.json()['id']}", params={"action": "approve"})
        assert approved.status_code == 200

    marker = create_shift(api, autisti[3], "2036-01-01", "Mattina")
    assert marker.status_code == 200

    generated = api.post(
        "/api/shifts/generate",
        json={"year": 2036, "month": 1, "overwrite": True},
    )
    assert generated.status_code == 409
    remaining = api.get("/api/shifts", params={"date_str": "2036-01-01"}).json()
    assert [shift["id"] for shift in remaining] == [marker.json()["id"]]


def test_leave_validation_overlap_and_shift_conflict(api, users):
    user = by_role(users, "Soccorritore")[0]
    invalid = api.post(
        "/api/leaves",
        json={"user_id": user["id"], "start_date": "2034-04-12", "end_date": "2034-04-10"},
    )
    assert invalid.status_code == 422

    leave = api.post(
        "/api/leaves",
        json={"user_id": user["id"], "start_date": "2034-04-10", "end_date": "2034-04-12"},
    )
    assert leave.status_code == 200
    overlapping = api.post(
        "/api/leaves",
        json={"user_id": user["id"], "start_date": "2034-04-12", "end_date": "2034-04-14"},
    )
    assert overlapping.status_code == 409
    assert api.patch(f"/api/leaves/{leave.json()['id']}", params={"action": "approve"}).status_code == 200
    assert api.patch(f"/api/leaves/{leave.json()['id']}", params={"action": "approve"}).status_code == 409

    shifted_user = by_role(users, "Capoturno")[0]
    assert create_shift(api, shifted_user, "2034-05-10").status_code == 200
    conflict_leave = api.post(
        "/api/leaves",
        json={"user_id": shifted_user["id"], "start_date": "2034-05-10", "end_date": "2034-05-10"},
    )
    assert conflict_leave.status_code == 200
    approval = api.patch(
        f"/api/leaves/{conflict_leave.json()['id']}",
        params={"action": "approve"},
    )
    assert approval.status_code == 409


def test_swap_requires_ownership_and_valid_recipient(api, users):
    autisti = by_role(users, "Autista")
    capoturno = by_role(users, "Capoturno")[0]
    shift = create_shift(api, autisti[0], "2035-06-10", "Mattina").json()
    return_shift = create_shift(api, autisti[1], "2035-06-13", "Pomeriggio").json()
    other_shift = create_shift(api, autisti[2], "2035-06-16").json()
    captain_shift = create_shift(api, capoturno, "2035-06-16").json()
    payload = {"from_user_id": autisti[0]["id"], "to_user_id": autisti[1]["id"], "shift_id": shift["id"]}
    assert api.post("/api/swaps", json=payload).status_code == 400
    assert api.post("/api/swaps", json={**payload, "return_shift_id": other_shift["id"]}).status_code == 400

    not_owner = api.post(
        "/api/swaps",
        json={"from_user_id": autisti[1]["id"], "to_user_id": autisti[0]["id"], "shift_id": shift["id"], "return_shift_id": shift["id"]},
    )
    assert not_owner.status_code == 403

    wrong_role = api.post(
        "/api/swaps",
        json={**payload, "to_user_id": capoturno["id"], "return_shift_id": captain_shift["id"]},
    )
    assert wrong_role.status_code == 400

    request = api.post(
        "/api/swaps",
        json={**payload, "return_shift_id": return_shift["id"]},
    )
    assert request.status_code == 200
    duplicate = api.post(
        "/api/swaps",
        json={"from_user_id": autisti[2]["id"], "to_user_id": autisti[1]["id"], "shift_id": other_shift["id"], "return_shift_id": return_shift["id"]},
    )
    assert duplicate.status_code == 409

    endpoint = f"/api/swaps/{request.json()['id']}"
    assert api.patch(endpoint, params={"action": "accept"}).status_code == 409
    params = {"action": "accept", "confirm_return_shift_id": return_shift["id"]}
    accepted = api.patch(endpoint, params=params)
    assert accepted.status_code == 200
    updated_shift = api.get("/api/shifts", params={"date_str": "2035-06-10"}).json()[0]
    assert updated_shift["user_id"] == autisti[1]["id"]
    updated_return = api.get("/api/shifts", params={"date_str": return_shift["date"]}).json()[0]
    assert (updated_return["id"], updated_return["user_id"], updated_return["shift_type"]) == (
        return_shift["id"], autisti[0]["id"], "Pomeriggio",
    )
    assert api.patch(endpoint, params=params).status_code == 409


def test_swap_conflict_leaves_both_assignments_unchanged(api, users):
    first, second, *_ = by_role(users, "Autista")
    outgoing = create_shift(api, first, "2035-09-10", "Notte").json()
    incoming = create_shift(api, second, "2035-09-15", "Mattina").json()
    assert create_shift(api, second, "2035-09-11", "Mattina").status_code == 200
    response = api.post("/api/swaps", json={
        "from_user_id": first["id"], "to_user_id": second["id"],
        "shift_id": outgoing["id"], "return_shift_id": incoming["id"],
    })
    assert response.status_code == 200, response.text
    result = api.patch(f"/api/swaps/{response.json()['id']}", params={
        "action": "accept", "confirm_return_shift_id": incoming["id"],
    })
    assert result.status_code == 409, result.text
    shifts = {shift["id"]: shift["user_id"] for shift in api.get("/api/shifts").json()}
    assert shifts[outgoing["id"]] == first["id"]
    assert shifts[incoming["id"]] == second["id"]
    assert api.get("/api/swaps").json()[0]["status"] == "pending"


def test_legacy_swap_cannot_transfer_one_shift(api, users):
    first, second, *_ = by_role(users, "Autista")
    shift = create_shift(api, first, "2035-09-10").json()
    asyncio.run(server.db.swaps.insert_one({
        "id": "legacy", "from_user_id": first["id"], "from_user_name": first["name"],
        "to_user_id": second["id"], "to_user_name": second["name"], "shift_id": shift["id"],
        "shift_date": shift["date"], "shift_type": shift["shift_type"], "status": "pending",
        "created_at": server.now_iso(),
    }))
    assert api.patch("/api/swaps/legacy", params={"action": "accept"}).status_code == 409
    assert api.get("/api/shifts", params={"date_str": shift["date"]}).json()[0]["user_id"] == first["id"]


def test_removing_return_shift_invalidates_swap(api, users):
    first, second, *_ = by_role(users, "Autista")
    outgoing = create_shift(api, first, "2035-09-10").json()
    incoming = create_shift(api, second, "2035-09-15").json()
    response = api.post("/api/swaps/exchanges", json={
        "from_user_id": first["id"], "to_user_id": second["id"],
        "shift_id": outgoing["id"], "return_shift_id": incoming["id"],
    })
    assert response.status_code == 200, response.text
    assert api.delete(f"/api/shifts/{incoming['id']}").status_code == 200
    assert api.patch(f"/api/swaps/{response.json()['id']}/exchange", params={
        "action": "accept", "confirm_return_shift_id": incoming["id"],
    }).status_code == 404
    assert api.get("/api/shifts").json()[0]["user_id"] == first["id"]


def test_users_can_cancel_own_leave_and_swap_requests(api, users):
    autisti = by_role(users, "Autista")
    admin_headers = dict(api.headers)
    owner_headers = login_headers(api, autisti[1], "1102")
    other_headers = login_headers(api, autisti[2], "1103")

    leave = api.post(
        "/api/leaves",
        json={
            "user_id": autisti[1]["id"],
            "start_date": "2039-10-10",
            "end_date": "2039-10-12",
        },
        headers=owner_headers,
    )
    assert leave.status_code == 200, leave.text
    leave_id = leave.json()["id"]
    assert api.patch(
        f"/api/leaves/{leave_id}/cancel",
        headers=other_headers,
    ).status_code == 403
    assert api.patch(
        f"/api/leaves/{leave_id}",
        params={"action": "approve"},
        headers=admin_headers,
    ).status_code == 200
    cancelled_leave = api.patch(
        f"/api/leaves/{leave_id}/cancel",
        headers=owner_headers,
    )
    assert cancelled_leave.status_code == 200
    assert cancelled_leave.json()["status"] == "cancelled"
    assert api.patch(
        f"/api/leaves/{leave_id}/cancel",
        headers=owner_headers,
    ).status_code == 409
    replacement_leave = api.post(
        "/api/leaves",
        json={
            "user_id": autisti[1]["id"],
            "start_date": "2039-10-10",
            "end_date": "2039-10-12",
        },
        headers=owner_headers,
    )
    assert replacement_leave.status_code == 200

    shift = create_shift(api, autisti[1], "2039-11-10", "Mattina")
    assert shift.status_code == 200
    return_shift = create_shift(api, autisti[2], "2039-11-13", "Pomeriggio").json()
    swap = api.post(
        "/api/swaps",
        json={
            "from_user_id": autisti[1]["id"],
            "to_user_id": autisti[2]["id"],
            "shift_id": shift.json()["id"],
            "return_shift_id": return_shift["id"],
        },
        headers=owner_headers,
    )
    assert swap.status_code == 200, swap.text
    swap_id = swap.json()["id"]
    assert api.patch(
        f"/api/swaps/{swap_id}",
        params={"action": "cancel"},
        headers=other_headers,
    ).status_code == 403
    cancelled_swap = api.patch(
        f"/api/swaps/{swap_id}",
        params={"action": "cancel"},
        headers=owner_headers,
    )
    assert cancelled_swap.status_code == 200
    assert cancelled_swap.json()["status"] == "cancelled"
    assert api.patch(
        f"/api/swaps/{swap_id}",
        params={"action": "cancel"},
        headers=owner_headers,
    ).status_code == 409
    recipient_notifications = api.get(
        "/api/notifications",
        params={"user_id": autisti[2]["id"]},
        headers=other_headers,
    ).json()
    assert any(item["title"] == "Scambio annullato" for item in recipient_notifications)


def test_stats_and_csv_export(api, users):
    user = by_role(users, "Autista")[0]
    assert create_shift(api, user, "2037-07-01", "Mattina").status_code == 200
    assert create_shift(api, user, "2037-07-01", "Pomeriggio").status_code == 200
    assert create_shift(api, user, "2037-07-04", "Notte").status_code == 200

    stats = api.get(f"/api/stats/{user['id']}", params={"year": 2037})
    assert stats.status_code == 200
    assert stats.json()["total_shifts"] == 3
    assert stats.json()["total_hours"] == 24

    exported = api.get("/api/export/2037-07")
    assert exported.status_code == 200
    assert "text/csv" in exported.headers["content-type"]
    assert "Data;Turno;Orario;Ruolo;Nome" in exported.text


def test_admin_cannot_be_removed_without_transfer(api, users):
    admin = next(user for user in users if user["is_admin"])
    response = api.patch(f"/api/users/{admin['id']}/admin", params={"value": "false"})
    assert response.status_code == 400


def test_multiple_admins_can_be_added_and_removed(api, users):
    original_admin = next(user for user in users if user["is_admin"])
    second_admin = by_role(users, "Autista")[1]

    promoted = api.patch(f"/api/users/{second_admin['id']}/admin", params={"value": "true"})
    assert promoted.status_code == 200
    assert sum(user["is_admin"] for user in api.get("/api/users").json()) == 2

    removed = api.patch(f"/api/users/{original_admin['id']}/admin", params={"value": "false"})
    assert removed.status_code == 200

    second_admin_headers = login_headers(api, second_admin, "1102")
    last_admin = api.patch(
        f"/api/users/{second_admin['id']}/admin",
        params={"value": "false"},
        headers=second_admin_headers,
    )
    assert last_admin.status_code == 400


def test_transport_tariff_and_manual_estimate(api, users):
    tariff = api.get("/api/transport-rates")
    assert tariff.status_code == 200, tariff.text
    assert tariff.json()["origin"] == "Cabras"
    assert len(tariff.json()["rates"]) == 66
    cagliari = next(rate for rate in tariff.json()["rates"] if rate["paese"] == "CAGLIARI")
    assert cagliari == {
        "paese": "CAGLIARI",
        "km": 100,
        "andata": 180,
        "andata_ritorno": 250,
        "visita": 270,
    }
    cabras = next(rate for rate in tariff.json()["rates"] if rate["paese"] == "CABRAS")
    assert cabras == {
        "paese": "CABRAS",
        "km": 0,
        "andata": 60,
        "andata_ritorno": 70,
        "visita": 80,
    }
    sassari = next(rate for rate in tariff.json()["rates"] if rate["paese"] == "SASSARI")
    assert sassari == {
        "paese": "SASSARI",
        "km": 122,
        "andata": 220,
        "andata_ritorno": 260,
        "visita": 280,
    }

    official = api.get("/api/transport-rates/estimate", params={"town": "cagliari"})
    assert official.status_code == 200
    assert official.json()["official"] is True
    assert official.json()["andata_ritorno"] == 250

    estimated = api.get(
        "/api/transport-rates/estimate",
        params={"town": "Località di prova", "km": 92},
    )
    assert estimated.status_code == 200, estimated.text
    assert estimated.json()["source"] == "manuale"
    assert estimated.json()["official"] is False
    assert estimated.json()["andata"] == 170
    assert estimated.json()["andata_ritorno"] == 230
    assert estimated.json()["visita"] == 250


def test_leave_balance_accrual_and_admin_configuration(api, users):
    summary = server.calculate_leave_balance(
        {
            "leave_initial_balance": 20,
            "leave_balance_date": "2030-01-01",
        },
        [
            {"status": "approved", "start_date": "2030-01-10", "end_date": "2030-01-12"},
            {"status": "approved", "start_date": "2030-04-02", "end_date": "2030-04-03"},
            {"status": "approved", "absence_type": "Permesso", "start_date": "2030-02-01", "end_date": "2030-02-05"},
            {"status": "cancelled", "start_date": "2030-02-01", "end_date": "2030-02-10"},
        ],
        as_of=date(2030, 3, 15),
    )
    assert summary["accrued"] == 5
    assert summary["used"] == 3
    assert summary["scheduled"] == 2
    assert summary["remaining"] == 22
    assert summary["available_after_scheduled"] == 20

    user = by_role(users, "Soccorritore")[0]
    today = server.today_italy().isoformat()
    configured = api.put(
        f"/api/leave-balances/{user['id']}",
        json={"initial_balance": 18.5, "balance_date": today},
    )
    assert configured.status_code == 200, configured.text
    assert configured.json()["configured"] is True
    assert configured.json()["remaining"] == 18.5

    stats = api.get(f"/api/stats/{user['id']}")
    assert stats.status_code == 200
    assert stats.json()["leave_balance"]["initial_balance"] == 18.5

    member_headers = login_headers(api, by_role(users, "Autista")[1], "1102")
    assert api.get("/api/leave-balances", headers=member_headers).status_code == 403


def test_setup_accepts_multiple_admins(api):
    response = api.post(
        "/api/setup",
        json={
            "members": [
                {"name": "Admin Uno", "role": "Autista", "pin": "1111"},
                {"name": "Admin Due", "role": "Capoturno", "pin": "2222"},
                {"name": "Membro Tre", "role": "Soccorritore", "pin": "3333"},
            ],
            "admin_indices": [0, 1],
        },
    )
    assert response.status_code == 200
    api.headers.update({"Authorization": f"Bearer {response.json()['token']}"})
    assert sum(user["is_admin"] for user in api.get("/api/users").json()) == 2
